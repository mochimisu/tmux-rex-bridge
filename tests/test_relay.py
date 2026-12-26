"""Exercise a viewer on a real PTY with a local controller standing in for iOS."""

import asyncio
import json
import os
import pty
import select
import socket
import time
from unittest.mock import patch

from test_bridge import BRIDGE, Sandbox, resize, wait_for

from tmux_rex import helpers
from tmux_rex.visibility import Visibility


class NativeClient(Sandbox):
    def open_view(self, with_desktop=False):
        self.tmux("new-session", "-d", "-s", "0", "-x", "160", "-y", "48")
        key = "a" * 32
        generation = "e" * 32
        self.tmux("set-option", "-t", "0", "@trb_generation", generation)
        self.tmux("set-window-option", "-t", "0:@0", "@trb_key", key)
        if with_desktop:
            _, desktop = self.desktop("-t", "=0")
            wait_for(lambda: self.client_info(desktop) == "0 on")
        self.daemon_socket.parent.mkdir(mode=0o700)
        fake = socket.socket(socket.AF_UNIX)
        self.addCleanup(fake.close)
        fake.bind(str(self.daemon_socket))
        fake.listen()
        fake.settimeout(5)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        resize(master, 80, 24)
        self.listener = fake
        process = self.terminal(slave, [BRIDGE, "relay", key], REX_BLOCK="block:01234567-abcd")
        peer, _ = fake.accept()
        self.addCleanup(peer.close)
        peer.settimeout(5)
        stream = peer.makefile("rb", buffering=0)
        self.addCleanup(stream.close)
        self.assertEqual(json.loads(stream.readline())["key"], key)
        peer.sendall(
            json.dumps(
                {
                    "action": "bind",
                    "source": "$0",
                    "wid": "@0",
                    "key": key,
                    "generation": generation,
                }
            ).encode()
            + b"\n"
        )

        return master, process, peer, stream

    def test_upgrade_legacy_attach_hook_in_place(self):
        _, process, peer, stream = self.open_view()
        wait_for(lambda: json.loads(stream.readline())["event"] == "ready")
        original = self.source_windows()
        rows = self.tmux("list-clients", "-F", "#{session_id} #{client_name}").splitlines()
        sid, tty = next(row.split() for row in rows if "/dev/" in row)
        control = next(row.split()[1] for row in rows if "client-" in row)
        # Recreate the session settings and attach hook from the 2.0 relay.
        self.tmux("set-option", "-t", sid, "destroy-unattached", "on")
        self.tmux("set-option", "-ut", sid, "key-table")
        self.tmux("set-hook", "-t", sid, "after-new-window", "move-window -d -t '$0:'")
        self.tmux(
            "set-hook",
            "-t",
            sid,
            "client-attached",
            f"if-shell -F '#{{!=:#{{client_tty}},{tty}}}' 'switch-client -E -t $0' "
            f"'display-message -c {control} trb-ready'",
        )
        target = {"source": "$0", "wid": "@0", "key": "a" * 32, "generation": "e" * 32}
        with patch.dict(os.environ, self.env, clear=True):
            for _ in range(2):  # The same relay can outlive several controller upgrades.
                self.assertEqual(asyncio.run(helpers.upgrade(target)), (tty, sid))
        self.assertEqual(self.tmux("show-options", "-v", "-t", sid, "destroy-unattached"), "off")
        self.assertEqual(self.tmux("show-hooks", "-t", sid, "after-new-window"), "")
        self.assertEqual(self.tmux("show-options", "-v", "-t", sid, "key-table"), "trb-" + "e" * 32)
        self.assertEqual(self.source_windows(), original)
        peer.sendall(b'{"action":"release"}\n')
        self.assertEqual(process.wait(timeout=6), 0)

    def test_sizing_focus_and_terminal_fidelity(self):
        master, process, peer, stream = self.open_view()

        def grid():
            return self.tmux("display-message", "-pt", "0:@0", "#{window_width}x#{window_height}")

        def event(name):
            for _ in range(8):
                if json.loads(stream.readline())["event"] == name:
                    return True
            return False

        wait_for(lambda: "ignore-size" in self.tmux("list-clients", "-F", "#{client_flags}"))
        self.assertEqual(grid(), "160x48")
        resize(master, 61, 27)
        time.sleep(0.15)
        self.assertEqual(grid(), "160x48")
        os.write(master, b"\x1b[I")
        self.assertTrue(event("client-focus-in"))
        peer.sendall(b'{"sizing":true}\n')
        wait_for(lambda: grid() == "61x27")
        os.write(master, b"printf 'token-%s\\n' unique\r")
        wait_for(lambda: "token-unique" in self.tmux("capture-pane", "-pt", "0:@0"))
        self.assertEqual(self.tmux("capture-pane", "-pt", "0:@0").count("token-unique"), 1)
        resize(master, 70, 31)
        wait_for(lambda: grid() == "70x31")
        _, desktop = self.desktop()
        wait_for(lambda: self.client_info(desktop) == "0 on" and grid() == "145x52")
        os.write(master, b"\x1b[O")
        self.assertTrue(event("client-focus-out"))
        peer.sendall(b'{"sizing":false}\n')
        wait_for(lambda: "ignore-size" in self.tmux("list-clients", "-F", "#{client_flags}"))
        resize(master, 38, 19)
        time.sleep(0.15)
        self.assertEqual(grid(), "145x52")
        peer.sendall(b'{"action":"release"}\n')
        self.assertEqual(process.wait(timeout=6), 0)
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "0")

    def test_drift_while_registration_is_stalled(self):
        _, process, peer, stream = self.open_view()
        wait_for(lambda: json.loads(stream.readline())["event"] == "ready")
        stream.close()
        peer.close()
        stalled, _ = self.listener.accept()
        self.addCleanup(stalled.close)
        stalled.settimeout(3)
        self.assertIn(b'"join"', stalled.recv(4096))
        tty = next(
            line
            for line in self.tmux("list-clients", "-F", "#{client_tty}").splitlines()
            if line.startswith("/dev/")
        )
        self.tmux("switch-client", "-c", tty, "-t", "=0")
        self.assertEqual(process.wait(timeout=4), 0)
        self.assertEqual(set(self.source_windows()), {"@0"})

    def test_background_resize_does_not_undo_blur(self):
        master, relay, peer, stream = self.open_view(with_desktop=True)
        block = "block:01234567-abcd"
        visibility = Visibility()
        visibility.update_apps([{"client_id": "phone", "info": {"kind": "app"}}])
        layout = {"windows": [{"layers": [{"blocks": [{"block_id": block}]}]}]}
        sizing = False

        def pump(seconds=0.6):
            nonlocal sizing
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if not select.select([peer], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                event = json.loads(stream.readline())["event"]
                visibility.report(block, event)
                desired = block in visibility.targets(layout)
                if desired != sizing:
                    sizing = desired
                    peer.sendall(json.dumps({"sizing": sizing}).encode() + b"\n")
            return self.tmux("display-message", "-pt", "0:@0", "#{window_width}x#{window_height}")

        self.assertEqual(pump(), "145x52")
        os.write(master, b"\x1b[I")
        self.assertEqual(pump(), "80x24")
        os.write(master, b"\x1b[O")
        self.assertEqual(pump(), "145x52")
        resize(master, 58, 27)
        actual = pump()
        peer.sendall(b'{"action":"release"}\n')
        relay.wait(timeout=5)
        self.assertEqual(actual, "145x52", "The blurred PTY reclaimed the grid")
