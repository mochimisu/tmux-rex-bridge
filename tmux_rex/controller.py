"""Single writer for the tmux window ↔ Rex block relationship."""

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

from . import backends as backend
from .backends import Unavailable, api
from .common import (
    Registry,
    encode,
    runtime_dir,
    socket_path,
    take_lock,
    tmux_command,
    tmux_env,
    token,
)
from .relay import stop
from .visibility import Visibility

LOG = logging.getLogger("tmux-rex-bridge")
BLOCK = re.compile(r"block:[a-f0-9-]+")
RECHECK = 45
JOIN_GRACE = 30


class Controller:
    def __init__(self, config):
        self.config = config
        self.registry = Registry()
        self.state = self.registry.data
        self.links = self.state["links"]
        self.lock = asyncio.Lock()
        self.dirty = asyncio.Event()
        self.dirty.set()
        self.viewers = {}
        self.attached = set()
        self.visibility = Visibility()
        self.layout = {}
        self.src = None
        self.sid = None
        self.tmux_task = None
        self.ready = False
        self.last_error = None
        self.missing = {}
        self.unbound = {}
        self.exited = set()
        self.clients = set()
        self.streams = set()
        self.refresh_sizes = True

    def status(self):
        return {
            "ready": self.ready,
            "error": self.last_error,
            "streams": sorted(self.streams),
            "tmux_session": self.src.name if self.src else None,
            "rex_session": self.sid,
            "independent_shells": self.state.get("preserved", []),
            "apps": len(self.visibility.apps),
            "links": [
                {
                    "key": key,
                    "window": link.get("wid"),
                    "block": link.get("block"),
                    "connected": link.get("block") in self.attached,
                    "sizing": self.viewers.get(link.get("block"), (None, False))[1],
                    "pending_close": bool(link.get("closing")),
                }
                for key, link in self.links.items()
            ],
        }

    def apply_sizes(self):
        allowed = self.visibility.targets(self.layout) if "rex" in self.streams else set()
        for block, (writer, old) in list(self.viewers.items()):
            current = block in allowed
            if current != old and not writer.is_closing():
                writer.write(encode({"sizing": current}))
                self.viewers[block] = (writer, current)

    def release(self, block):
        self.unbound.pop(block, None)
        self.attached.discard(block)
        item = self.viewers.pop(block, None)
        if item and not item[0].is_closing():
            item[0].write(encode({"action": "release"}))
            item[0].close()

    async def ensure_source(self):
        src = await backend.source(self.config, self.state.get("generation"))
        if src != self.src or self.tmux_task is None or self.tmux_task.done():
            if self.tmux_task:
                self.tmux_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.tmux_task
            self.src = src
            self.tmux_task = asyncio.create_task(self.tmux_events(src))
        if src.generation != self.state.get("generation"):
            # Numeric tmux IDs restart at zero. Never bind a stale relay to
            # the same number in a different server.
            self.state["generation"] = src.generation
            self.forget(list(self.links))
            self.registry.save()
        return src

    def forget(self, keys):
        retired = self.state.setdefault("retired", [])
        for key in keys:
            link = self.links.pop(key)
            block = link.get("block")
            if block:
                self.release(block)
                retired.append(block)
                self.missing.pop(block, None)
                self.exited.discard(block)
        del retired[:-256]

    async def ensure_rex(self):
        info = await api("server.status")
        host = info["host_id"]
        if self.state.get("host") not in (None, host):
            raise Unavailable("Rex host identity changed. Check the socket and state directory.")
        sessions = (await api("session.list")).get("sessions") or []
        names = {s["session_id"]: s["label"] for s in sessions}
        sid = self.state.get("session")
        if not sid or sid not in names:
            # The staging name and idempotency key survive a crash between
            # creating the session and recording the returned session ID.
            if not self.state.get("creating"):
                self.state["creating"] = token()
                self.registry.save()
            operation = self.state["creating"]
            stage = "tmux-rex-" + operation
            sid = next((s for s, name in names.items() if name == stage), None)
            if not sid:
                sid = (await api("session.create", label=stage, idempotency_key=operation))[
                    "session_id"
                ]
            label = self.config.label
            if label in names.values():
                label = f"{label} ({self.state['owner'][:6]})"
            self.state.update(session=sid, host=host, rename=label)
            self.state.pop("preserved", None)
            self.state.pop("creating")
            for link in self.links.values():
                self.release(link.get("block"))
                link.pop("block", None)
                link.pop("closing", None)
                link.pop("closing_instance", None)
                link.pop("opening", None)
            self.registry.save()
        if self.state.get("rename"):
            await api("session.set_label", session_id=sid, label=self.state["rename"])
            self.state.pop("rename")
            self.registry.save()
        if self.state.get("instance") != info["instance_id"]:
            self.visibility = Visibility()
            self.refresh_sizes = True
            self.state["instance"] = info["instance_id"]
            self.registry.save()
        self.sid = sid

    async def update_visibility(self, blocks):
        clients = await api("session.list_clients", session_id=self.sid)
        previous = self.visibility.apps
        self.visibility.update_apps(clients.get("clients") or [])
        if self.visibility.apps and (self.refresh_sizes or self.visibility.apps - previous):
            for link in self.links.values():
                block = link.get("block")
                if block and block in blocks and blocks[block].get("placement") == "placed":
                    info = await backend.block_info(block, "size")
                    self.visibility.requested(block, info.get("desired") or [])
        self.refresh_sizes = False
        self.apply_sizes()

    async def check_unbound(self, link, entry):
        """An unhooked login shell can take a restored terminal's place."""
        block = link["block"]
        if block in self.viewers or entry.get("placement") != "placed":
            self.unbound.pop(block, None)
            return
        if block not in self.unbound:
            self.unbound[block] = time.monotonic()
            self.again(JOIN_GRACE)
            return
        if time.monotonic() - self.unbound[block] < JOIN_GRACE:
            return
        process = await backend.block_info(block, "process")
        child = (process.get("child") or {}).get("name")
        if child not in ("zsh", "bash", "sh", "fish", "dash", "nu"):
            return
        # Never send input, replace the process or close a user's shell.
        # Only a previously mapped block can enter this path. A newly
        # created direct relay is a Python process and cannot loop here.
        if not link.get("closing"):
            self.state.setdefault("preserved", []).append(block)
            self.unbound.pop(block, None)
            link.pop("block")
            self.registry.save()
            LOG.warning(
                "Restored login shell did not join. Preserving it and reopening its mirror."
            )

    async def reconcile(self):
        src = await self.ensure_source()
        await self.ensure_rex()
        windows = await backend.windows(src)
        self.layout, blocks = await backend.snapshot(self.sid)
        if "preserved" in self.state:
            self.state["preserved"] = [b for b in self.state["preserved"] if b in blocks]
        await self.update_visibility(blocks)
        # Do not infer a user deletion from absence. A confirmed close is
        # recorded by the event reader and rechecked against a later snapshot.
        for key, link in list(self.links.items()):
            block = link.get("block")
            if link.get("from_shell") and "wid" not in link and block in blocks:
                # A join persisted its intent before starting tmux. The
                # command might have run even if the caller lost its reply.
                if key not in windows and not link.get("closing"):
                    windows[key] = await backend.create_window(src, key, str(Path.home()))
                if key in windows:
                    link["wid"] = windows[key].wid
                    self.registry.save()
            if key not in windows:
                self.forget([key])
                self.registry.save()
                continue
            if link.get("closing"):
                if block in blocks:
                    # A prior server instance can have closed a block and
                    # restored it from disk. Do not replay the old close.
                    if link.get("closing_instance") != self.state.get("instance"):
                        link.pop("closing")
                        link.pop("closing_instance", None)
                        self.registry.save()
                    else:
                        self.again()
                    continue
                if len(windows) == 1:
                    # Leave the last workload recoverable even if the user
                    # closes the entire Rex window. Restore reconnects it.
                    continue
                await backend.archive(src, windows.pop(key))
                self.forget([key])
                self.registry.save()
                continue
            if block and block not in blocks:
                # Wait for a possible close event. A detached undoable pane
                # is still in list_blocks and never enters this path.
                since = self.missing.setdefault(block, time.monotonic())
                if time.monotonic() - since < 2 or block in self.viewers:
                    self.again(2)
                    continue
                self.missing.pop(block, None)
                self.unbound.pop(block, None)
                self.exited.discard(block)
                link.pop("block")
                self.registry.save()
            elif block:
                self.missing.pop(block, None)
                await self.check_unbound(link, blocks[block])
        tabs = {w["window_id"]: w.get("label") for w in self.layout.get("windows") or []}
        counts = {}
        for entry in blocks.values():
            tab = entry.get("window_id")
            counts[tab] = counts.get(tab, 0) + 1
        for key, window in windows.items():
            link = self.links.setdefault(key, {"wid": window.wid})
            if link.get("closing"):
                continue
            block = link.get("block")
            if not block:
                await self.add_rex(window, link, blocks)
            elif block in blocks:
                await self.relabel(window, link, blocks[block], tabs, counts)
        self.registry.save_if_changed()

    async def add_rex(self, window, link, blocks):
        if "opening" not in link:
            link["opening"] = token()
            self.registry.save()
        op = link["opening"]
        found = next((b for b, item in blocks.items() if item.get("label") == "trb-" + op), None)
        block = found or await backend.rex_window(self.sid, window.key, op)
        link.update(block=block, wid=window.wid, title="trb-" + op)
        link.pop("opening")
        self.registry.save()
        self.again(0.1)

    async def relabel(self, window, link, item, tabs, counts):
        tab = item.get("window_id")
        if not tab:
            return
        name = window.label
        # A split or user-renamed tab has its own identity.
        if counts[tab] == 1 and tabs.get(tab) == link.get("title") and tabs[tab] != name:
            await api("session.set_window_label", session_id=self.sid, window_id=tab, label=name)
        if item.get("label") != name:
            await api(
                "session.set_block_label",
                session_id=self.sid,
                block_id=item["block_id"],
                label=name,
            )
        link.update(title=name, wid=window.wid)

    async def join(self, request):
        block = request["block"]
        if not BLOCK.fullmatch(block) or block in self.state.get("preserved", []):
            return {"action": "skip"}
        if block in self.state.get("retired", []):
            return {"action": "release"}
        if not self.ready:
            return {"action": "retry"}
        key = next((k for k, link in self.links.items() if link.get("block") == block), None)
        if request.get("key") and request["key"] != key:
            return {"action": "skip"}
        if block in self.viewers:
            return {"action": "retry" if key and request.get("key") else "skip"}
        # Only an interactive shell inside our managed Rex session is eligible.
        result = await api("session.list_blocks", session_id=self.sid)
        entry = next((b for b in result.get("blocks") or [] if b["block_id"] == block), None)
        if not entry or entry.get("host_id") != self.state["host"]:
            return {"action": "skip"}
        if key is None:
            key = token()
            self.links[key] = {"block": block, "from_shell": True}
            self.registry.save()
            window = None
        else:
            window = (await backend.windows(self.src, tag=False)).get(key)
        link = self.links[key]
        if window is None:
            if "wid" in link or not link.get("from_shell") or link.get("closing"):
                return {"action": "release"}
            cwd = request.get("cwd")
            if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                cwd = str(Path.home())
            window = await backend.create_window(self.src, key, cwd)
        if "wid" not in link:
            link["wid"] = window.wid
            self.registry.save()
        self.dirty.set()
        return {
            "action": "bind",
            "generation": self.src.generation,
            "source": self.src.session,
            "wid": window.wid,
            "key": key,
        }

    async def connection(self, reader, writer):
        self.clients.add(writer)
        block = None
        try:
            raw = await asyncio.wait_for(reader.readline(), 10)
            request = json.loads(raw)
            action = request["action"]
            if action == "status":
                writer.write(encode(self.status()))
                return
            async with self.lock:
                if action == "restore":
                    for link in self.links.values():
                        link.pop("closing", None)
                        link.pop("closing_instance", None)
                    self.registry.save_if_changed()
                    self.dirty.set()
                    writer.write(encode({"action": "restore"}))
                    return
                if action == "recover":
                    if not self.src or not self.ready:
                        raise Unavailable("Waiting for a source session")
                    await backend.restore_window(self.src, request["window"])
                    self.dirty.set()
                    writer.write(encode({"action": "recover"}))
                    return
                if action != "join":
                    return
                block = request["block"]
                response = await self.join(request)
                writer.write(encode(response))
                if response["action"] != "bind":
                    return
                self.viewers[block] = (writer, False)
                self.apply_sizes()
            while line := await reader.readline():
                event = json.loads(line).get("event")
                if self.viewers.get(block, (None,))[0] is not writer:
                    break
                if event == "ready":
                    self.attached.add(block)
                    self.unbound.pop(block, None)
                else:
                    self.visibility.report(block, event)
                self.apply_sizes()
        except (TimeoutError, ConnectionError, BrokenPipeError):
            pass
        except (Unavailable, ValueError, KeyError, TypeError, AttributeError) as exc:
            LOG.warning("Local request failed: %s", exc)
            if not writer.is_closing():
                writer.write(encode({"action": "retry", "error": str(exc)}))
            self.dirty.set()
        finally:
            if block and self.viewers.get(block, (None,))[0] is writer:
                self.viewers.pop(block)
                self.attached.discard(block)
                self.again()
            self.clients.discard(writer)
            writer.close()

    def again(self, delay=0.5):
        asyncio.get_running_loop().call_later(delay, self.dirty.set)

    def rex_event(self, message):
        kind = message.get("type")
        payload = message.get("payload") or {}
        if kind in ("session_created", "session_destroyed"):
            self.dirty.set()
        if kind in ("client_joined", "client_changed", "client_left", "client_disconnected"):
            client = payload.get("client") or {}
            cid = client.get("client_id", payload.get("client_id"))
            if cid in self.visibility.apps or client.get("info", {}).get("kind") == "app":
                if (
                    kind in ("client_left", "client_disconnected")
                    or client.get("connection_state") == "lost"
                ):
                    self.visibility.disconnect(cid)
                    self.apply_sizes()
                self.refresh_sizes = True
                self.dirty.set()
            return
        if kind != "session_event" or payload.get("session_id") != self.sid:
            return
        event = payload["event"]
        name, detail = event["type"], event.get("payload") or {}
        block = detail.get("block_id")
        if name == "block_event":
            if detail["name"] == "child_exited" and any(
                link.get("block") == block for link in self.links.values()
            ):
                self.exited.add(block)
            if detail["name"] == "size_changed":
                size = detail.get("payload") or {}
                self.visibility.resize(size.get("owner"), block)
                self.apply_sizes()
            return
        if name == "block_closed":
            # Older Rex releases emit child_exited before an automatic close.
            reason = detail.get("reason")
            if reason == "request" or (not reason and block not in self.exited):
                for link in self.links.values():
                    if block and link.get("block") == block:
                        link["closing"] = True
                        link["closing_instance"] = self.state.get("instance")
                        self.registry.save()
                        break
            self.exited.discard(block)
            self.dirty.set()
        if name in (
            "session_view_changed",
            "window_created",
            "window_closed",
            "block_created",
            "block_moved",
            "active_window_changed",
        ):
            self.dirty.set()
        if name == "block_owner_changed" and detail.get("owner") in self.visibility.apps:
            self.visibility.resize(detail["owner"], block)
            self.apply_sizes()

    async def rex_events(self):
        while True:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *backend.rex_command("events", "--all", "--json"),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    limit=8 * 1024 * 1024,
                )
                self.refresh_sizes = True
                self.dirty.set()
                while line := await proc.stdout.readline():
                    self.streams.add("rex")
                    self.rex_event(json.loads(line))
            except (ValueError, OSError, KeyError) as exc:
                LOG.warning("Reconnecting Rex event stream (%s)", type(exc).__name__)
            finally:
                self.streams.discard("rex")
                self.visibility = Visibility()
                self.apply_sizes()
                await stop(proc)
            await asyncio.sleep(2)

    async def tmux_events(self, src):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *tmux_command("-C", "attach-session", "-E", "-f", "no-output", "-t", src.session),
                env=tmux_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self.streams.add("tmux")
            while line := await proc.stdout.readline():
                if line.startswith(
                    (
                        b"%window-add ",
                        b"%window-close ",
                        b"%window-renamed ",
                        b"%session-renamed ",
                        b"%session-changed ",
                    )
                ):
                    self.dirty.set()
        except (OSError, ValueError) as exc:
            LOG.warning("Reconnecting tmux control stream (%s)", type(exc).__name__)
        finally:
            self.streams.discard("tmux")
            await stop(proc)
            self.again(1)

    async def loop(self):
        backoff = 1
        while True:
            try:
                await asyncio.wait_for(self.dirty.wait(), RECHECK)
            except TimeoutError:
                self.refresh_sizes = True
            await asyncio.sleep(0.12)
            self.dirty.clear()
            try:
                async with self.lock:
                    await self.reconcile()
                self.last_error = None
                self.ready = True
                backoff = 1
            except (Unavailable, OSError, ValueError, KeyError) as exc:
                self.ready = False
                if self.last_error != str(exc):
                    self.last_error = str(exc)
                    LOG.warning("Retrying: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(10, backoff * 2)
                self.dirty.set()

    async def run(self):
        # Different state directories can still point at one runtime socket.
        # An additional lock prevents a second daemon from unlinking it.
        try:
            with take_lock(runtime_dir(), "socket.lock"):
                await self.listen()
        finally:
            self.registry.close()

    async def listen(self):
        path = Path(socket_path())
        if path.is_socket():
            path.unlink()
        server = await asyncio.start_unix_server(self.connection, path=path)
        events = asyncio.create_task(self.rex_events())
        try:
            await self.loop()
        finally:
            server.close()
            for writer in list(self.clients):
                writer.close()
            for task in (events, self.tmux_task):
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            await server.wait_closed()
            path.unlink(missing_ok=True)
