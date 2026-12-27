"""Keep visibility hints separate from terminal identity and lifetime."""

import asyncio
import time
from datetime import datetime

from . import backends as backend
from .backends import Unavailable
from .bindings import Failure


def visible(layout, block):
    for window in layout.get("windows") or []:
        layers = window.get("layers") or []
        members = {b["block_id"] for layer in layers for b in layer.get("blocks", [])}
        if block not in members:
            continue
        zoom = window.get("zoomed_block_id") or window.get("tiled_zoomed_block_id")
        if zoom:
            return {zoom}
        return {
            b["block_id"]
            for layer in layers
            if not layer.get("minimized")
            for b in layer.get("blocks", [])
        }
    return set()


def app_ids(clients):
    return {
        c["client_id"]
        for c in clients
        if c.get("info", {}).get("kind") == "app"
        and c.get("connection_state", "connected") == "connected"
    }


class Visibility:
    """The server's active tab can differ from an iOS client's visible tab.

    Keep the last client-specific request per app. A terminal focus report is
    stronger than a resize, which could be a background relayout. A lost
    connection releases its dimensions even during Rex's reconnect grace.
    """

    def __init__(self):
        self.apps = set()
        self.hints = {}
        self.requests = {}
        self.focus = {}
        self.recent_focus = {}
        self.blurred = {}

    def disconnect(self, client):
        self.recent_focus.clear()
        self.apps.discard(client)
        self.hints.pop(client, None)
        self.requests.pop(client, None)
        self.focus.pop(client, None)
        self.blurred.pop(client, None)

    def update_apps(self, clients):
        online = app_ids(clients)
        if online != self.apps:
            self.recent_focus.clear()
        for client in self.apps - online:
            self.disconnect(client)
        self.apps = online

    def requested(self, block, requests):
        for request in requests:
            client = request["client_id"]
            if client not in self.apps:
                continue
            stamp = datetime.fromisoformat(request["updated_at"]).timestamp()
            self.resize(client, block, stamp)

    def resize(self, client, block, stamp=None):
        if client in self.apps and block:
            stamp = time.time() if stamp is None else stamp
            # A blurred view cannot replace a valid selection elsewhere. Keep
            # the requesting client for subsequent, unscoped focus reports.
            if stamp > self.requests.get(client, (0, None))[0]:
                self.requests[client] = (stamp, block)
            if block in self.blurred.get(client, ()):
                return
            if stamp > self.hints.get(client, (0, None))[0]:
                self.hints[client] = (stamp, block)

    def report(self, block, event, layout=None):
        """Return a corrected foreground block if PTY events arrived out of order."""
        if event == "client-focus-in":
            # DECSET 1004 has no client ID. With more than one app, only
            # associate the event when its size request identifies a client.
            candidates = (
                self.apps
                if len(self.apps) == 1
                else {c for c, (_, target) in self.requests.items() if target == block}
            )
            if len(candidates) == 1:
                client = next(iter(candidates))
                if len(self.apps) == 1:
                    self.recent_focus[block] = time.monotonic()
                self.focus[client] = block
                self.blurred.get(client, set()).difference_update(
                    visible(layout or {}, block) | {block}
                )
        elif event == "client-focus-out":
            self.recent_focus.pop(block, None)
            group = visible(layout or {}, block) | {block}
            for client in self.apps:
                focused = self.focus.get(client)
                hinted = self.hints.get(client, (0, None))[1]
                if focused and focused != block and focused in group:
                    continue
                if len(self.apps) == 1 or focused == block or hinted == block:
                    self.blurred.setdefault(client, set()).update(group)
                if focused == block or (not focused and hinted in group):
                    self.focus.pop(client, None)
                    # tmux sends client-active even on a background SIGWINCH.
                    # The same tab needs affirmative focus before it can size
                    # again. Other tabs can still use resize-only clients.
                    # Keep a watermark. Otherwise the next audit can resurrect
                    # a hidden tab from the same stale server-side request.
                    self.hints[client] = (time.time(), None)
                    # Separate PTYs preserve order within a block only. A
                    # fast switch can arrive as A-in, B-in, B-out. Consider
                    # only explicit reports in the same short burst. An old
                    # unmatched focus must never revive a background tab.
                    cutoff = time.monotonic() - 0.1
                    pending = [
                        b
                        for b, at in self.recent_focus.items()
                        if at >= cutoff and b not in self.blurred.get(client, ())
                    ]
                    if len(pending) == 1 and visible(layout or {}, pending[0]):
                        self.focus[client] = pending[0]
                        return pending[0]
        elif event == "client-active" and len(self.apps) == 1 and not self.focus:
            self.resize(next(iter(self.apps)), block)

    def app_tag(self):
        """An opaque, tmux-safe identifier for the sole connected app."""
        return next(iter(self.apps)).encode().hex() if len(self.apps) == 1 else "-"

    def resume(self, signals, layout):
        """Rebuild explicit focus before replaying Rex's desired sizes."""
        # Terminal focus has no client ID. Never guess between apps.
        if len(self.apps) != 1 or self.focus:
            return
        active = []
        tag = self.app_tag()
        for block, signal in signals.items():
            action, _, client = signal.partition("/")
            if client != tag:
                continue
            if action == "out":
                self.report(block, "client-focus-out", layout)
            elif action == "in" and visible(layout, block):
                active.append(block)
        # A late blur from a sibling must not hide the focused split.
        if len(active) == 1:
            self.report(active[0], "client-focus-in", layout)
            self.recent_focus.clear()  # A saved report has no arrival time.

    def targets(self, layout):
        result = set()
        members = {
            b["block_id"]
            for window in layout.get("windows") or []
            for layer in window.get("layers") or []
            for b in layer.get("blocks", [])
        }
        for block in self.recent_focus.keys() - members:
            del self.recent_focus[block]
        for client in self.apps:
            blurred = self.blurred.get(client, set())
            blurred.intersection_update(members)
            focused = self.focus.get(client)
            group = visible(layout, focused) if focused else set()
            if focused and not group:
                self.focus.pop(client, None)
            hinted = self.hints.get(client, (0, None))[1]
            if not group and hinted and hinted not in blurred:
                group = visible(layout, hinted)
            result.update(group)
        return result


