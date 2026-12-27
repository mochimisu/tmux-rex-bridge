"""Single writer for the tmux window ↔ Rex block relationship."""

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path

from . import backends as backend
from . import helpers
from .backends import Unavailable, api
from .bindings import Action, Failure, Snapshot, plan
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
from .native import DRIFT, EVENTS, Terminals
from .relay import stop
from .visibility import SizeMonitor

LOG = logging.getLogger("tmux-rex-bridge")
RECHECK = 45
JOIN_GRACE = 30
UNDO_GRACE = 65


class Controller:
    def __init__(self, config):
        self.config = config
        self.registry = Registry()
        self.state = self.registry.data
        self.links = self.state["links"]
        # Events record intent separately. Only the planner changes bindings.
        self.closes = self.state.setdefault("closes", {})
        for link in self.links.values():
            if link.pop("closing", None) and link.get("block"):
                self.closes[link["block"]] = link.pop("closing_instance", None)
        self.lock = asyncio.Lock()
        self.dirty = asyncio.Event()
        self.dirty.set()
        self.native = Terminals(self.state["owner"])
        # Retain live 2.0 and 2.1 relays during rolling upgrades.
        self.viewers = {}
        self.attached = set()
        self.legacy = {}
        self.upgrade_errors = {}
        self.recovery = {}
        self.recovery_error = None
        self.sizes = SizeMonitor(self.apply_sizes, self.again)
        self.layout = {}
        self.src = None
        self.sid = None
        self.tmux_task = None
        self.ready = False
        self.last_error = None
        self.missing = {}
        self.hidden_since = None
        self.unmatched = set()
        self.failures = {}
        self.unbound = {}
        self.exited = set()
        self.clients = set()
        self.streams = set()

    def connected(self, block):
        return block in self.attached or block in self.native.views

    def watching(self, block):
        return block in self.viewers or block in self.native.views or block in self.native.pending

    def status(self):
        known = {link.get("block") for link in self.links.values()}
        unmatched = self.unmatched - known
        waiting = self.hidden_since is not None or any(
            block in self.missing and self.watching(block) for block in known
        )
        return {
            "ready": self.ready,
            "healthy": self.ready
            and {"tmux", "rex"} <= self.streams
            and not waiting
            and not self.recovery_error
            and not self.last_error
            and not self.failures
            and not unmatched
            and not self.sizes.failures
            and not self.sizes.error
            and (not self.native.views or self.native.guard_pid is not None)
            and all(
                self.connected(link.get("block")) or link.get("parked")
                for link in self.links.values()
            ),
            "native_guard": self.native.guard_pid is not None,
            "waiting_for_undo": waiting,
            "recoverable": [
                {"window": r.wid, "session": r.sid, "orphan": r.orphan}
                for r in self.recovery.values()
            ],
            "recovery_error": self.recovery_error,
            "error": self.last_error,
            "visibility_error": self.sizes.error,
            "streams": sorted(self.streams),
            "tmux_session": self.src.name if self.src else None,
            "rex_session": self.sid,
            "independent_shells": sorted(set(self.state.get("preserved", [])) | unmatched),
            "apps": len(self.sizes.visibility.apps),
            "links": [
                {
                    "key": key,
                    "window": link.get("wid"),
                    "block": link.get("block"),
                    "connected": self.connected(link.get("block")),
                    "native": link.get("block") in self.native.views,
                    "legacy_relay": link.get("block") in self.viewers
                    or link.get("block") in self.upgrade_errors,
                    "upgrade_error": self.upgrade_errors.get(link.get("block")),
                    "sizing": link.get("block") in self.native.sizing
                    or self.viewers.get(link.get("block"), (None, False))[1],
                    "pending_close": bool(link.get("parked") or link.get("block") in self.closes),
                    "parked": bool(link.get("parked")),
                    "transferred_to": link.get("moved"),
                    "error": self.failures[key].message if key in self.failures else None,
                    "size_error": self.sizes.failures[link["block"]].message
                    if link.get("block") in self.sizes.failures
                    else None,
                }
                for key, link in self.links.items()
            ],
        }

    def apply_sizes(self):
        allowed = self.sizes.visibility.targets(self.layout) if "rex" in self.streams else set()
        self.native.apply(allowed, None if self.sizes.initial else self.sizes.visibility.app_tag())
        for block, (writer, old) in list(self.viewers.items()):
            current = block in allowed
            if current != old and not writer.is_closing():
                writer.write(encode({"sizing": current}))
                self.viewers[block] = (writer, current)

    def release(self, block):
        self.native.release(block)
        self.legacy.pop(block, None)
        self.upgrade_errors.pop(block, None)
        self.sizes.forget(block)
        self.closes.pop(block, None)
        self.unbound.pop(block, None)
        self.attached.discard(block)
        item = self.viewers.pop(block, None)
        if item and not item[0].is_closing():
            item[0].write(encode({"action": "release"}))
            item[0].close()

    async def ensure_source(self):
        src = await backend.source(
            self.config, self.state.get("generation"), self.state.get("source_name")
        )
        changed = src != self.src
        self.src = src
        if changed or self.tmux_task is None or self.tmux_task.done():
            if self.tmux_task:
                self.tmux_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.tmux_task
            started = asyncio.Event()
            self.tmux_task = asyncio.create_task(self.tmux_events(src, started))
            await started.wait()
            if not self.native.control:
                raise Unavailable("Waiting for the tmux control channel")
        if src.generation != self.state.get("generation"):
            # Numeric tmux IDs restart at zero. Never bind a stale relay to
            # the same number in a different server.
            old = self.state.get("generation")
            if old:
                await helpers.preserve_legacy_jobs(old, self.links)
                self.state.setdefault("previous_generations", []).append(old)
                self.again(1)
            self.state["generation"] = src.generation
            self.recovery.clear()
            self.forget(list(self.links))
        # A rename still matters when Rex is down. Don't leave a stale name
        # on disk for a later watcher to adopt after this session disappears.
        self.state["source_name"] = src.name
        self.registry.save_if_changed()
        return src

    def generations(self):
        return {self.src.generation, *self.state.get("previous_generations", [])}

    async def update_recovery(self):
        try:
            entries = await backend.recoverable(self.generations())
            routed = {r.sid for r in self.recovery.values()}
            for entry in entries.values():
                if entry.sid not in routed:
                    await backend.route_recovery(self.src, entry)
                    routed.add(entry.sid)
            self.recovery = entries
            self.recovery_error = None
        except Unavailable as exc:
            self.recovery_error = str(exc)
            self.again(5)

    def forget(self, keys):
        retired = self.state.setdefault("retired", [])
        for key in keys:
            self.failures.pop(key, None)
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
        same_instance = info["instance_id"] == self.state.get("instance")
        if sid and sid not in names and same_instance:
            # session.destroy(undoable=true) hides the session and leaves PTYs
            # running. On a watcher restart they may not have reconnected yet.
            live = await backend.live_views()
            if any(
                not link.get("moved")
                and not link.get("parked")
                and (key in live or self.watching(link.get("block")))
                for key, link in self.links.items()
            ):
                now = time.monotonic()
                self.hidden_since = self.hidden_since or now
                if now - self.hidden_since < UNDO_GRACE:
                    self.sizes.reset()
                    self.apply_sizes()
                    self.again(1)
                    return None
        self.hidden_since = None
        if not sid or sid not in names:
            owners = await backend.block_sessions(
                {link["block"] for link in self.links.values() if link.get("block")}
            )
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
                owner = owners.get(link.get("block"))
                if owner and owner != sid:
                    link["moved"] = owner
                    continue
                if same_instance and link.get("moved"):
                    # Another session can have its own pending undo.
                    continue
                self.release(link.get("block"))
                link.pop("block", None)
                link.pop("moved", None)
                link.pop("parked", None)
                link.pop("opening", None)
            self.registry.save()
        if self.state.get("rename"):
            await api("session.set_label", session_id=sid, label=self.state["rename"])
            self.state.pop("rename")
            self.registry.save()
        self.sid = sid
        return info["instance_id"]

    def observe_blocks(self, instance, blocks):
        self.unmatched = {
            b
            for b, entry in blocks.items()
            if entry.get("flavor") == "com.superlogical.terminal.shell"
            and entry.get("host_id") == self.state.get("host")
        }
        preserved = set(self.state.get("preserved", [])) & blocks.keys()
        if self.state.get("instance") != instance:
            # Rex restores command tabs as login shells. A previous watcher
            # might never have seen these tabs. Preserve unknown IDs from the
            # first complete snapshot of the new instance, even after downtime.
            if self.state.get("instance"):
                known = {link.get("block") for link in self.links.values()}
                known.update(self.state.get("retired", []))
                opening = {"trb-" + v["opening"] for v in self.links.values() if v.get("opening")}
                preserved.update(
                    b for b in self.unmatched - known if blocks[b].get("label") not in opening
                )
            self.state["instance"] = instance
        self.state["preserved"] = sorted(preserved)
        self.registry.save_if_changed()

    async def check_unbound(self, link, entry):
        """An unhooked login shell can take a restored terminal's place."""
        block = link["block"]
        if self.watching(block) or entry.get("placement") != "placed":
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
        if block not in self.closes and not link.get("parked"):
            self.state.setdefault("preserved", []).append(block)
            self.unbound.pop(block, None)
            link.pop("block")
            self.registry.save()
            LOG.warning(
                "Restored login shell did not join. Preserving it and reopening its mirror."
            )

    def fail(self, key, error):
        old = self.failures.get(key)
        failure = Failure.retry(error, time.monotonic(), old)
        self.failures[key] = failure
        if not old or old.message != failure.message:
            LOG.warning("Window %s: %s", self.links[key].get("wid"), error)
        self.again(failure.delay)

    async def reconcile(self):
        async with self.lock:
            src = await self.ensure_source()
            if self.native.control:
                await self.native.refresh(src, self.links)
                self.apply_sizes()
            instance = await self.ensure_rex()
            if not instance:
                return False
            if instance != self.state.get("instance"):
                # Discard stale signals before the snapshot. A close received
                # while the read is in flight belongs to the new instance.
                self.closes.clear()
                self.exited.clear()
                self.sizes.reset()
            windows = await backend.windows(src)
            pending = self.closes.copy()
            self.layout, blocks = await backend.snapshot(self.sid)
            self.observe_blocks(instance, blocks)
            # A crash can occur between a transfer's close and creation.
            # Only a snapshot taken after this specific observation can
            # contradict it. An event during the read has a different token.
            for block, receipt in pending.items():
                if block in blocks and block in self.closes and self.closes[block] == receipt:
                    del self.closes[block]
            for key, window in windows.items():
                self.links.setdefault(key, {"wid": window.wid})
            now = time.monotonic()
            candidates = {
                k: link.copy()
                for k, link in self.links.items()
                if k not in self.failures or now >= self.failures[k].retry_at
            }
            missing = {
                link["block"]
                for link in candidates.values()
                if link.get("block") and link["block"] not in blocks and not link.get("parked")
            }
            try:
                owners = await backend.block_sessions(missing)
                live = await backend.live_views() if missing else set()
            except Unavailable as exc:
                # Ownership uncertainty must never authorize an archive.
                owners = {}
                live = set()
                for key, link in list(candidates.items()):
                    if link.get("block") in missing:
                        self.fail(key, exc)
                        del candidates[key]
            self.ready = True

        snapshot = Snapshot.capture(windows, blocks, owners, live, self.layout)
        # Give queued joins a turn between windows. Never apply a stale snapshot
        # to a link that a join has finished or restored in the meantime.
        for key, before in candidates.items():
            async with self.lock:
                if self.links.get(key) != before:
                    self.dirty.set()
                    continue
                try:
                    await self.reconcile_link(key, snapshot)
                except Unavailable as exc:
                    self.fail(key, exc)
                else:
                    self.failures.pop(key, None)
        self.registry.save_if_changed()
        # Size reports are optional telemetry. They cannot block a relay's
        # admission or make another window unhealthy.
        await self.sizes.update(self.sid, self.links, blocks, self.native.focus, self.layout)
        return True

    async def reconcile_link(self, key, snapshot):
        windows, blocks = snapshot.windows, snapshot.blocks
        link = self.links[key]
        block = link.get("block")
        now = time.monotonic()
        owner = snapshot.owners.get(block)
        if block and block not in blocks and owner is None:
            self.missing.setdefault(block, now)
        else:
            self.missing.pop(block, None)
        action = plan(
            link,
            window=key in windows,
            present=block in blocks,
            owner=owner,
            session=self.sid,
            closed=block in self.closes,
            live=self.watching(block) or key in snapshot.live,
            recent=now - self.missing.get(block, now) < 2,
            last=len(windows) == 1,
        )
        if action is Action.FINISH_JOIN:
            # A persisted join may have started tmux before losing the reply.
            if key not in windows:
                windows[key] = await backend.create_window(self.src, key, str(Path.home()))
            link["wid"] = windows[key].wid
            self.registry.save()
            action = Action.CHECK
        if action is Action.ARCHIVE:
            await backend.archive(self.src, windows[key])
            windows.pop(key)
            action = Action.FORGET
        if action is Action.FORGET:
            self.forget([key])
            self.registry.save()
        elif action is Action.PARK:
            # Adding a later window is not a second request to close this job.
            link["parked"] = True
            self.closes.pop(block, None)
        elif action is Action.TRANSFER:
            self.closes.pop(block, None)
            link["moved"] = owner
        elif action is Action.WAIT:
            self.again(2)
        elif action is Action.CHECK:
            link.pop("moved", None)
            link.pop("parked", None)
            await self.check_unbound(link, blocks[block])
            if link.get("block"):
                await self.relabel(
                    windows[key], link, blocks[block], snapshot.titles, snapshot.counts
                )
            else:
                self.dirty.set()
        elif action in (Action.REOPEN, Action.OPEN):
            if action is Action.REOPEN:
                self.release(block)
                self.missing.pop(block, None)
                self.exited.discard(block)
                link.pop("block")
                link.pop("moved", None)
            await self.add_rex(windows[key], link, blocks)

    async def add_rex(self, window, link, blocks):
        if "opening" not in link:
            link["opening"] = token()
            self.registry.save()
        op = link["opening"]
        found = next((b for b, item in blocks.items() if item.get("label") == "trb-" + op), None)
        block = found or await backend.rex_window(self.sid, window, op)
        link.update(block=block, wid=window.wid, title=window.label)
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
        if not backend.BLOCK.fullmatch(block) or block in self.state.get("preserved", []):
            return {"action": "skip"}
        if block in self.state.get("retired", []):
            return {"action": "release"}
        if not self.ready:
            return {"action": "retry"}
        key = next((k for k, link in self.links.items() if link.get("block") == block), None)
        if request.get("key") and request["key"] != key:
            return {"action": "skip"}
        if self.watching(block):
            # A restored shell can queue a join before the watcher sees its
            # old PTY exit. Never fall through to a prompt on a stale snapshot.
            if key and (request.get("protocol") == 3 or request.get("key")):
                self.dirty.set()
                return {"action": "retry"}
            return {"action": "skip"}
        # Only new interactive shells in the managed session can create a
        # window. A known block can move and reconnect by its exact identity.
        result = await api("session.list_blocks", session_id=self.sid)
        entry = next((b for b in result.get("blocks") or [] if b["block_id"] == block), None)
        if not entry and key is not None:
            owner = (await backend.block_sessions({block}))[block]
            if owner is None or owner == self.sid:
                return {"action": "retry"}
            moved = await api("session.list_blocks", session_id=owner)
            entry = next((b for b in moved.get("blocks") or [] if b["block_id"] == block), None)
            if entry:
                self.links[key]["moved"] = owner
                self.closes.pop(block, None)
        if not entry or entry.get("host_id") != self.state["host"]:
            return {"action": "skip"}
        if key is None:
            # A shell can beat the event stream when Rex comes back online.
            # Classify restored IDs before accepting new interactive shells.
            if (await api("server.status"))["instance_id"] != self.state["instance"]:
                self.dirty.set()
                return {"action": "retry"}
            key = token()
            self.links[key] = {"block": block, "from_shell": True}
            self.registry.save()
            window = None
        else:
            window = (await backend.windows(self.src, tag=False)).get(key)
        link = self.links[key]
        if window is None:
            if "wid" in link or not link.get("from_shell") or block in self.closes:
                return {"action": "release"}
            cwd = request.get("cwd")
            if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                cwd = str(Path.home())
            window = await backend.create_window(self.src, key, cwd)
        if "wid" not in link:
            link["wid"] = window.wid
            self.registry.save()
        self.dirty.set()
        response = {
            "action": "bind",
            "generation": self.src.generation,
            "source": self.src.session,
            "wid": window.wid,
            "key": key,
        }
        # Legacy relays compare the entire response across watcher upgrades.
        if request.get("protocol") in (2, 3) and self.src.socket:
            response["tmux_socket"] = self.src.socket
        return response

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
                    self.closes.clear()
                    self.failures.clear()
                    for link in self.links.values():
                        link.pop("parked", None)
                    self.registry.save_if_changed()
                    self.dirty.set()
                    writer.write(encode({"action": "restore"}))
                    return
                if action == "recover":
                    if not self.src or not self.ready:
                        raise Unavailable("Waiting for a source session")
                    await backend.restore_window(self.src, request["window"], self.generations())
                    self.dirty.set()
                    writer.write(encode({"action": "recover"}))
                    return
                if action != "join":
                    return
                block = request["block"]
                if request.get("protocol") == 3 and not backend.valid_terminal(
                    block, request.get("tty"), request.get("pid")
                ):
                    raise Unavailable("Invalid terminal identity")
                response = await self.join(request)
                if request.get("protocol") == 3 and response["action"] == "bind":
                    response.update(await self.native.provision(self.src, response, request))
                    writer.write(encode(response))
                    self.again(0.2)
                    self.again(15.1)
                    return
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
                    if request.get("protocol") != 2:
                        try:
                            binding = await helpers.upgrade(response)
                        except Unavailable as exc:
                            LOG.warning("Cannot verify existing view: %s", exc)
                            self.upgrade_errors[block] = str(exc)
                            continue
                        if self.viewers.get(block, (None,))[0] is not writer:
                            break
                        if not binding:
                            self.release(block)
                            self.dirty.set()
                            break
                        self.legacy[block] = binding
                    self.attached.add(block)
                    self.unbound.pop(block, None)
                else:
                    self.sizes.visibility.report(block, event, self.layout)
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
                self.legacy.pop(block, None)
                self.upgrade_errors.pop(block, None)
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
            if cid in self.sizes.visibility.apps or client.get("info", {}).get("kind") == "app":
                if (
                    kind in ("client_left", "client_disconnected")
                    or client.get("connection_state") == "lost"
                ):
                    self.sizes.visibility.disconnect(cid)
                    self.apply_sizes()
                self.sizes.refresh = True
                self.dirty.set()
            return
        if kind != "session_event":
            return
        event = payload["event"]
        name, detail = event["type"], event.get("payload") or {}
        block = detail.get("block_id")
        if name == "block_created" and block:
            # A transfer emits a close in the old session and a creation
            # elsewhere for the same block. An undo can similarly cancel it.
            if block in self.closes:
                del self.closes[block]
                self.registry.save()
                self.dirty.set()
            self.exited.discard(block)
        if payload.get("session_id") != self.sid:
            if name in ("block_closed", "block_created") and any(
                link.get("block") == block for link in self.links.values()
            ):
                self.dirty.set()
            return
        if name == "block_event":
            if detail["name"] == "child_exited" and any(
                link.get("block") == block for link in self.links.values()
            ):
                self.exited.add(block)
            if detail["name"] == "size_changed":
                size = detail.get("payload") or {}
                self.sizes.visibility.resize(size.get("owner"), block)
                self.apply_sizes()
            return
        if name == "block_closed":
            # Older Rex releases emit child_exited before an automatic close.
            reason = detail.get("reason")
            if (
                (reason == "request" or (not reason and block not in self.exited))
                and block
                and any(link.get("block") == block for link in self.links.values())
            ):
                self.closes[block] = token()
                self.registry.save()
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
        if name == "block_owner_changed" and detail.get("owner") in self.sizes.visibility.apps:
            self.sizes.visibility.resize(detail["owner"], block)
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
                self.sizes.refresh = True
                self.dirty.set()
                while line := await proc.stdout.readline():
                    self.streams.add("rex")
                    self.rex_event(json.loads(line))
            except (ValueError, OSError, KeyError) as exc:
                LOG.warning("Reconnecting Rex event stream (%s)", type(exc).__name__)
            finally:
                self.streams.discard("rex")
                self.sizes.reset()
                self.apply_sizes()
                await stop(proc)
            await asyncio.sleep(2)

    async def tmux_events(self, src, started):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *tmux_command(
                    "-N",
                    "-C",
                    "attach-session",
                    "-E",
                    "-f",
                    "no-output",
                    "-t",
                    src.session,
                    ";",
                    "display-message",
                    "-p",
                    "trb-watch:#{client_name}:#{session_id}:#{@trb_generation}",
                ),
                env=tmux_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            async with asyncio.timeout(6):
                while line := await proc.stdout.readline():
                    if line.startswith(b"trb-watch:"):
                        _, name, sid, generation = line.strip().decode().split(":")
                        if (sid, generation) != (src.session, src.generation):
                            raise Unavailable("Incorrect tmux control target")
                        await self.native.connect(src, name, proc.stdin)
                        break
                else:
                    return
            self.streams.add("tmux")
            started.set()
            self.dirty.set()
            while line := await proc.stdout.readline():
                if line.startswith(b"%message trb-"):
                    event, _, key = (
                        line.removeprefix(b"%message trb-")
                        .decode(errors="replace")
                        .strip()
                        .partition(":")
                    )
                    if event in EVENTS:
                        block = self.links.get(key, {}).get("block")
                        if block in self.native.views or block in self.native.pending:
                            corrected = self.sizes.visibility.report(block, event, self.layout)
                            if corrected:
                                self.native.correct_focus(block, corrected)
                            self.apply_sizes()
                    continue
                if line.startswith((b"%client-detached ", b"%client-session-changed ")):
                    self.dirty.set()
                if line.startswith(b"%client-session-changed "):
                    # The guard may itself be between clients. Check all
                    # marked terminals even when the old helper is gone.
                    self.native.command(f"run-shell -C '{DRIFT}'")
                # 2.0 relays do not watch their own session-change events.
                if self.legacy and line.startswith(b"%client-session-changed "):
                    fields = line.split()
                    for block, (tty, sid) in list(self.legacy.items()):
                        if (
                            len(fields) >= 3
                            and fields[1] == tty.encode()
                            and fields[2] != sid.encode()
                        ):
                            self.release(block)
                            self.dirty.set()
                if line.startswith(
                    (
                        b"%window-add ",
                        b"%window-close ",
                        b"%window-renamed ",
                        b"%session-window-changed ",
                        b"%session-renamed ",
                        b"%session-changed ",
                    )
                ):
                    self.dirty.set()
        except (OSError, ValueError, Unavailable) as exc:
            LOG.warning("Reconnecting tmux control stream (%s)", type(exc).__name__)
        finally:
            self.streams.discard("tmux")
            self.native.disconnect()
            self.sizes.reset()
            started.set()
            await stop(proc)
            self.again(1)

    async def loop(self):
        backoff = 1
        while True:
            try:
                await asyncio.wait_for(self.dirty.wait(), RECHECK)
            except TimeoutError:
                self.sizes.refresh = True
            await asyncio.sleep(0.12)
            self.dirty.clear()
            try:
                self.ready = await self.reconcile()
                await self.update_recovery()
                self.last_error = None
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
            await self.sizes.close()
            for task in (events, self.tmux_task):
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            await server.wait_closed()
            path.unlink(missing_ok=True)
