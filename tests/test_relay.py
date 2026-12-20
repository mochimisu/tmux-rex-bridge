"""Exercise a viewer on a real PTY with a local controller standing in for iOS."""

import json
import os
import pty
import socket
import subprocess
import time

from test_bridge import BRIDGE, Sandbox, controlling_tty, resize, stop, wait_for


class NativeClient(Sandbox):
    def test_sizing_focus_and_terminal_fidelity(self):
        self.tmux("new-session", "-d", "-s", "0", "-x", "160", "-y", "48")
        key = "a" * 32
        generation = "e" * 32
        self.tmux("set-option", "-t", "0", "@trb_generation", generation)
        self.tmux("set-window-option", "-t", "0:@0", "@trb_key", key)
        self.daemon_socket.parent.mkdir(mode=0o700)
        fake = socket.socket(socket.AF_UNIX)
        self.addCleanup(fake.close)
        fake.bind(str(self.daemon_socket))
        fake.listen()
        fake.settimeout(5)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        resize(master, 80, 24)
        process = subprocess.Popen(
            [BRIDGE, "relay", key],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**self.env, "REX_BLOCK": "block:01234567-abcd"},
            preexec_fn=controlling_tty,
            cwd=self.home,
        )
        self.addCleanup(stop, process)
        os.close(slave)
        peer, _ = fake.accept()
        self.addCleanup(peer.close)
        peer.settimeout(5)
        stream = peer.makefile("rb")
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
