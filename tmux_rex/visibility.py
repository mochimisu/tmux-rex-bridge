"""Keep visibility hints separate from terminal identity and lifetime."""

import time
from datetime import datetime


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
        self.focus = {}

    def disconnect(self, client):
        self.apps.discard(client)
        self.hints.pop(client, None)
        self.focus.pop(client, None)

    def update_apps(self, clients):
        online = app_ids(clients)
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
            if stamp > self.hints.get(client, (0, None))[0]:
                self.hints[client] = (stamp, block)

    def report(self, block, event):
        if event == "client-focus-in":
            # DECSET 1004 has no client ID. With more than one app, only
            # associate the event when its size request identifies a client.
            candidates = (
                self.apps
                if len(self.apps) == 1
                else {c for c, (_, target) in self.hints.items() if target == block}
            )
            if len(candidates) == 1:
                self.focus[next(iter(candidates))] = block
        elif event == "client-focus-out":
            for client in self.apps:
                focused = self.focus.get(client)
                hinted = self.hints.get(client, (0, None))[1]
                if focused == block or (not focused and hinted == block):
                    self.focus.pop(client, None)
                    # Keep a watermark. Otherwise the next audit can resurrect
                    # a hidden tab from the same stale server-side request.
                    self.hints[client] = (time.time(), None)
        elif event == "client-active" and len(self.apps) == 1 and not self.focus:
            self.resize(next(iter(self.apps)), block)

    def targets(self, layout):
        result = set()
        for client in self.apps:
            focused = self.focus.get(client)
            group = visible(layout, focused) if focused else set()
            if focused and not group:
                self.focus.pop(client, None)
            hinted = self.hints.get(client, (0, None))[1]
            if not group and hinted:
                group = visible(layout, hinted)
            result.update(group)
        return result