class SizeMonitor:
    """Optional, bounded Rex telemetry. Size failures never gate PTY joins."""

    def __init__(self, apply, again):
        self.apply = apply
        self.again = again
        self.tasks = {}
        self.limit = asyncio.Semaphore(4)
        self.error = None
        self.reset()

    def reset(self):
        for task in self.tasks.values():
            task.cancel()
        self.tasks.clear()
        self.visibility = Visibility()
        self.initial = True
        self.refresh = True
        self.failures = {}

    def forget(self, block):
        self.failures.pop(block, None)
        if task := self.tasks.pop(block, None):
            task.cancel()

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def read_size(self, block, visibility):
        try:
            async with self.limit:
                if visibility is not self.visibility or not visibility.apps:
                    return
                info = await backend.block_info(block, "size")
            if visibility is self.visibility:
                visibility.requested(block, info.get("desired") or [])
                self.failures.pop(block, None)
                self.apply()
        except (Unavailable, ValueError, KeyError, TypeError) as exc:
            if visibility is self.visibility and visibility.apps:
                failure = Failure.retry(exc, time.monotonic(), self.failures.get(block))
                self.failures[block] = failure
                self.again(failure.delay)
        finally:
            # A reconnect can schedule a fresh read under the same block ID
            # before the cancelled request has finished releasing its process.
            if self.tasks.get(block) is asyncio.current_task():
                del self.tasks[block]

    async def update(self, session, links, blocks, signals=None, layout=None):
        try:
            clients = await backend.api("session.list_clients", session_id=session)
            self.error = None
        except Unavailable as exc:
            self.error = str(exc)
            self.reset()
            self.apply()
            self.again(3)
            return
        previous = self.visibility.apps
        self.visibility.update_apps(clients.get("clients") or [])
        if self.initial:
            self.visibility.resume(signals or {}, layout or {})
            self.initial = False
        refresh = self.refresh or bool(self.visibility.apps - previous)
        eligible = {
            link["block"]
            for link in links.values()
            if self.visibility.apps
            and blocks.get(link.get("block"), {}).get("placement") == "placed"
        }
        for block in (self.failures.keys() | self.tasks.keys()) - eligible:
            self.forget(block)
        for block in eligible - self.tasks.keys():
            error = self.failures.get(block)
            if refresh or (error and time.monotonic() >= error.retry_at):
                self.tasks[block] = asyncio.create_task(self.read_size(block, self.visibility))
        self.refresh = False
        self.apply()
