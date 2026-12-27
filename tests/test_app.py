"""Exercise Rex's app protocol, sizing and undo history over a local socket."""

import json
import os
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
        self.connect_app()

    def connect_app(self):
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
        wait_for(lambda: self.status()["apps"] == 1)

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

    def source_desktop(self):
        master, desktop = self.desktop("-t", "=0")
        wait_for(lambda: self.client_info(desktop) == "0 on")
        return master, desktop

    def own(self, *blocks):
        self.call("session.own_block", session_id=self.sid, block_ids=list(blocks), mode="request")

    def resize(self, block, width):
        self.call(
            "com.superlogical.terminal.resize",
            session_id=self.sid,
            block_id=block,
            args={"columns": width, "rows": 23},
        )

    def focus(self, block, action):
        self.call(
            "block.event",
            session_id=self.sid,
            block_id=block,
            event={"type": "focus", "payload": {"action": action}},
        )

    def grid(self, wid="@0"):
        return self.tmux("display-message", "-pt", "0:" + wid, "#{window_width}x#{window_height}")

    def check_grid(self, sizing, grid):
        def matches():
            current = {row["window"] for row in self.status()["links"] if row["sizing"]}
            return current == sizing and self.grid() == grid

        wait_for(matches)

    def test_phone_focus_without_typing_and_desktop_handback(self):
        self.source_desktop()
        a, b = self.block, self.original["@1"]
        self.own(a)
        self.resize(a, 65)
        self.focus(a, "in")
        self.check_grid({"@0"}, "65x23")
        self.focus(a, "out")
        self.check_grid(set(), "145x52")
        self.focus(b, "in")
        self.resize(b, 67)
        self.check_grid({"@1"}, "145x52")
        self.resize(a, 69)
        time.sleep(0.35)  # Let the hidden tab's SIGWINCH and client-active arrive.
        self.check_grid({"@1"}, "145x52")
        self.focus(b, "out")
        self.focus(a, "in")
        self.check_grid({"@0"}, "69x23")
        self.ws.close()
        self.check_grid(set(), "145x52")

    def test_watcher_crash_releases_grid_and_guards_hidden_tabs(self):
        _, desktop = self.source_desktop()
        self.own(self.block)
        self.resize(self.block, 63)
        self.focus(self.block, "in")
        self.check_grid({"@0"}, "63x23")
        self.daemon.kill()
        self.daemon.wait(timeout=5)
        wait_for(lambda: self.grid() == "145x52")
        stop(desktop)
        wait_for(lambda: not self.client_info(desktop))
        self.resize(self.block, 42)
        time.sleep(0.35)
        self.assertEqual(self.grid(), "145x52")
        self.start_bridge()
        self.assertEqual(self.original, self.links(2))
        self.assertEqual(self.pids, self.source_windows())
        self.check_grid({"@0"}, "42x23")
        self.focus(self.block, "out")
        wait_for(lambda: not any(link["sizing"] for link in self.status()["links"]))

    def test_rapid_tab_switches_across_watcher_restart(self):
        self.source_desktop()
        a, b = self.block, self.original["@1"]
        self.own(a, b)
        self.resize(a, 61)
        self.resize(b, 69)
        # Rex can already consider the first tab focused at attach. Start
        # with an explicit transition before testing back-to-back events.
        self.focus(a, "out")
        self.focus(a, "in")
        self.check_grid({"@0"}, "61x23")
        for i in range(8):
            if i == 4:
                self.daemon.kill()
                self.daemon.wait(timeout=5)
                self.start_bridge()
                self.assertEqual(self.links(2), self.original)
                self.check_grid({"@0"}, "61x23")
            self.focus(a, "out")
            self.focus(b, "in")
            self.check_grid({"@1"}, "145x52")
            wait_for(lambda: self.grid("@1") == "69x23")
            self.focus(b, "out")
            self.focus(a, "in")
            self.check_grid({"@0"}, "61x23")
        # Exercise input queues with no wait for a grid change between
        # transitions. Different PTYs can deliver these in different batches.
        for current, target, wid, grid in ((a, b, "@1", "145x52"), (b, a, "@0", "61x23")):
            for _ in range(16):
                self.focus(current, "out")
                self.focus(target, "in")
                self.focus(target, "out")
                self.focus(current, "in")
            self.focus(current, "out")
            self.focus(target, "in")
            time.sleep(0.3)
            self.check_grid({wid}, grid)
            stop(self.daemon)
            self.start_bridge()
            self.assertEqual(self.links(2), self.original)
            self.check_grid({wid}, grid)

    def test_restart_does_not_restore_an_older_tab_with_an_omitted_blur(self):
        self.source_desktop()
        a, b = self.block, self.original["@1"]
        self.own(a, b)
        self.resize(a, 64)
        self.resize(b, 69)
        self.focus(a, "out")
        self.focus(a, "in")
        self.check_grid({"@0"}, "64x23")
        time.sleep(0.2)
        # The app never sent A-out. B-in still supersedes A-in.
        self.focus(b, "in")
        self.check_grid({"@1"}, "145x52")
        self.focus(b, "out")
        self.check_grid(set(), "145x52")
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.links(2), self.original)
        wait_for(lambda: self.status()["apps"] == 1)
        self.resize(a, 46)
        time.sleep(0.4)
        self.check_grid(set(), "145x52")
        self.focus(a, "out")
        self.focus(a, "in")
        self.check_grid({"@0"}, "46x23")

    def test_blur_survives_watcher_outage(self):
        self.source_desktop()
        self.own(self.block)
        self.resize(self.block, 63)
        for before in (True, False):
            self.focus(self.block, "in")
            self.check_grid({"@0"}, "63x23")
            if before:
                self.focus(self.block, "out")
                self.check_grid(set(), "145x52")
            self.daemon.kill()
            self.daemon.wait(timeout=5)
            if not before:
                self.focus(self.block, "out")
            wait_for(lambda: self.grid() == "145x52")
            self.start_bridge()
            self.assertEqual(self.links(2), self.original)
            wait_for(lambda: self.status()["apps"] == 1)
            time.sleep(0.4)
            self.assertEqual(self.grid(), "145x52")
            self.resize(self.block, 48)
            time.sleep(0.4)
            self.assertEqual(self.grid(), "145x52")
            self.assertFalse(any(link["sizing"] for link in self.status()["links"]))
            self.resize(self.block, 63)
        self.focus(self.block, "in")
        self.check_grid({"@0"}, "63x23")

    def test_controller_restart_preserves_a_split_with_one_blurred_tile(self):
        self.source_desktop()
        a = self.block
        other = json.loads(self.rex("split", "-s", self.sid, "-b", a, "--json", "--focus=false"))[
            "block_ids"
        ][0]
        links = self.links(3)
        wid = next(w for w, b in links.items() if b == other)
        self.own(a, other)
        self.resize(a, 71)
        self.resize(other, 62)
        self.focus(a, "in")
        self.check_grid({"@0", wid}, "71x23")
        self.focus(other, "in")
        self.focus(a, "out")
        self.resize(other, 69)
        wait_for(lambda: self.grid(wid) == "69x23")
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.links(3), links)
        self.resize(other, 56)
        self.check_grid({"@0", wid}, "71x23")
        wait_for(lambda: self.grid(wid) == "56x23")

    def test_reconnect_reads_tmux_blur_even_if_the_hook_was_skipped(self):
        self.source_desktop()
        self.own(self.block)
        self.resize(self.block, 63)
        self.focus(self.block, "out")
        self.focus(self.block, "in")
        self.check_grid({"@0"}, "63x23")
        stop(self.daemon)
        wait_for(lambda: self.grid() == "145x52")
        fmt = "#{session_id} #{@trb_block}"
        sid = next(
            row.split()[0]
            for row in self.tmux("list-clients", "-F", fmt).splitlines()
            if row.endswith(self.block)
        )
        # Model focus-out in the middle of tmux processing client-closed.
        # The client flag changes, but our previous explicit report remains.
        self.tmux("set-hook", "-ut", sid, "client-focus-out")
        self.focus(self.block, "out")
        fmt = "#{@trb_focus} #{client_flags}"

        def blurred():
            line = self.tmux("display-message", "-pt", sid, fmt)
            return line.startswith("in/") and "focused" not in line

        wait_for(blurred)
        self.start_bridge()
        self.assertEqual(self.links(2), self.original)
        wait_for(lambda: self.status()["apps"] == 1)
        self.resize(self.block, 41)
        time.sleep(0.4)
        self.check_grid(set(), "145x52")
        self.focus(self.block, "in")
        self.check_grid({"@0"}, "41x23")

    def test_app_focus_is_scoped_and_survives_desktop_switch_and_rename(self):
        master, _ = self.source_desktop()
        a, b = self.block, self.original["@1"]
        self.own(a, b)
        self.resize(a, 64)
        self.check_grid({"@0"}, "64x23")
        self.focus(a, "out")
        self.check_grid(set(), "145x52")
        self.focus(a, "in")
        self.check_grid({"@0"}, "64x23")
        os.write(master, b"hello\x15")
        wait_for(lambda: self.grid() == "145x52")
        os.write(master, b"\x02n")
        wait_for(lambda: self.grid() == "64x23")
        self.resize(b, 68)
        self.tmux("rename-session", "-t", "=0", "other")
        wait_for(lambda: self.status()["tmux_session"] == "other")
        self.tmux("rename-session", "-t", "=other", "0")
        wait_for(lambda: self.status()["tmux_session"] == "0")
        self.check_grid({"@0"}, "64x23")
        self.ws.close()
        wait_for(lambda: not self.status()["apps"])
        self.connect_app()
        self.own(b)
        self.resize(b, 61)
        wait_for(lambda: self.grid("@1") == "61x23")
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.links(2), self.original)
        self.resize(b, 53)
        wait_for(lambda: self.grid("@1") == "53x23")
        self.assertEqual({row["window"] for row in self.status()["links"] if row["sizing"]}, {"@1"})

    def test_session_hook_cannot_suppress_watcher_loss_cleanup(self):
        self.source_desktop()
        self.tmux("set-hook", "-t", "0", "client-closed", "set-option -g @custom ran")
        self.own(self.block)
        self.resize(self.block, 63)
        self.check_grid({"@0"}, "63x23")
        self.daemon.kill()
        self.daemon.wait(timeout=5)
        wait_for(lambda: self.grid() == "145x52", timeout=4)
        self.ws.close()
        self.stop_rex()
        wait_for(lambda: self.tmux("list-sessions", "-F", "#{session_name}") == "0", timeout=5)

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

    def test_undo_after_extended_controller_outage(self):
        self.call("block.close", session_id=self.sid, block_id=self.block, undoable=True)
        stop(self.daemon)
        # Only tmux knows the native terminal is still alive. The block is
        # absent from Rex snapshots until the app undoes the close.
        time.sleep(8.3)
        self.start_bridge()
        time.sleep(3.1)
        self.assertFalse(self.status()["healthy"])
        self.assertTrue(self.status()["waiting_for_undo"])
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
