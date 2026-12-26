"""Exercise Rex's app protocol, sizing and undo history over a local socket."""

import json
import time
import unittest

from test_bridge import BRIDGE, Sandbox, stop, wait_for
from websockets.sync.client import unix_connect


class AppProtocol(Sandbox):
    def setUp(self):
        super().setUp()
        self.start_rex()
        self.tmux("new-session", "-d", "-s", "0")
        self.tmux("new-window", "-dt", "0:")
        self.start_bridge()
        self.original = self.links(2)
        self.pids = self.source_windows()
        self.sid = self.status()["rex_session"]
        self.block = self.original["@0"]
        self.ws = unix_connect(
            path=str(self.home / "rex.sock"),
            uri="ws://localhost/api/control",
            subprotocols=["rex.control.v1"],
            compression=None,
            open_timeout=4,
            close_timeout=2,
        )
        self.addCleanup(self.ws.close)
        self.ws.send(
            json.dumps(
                {
                    "type": "hello",
                    "api_revision": 31,
                    "client": {"kind": "app", "name": "bridge-test", "platform": "linux"},
                }
            )
        )
        hello = json.loads(self.ws.recv(timeout=3))
        self.assertEqual(hello["type"], "welcome")
        self.assertEqual(hello["protocol"], "rex.control.v1")
        self.call("session.attach", session_id=self.sid)
        time.sleep(0.55)

    def call(self, method, **args):
        self.ws.send(
            json.dumps(
                {
                    "type": "request",
                    "id": "p",
                    "method": method,
                    "payload": args,
                }
            )
        )
        while True:
            data = json.loads(self.ws.recv(timeout=3))
            if data.get("type") == "event":
                continue
            self.assertNotIn("error", data, str(data.get("error")))
            self.assertEqual(data["id"], "p")
            return data.get("payload", {})

    def verify_restored(self):
        time.sleep(0.65)
        self.assertEqual(self.status()["rex_session"], self.sid)
        self.assertEqual(self.links(2), self.original)
        self.assertEqual(self.source_windows(), self.pids)
        self.assertFalse(any(x["pending_close"] for x in self.status()["links"]))

    def test_phone_focus_without_typing_and_desktop_handback(self):
        _, desktop = self.desktop("-t", "=0")
        wait_for(lambda: self.client_info(desktop) == "0 on")

        def resize(block, width):
            self.call(
                "com.superlogical.terminal.resize",
                session_id=self.sid,
                block_id=block,
                args={"columns": width, "rows": 23},
            )

        def focus(block, action):
            self.call(
                "block.event",
                session_id=self.sid,
                block_id=block,
                event={"type": "focus", "payload": {"action": action}},
            )

        def check(sizing, grid):
            def matches():
                current = {row["window"] for row in self.status()["links"] if row["sizing"]}
                size = self.tmux(
                    "display-message", "-pt", "0:@0", "#{window_width}x#{window_height}"
                )
                return current == sizing and size == grid

            wait_for(matches)

        a, b = self.block, self.original["@1"]
        self.call("session.own_block", session_id=self.sid, block_ids=[a], mode="request")
        resize(a, 65)
        focus(a, "in")
        check({"@0"}, "65x23")
        focus(a, "out")
        check(set(), "145x52")
        focus(b, "in")
        resize(b, 67)
        check({"@1"}, "145x52")
        resize(a, 69)
        time.sleep(0.35)  # Let the hidden tab's SIGWINCH and client-active arrive.
        check({"@1"}, "145x52")
        focus(b, "out")
        focus(a, "in")
        check({"@0"}, "69x23")
        self.ws.close()
        check(set(), "145x52")

    def reopen(self, action, restart=False):
        args = {"session_id": self.sid, "undoable": True}
        if action == "block.close":
            args["block_id"] = self.block
        self.call(action, **args)
        if restart:
            stop(self.daemon)
            self.daemon = self.spawn(BRIDGE, "watch")
        time.sleep(3.5 if restart else 0.8)
        result = self.call("client.undo_close")
        self.assertEqual(result["session_id"], self.sid)
        if action == "block.close":
            self.assertEqual(result["block_id"], self.block)
        self.verify_restored()

    def test_undo_block(self):
        self.reopen("block.close")

    def test_undo_session(self):
        self.reopen("session.destroy")

    def test_undo_block_with_controller_restart(self):
        self.reopen("block.close", restart=True)

    def test_undo_session_with_controller_restart(self):
        self.reopen("session.destroy", restart=True)

    def test_undo_while_old_relay_is_in_backoff(self):
        self.call("block.close", session_id=self.sid, block_id=self.block, undoable=True)
        stop(self.daemon)
        # Enter the five-second reconnect interval. At this point a new
        # controller only sees the still-running tmux view.
        time.sleep(8.3)
        self.start_bridge()
        time.sleep(3.1)
        self.assertFalse(self.status()["healthy"])
        self.assertEqual(self.call("client.undo_close")["block_id"], self.block)
        self.verify_restored()

    def transfer(self):
        target = self.call("session.create", label="transfer-destination")["session_id"]
        self.call("session.attach", session_id=target)
        bid = self.block
        wid = next(
            b["window_id"]
            for b in self.call("session.list_blocks", session_id=self.sid)["blocks"]
            if b["block_id"] == bid
        )
        self.call(
            "session.transfer_window", session_id=self.sid, to_session_id=target, window_id=wid
        )
        return target, wid

    def test_undo_transferred(self):
        target, wid = self.transfer()
        bid = self.block
        self.call("block.close", session_id=target, block_id=bid, undoable=True)
        time.sleep(0.8)
        self.assertEqual(self.call("client.undo_close")["block_id"], bid)
        self.assertEqual(self.source_windows(), self.pids)
        self.call(
            "session.transfer_window", session_id=target, to_session_id=self.sid, window_id=wid
        )
        self.verify_restored()

    def test_undo_transfer_after_recreating_source(self):
        target, _ = self.transfer()
        wait_for(lambda: any(row["transferred_to"] == target for row in self.status()["links"]))
        self.call("block.close", session_id=target, block_id=self.block, undoable=True)
        self.call("session.destroy", session_id=self.sid)
        wait_for(lambda: self.status()["rex_session"] != self.sid)
        self.assertEqual(self.call("client.undo_close")["block_id"], self.block)
        self.assertEqual(self.links(2)["@0"], self.block)
        self.assertEqual(self.source_windows(), self.pids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
