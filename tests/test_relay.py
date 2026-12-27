"""Drive the admission and tmux control channels with real terminal PTYs."""

import asyncio
import json
import os
import pty
import select
import socket
import subprocess
import time
from unittest.mock import patch

from test_bridge import BRIDGE, Sandbox, resize, stop, wait_for

from tmux_rex import helpers, native
from tmux_rex.backends import Source, Unavailable, tmux
from tmux_rex.common import encode
from tmux_rex.visibility import Visibility


class NativeClient(Sandbox):
    block = "block:01234567-abcd"
    key = "a" * 32
    generation = "e" * 32

    def open_view(self, with_desktop=False, before_attach=None):
        self.tmux("new-session", "-d", "-s", "0", "-x", "160", "-y", "48")
        self.tmux("set-option", "-t", "0", "@trb_generation", self.generation)
        self.tmux("set-window-option", "-t", "0:@0", "@trb_key", self.key)
        if with_desktop:
            _, desktop = self.desktop("-t", "=0")
            wait_for(lambda: self.client_info(desktop) == "0 on")
        self.daemon_socket.parent.mkdir(mode=0o700)
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(str(self.daemon_socket))
        self.listener.listen()
        self.listener.settimeout(5)
        self.control = subprocess.Popen(
            ["tmux", "-S", self.sock, "-C", "attach-session", "-E", "-f", "no-output", "-t", "=0"],
            cwd=self.home,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            bufsize=0,
        )
        self.addCleanup(self.control.stdout.close)
        self.addCleanup(self.close_control)
        wait_for(lambda: self.client_info(self.control))
        self.src = Source("$0", self.generation, "0", str(self.sock))
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        resize(master, 80, 24)
        self.consume_display(master)
        self.tty = os.ttyname(slave)
        process = self.terminal(slave, [BRIDGE, "relay", self.key], REX_BLOCK=self.block)
        peer, _ = self.listener.accept()
        with peer, peer.makefile("rb", buffering=0) as stream:
            peer.settimeout(5)
            request = json.loads(stream.readline())
            self.assertEqual(request["key"], self.key)
            self.assertEqual(request["tty"], self.tty)
            self.assertEqual(request["pid"], process.pid)
            self.assertEqual(request["protocol"], 3)
            target = {
                "action": "bind",
                "source": "$0",
                "wid": "@0",
                "generation": self.generation,
                "key": self.key,
                "tmux_socket": str(self.sock),
            }
            terminals = native.Terminals("c" * 32)
            with patch.dict(os.environ, self.env, clear=True):
                asyncio.run(terminals.connect(self.src, "client-" + str(self.control.pid), None))
                terminals.control = self.control.stdin
                target.update(asyncio.run(terminals.provision(self.src, target, request)))
            self.view = terminals.pending[self.block][0]
            if before_attach:
                before_attach()
            peer.sendall(encode(target))
            self.assertEqual(stream.read(), b"", "launcher held its RPC socket open")
        if not before_attach:
            wait_for(lambda: self.client_info(process))
            self.assertTrue(self.client_info(process).startswith(target["view"] + " "))
        return master, process

    def close_control(self):
        self.control.stdin.close()
        if self.control.poll() is None:
            self.control.wait(timeout=5)

    def command(self, command):
        self.control.stdin.write((command + "\n").encode())

    def grid(self):
        return self.tmux("display-message", "-pt", "0:@0", "#{window_width}x#{window_height}")

    def events(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            stream = self.control.stdout
            if not select.select([stream], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            line = stream.readline()
            if not line:
                raise AssertionError("Shared control channel terminated")
            if line.startswith(b"%message trb-"):
                event, key = line.decode().strip().removeprefix("%message trb-").split(":")
                self.assertEqual(key, self.key)
                yield event

    def release(self, process):
        self.command(self.view.guarded("detach-client -t " + self.tty))
        self.assertEqual(process.wait(timeout=6), 0)
        self.close_control()
        wait_for(lambda: self.tmux("list-sessions", "-F", "#{session_name}") == "0")

    def test_upgrade_legacy_attach_hook_in_place(self):
        _, process = self.open_view()
        original = self.source_windows()
        sid, tty = self.view.sid, self.tty
        control = "client-" + str(self.control.pid)
        # Recreate the two-client session and attachment hook of a 2.0 relay.
        self.tmux("switch-client", "-E", "-c", control, "-t", sid)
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
        target = {"source": "$0", "wid": "@0", "key": self.key, "generation": self.generation}
        with patch.dict(os.environ, self.env, clear=True):
            for _ in range(2):
                self.assertEqual(asyncio.run(helpers.upgrade(target)), (tty, sid))
        self.assertEqual(self.tmux("show-options", "-v", "-t", sid, "destroy-unattached"), "off")
        self.assertEqual(self.tmux("show-hooks", "-t", sid, "after-new-window"), "")
        self.assertEqual(
            self.tmux("show-options", "-v", "-t", sid, "key-table"), "trb-" + self.generation
        )
        self.assertEqual(self.source_windows(), original)
        # The old relay closed its terminal first and its control pipe last.
        self.command(self.view.guarded("detach-client -t " + tty))
        self.assertEqual(process.wait(timeout=5), 0)
        self.close_control()
        self.assertEqual(self.source_windows(), original)

    def test_orphaned_legacy_view_survives_first_controller_upgrade(self):
        self.tmux("new-session", "-ds", "rx-0123456789")
        self.tmux("set-option", "-t", "rx-0123456789", "@trb_internal", "view")
        self.tmux("set-window-option", "-t", "rx-0123456789:@0", "@trb_key", self.key)
        self.tmux("new-session", "-ds", "rx-9876543210")
        self.tmux("set-option", "-t", "rx-9876543210", "@trb_internal", "view")
        self.tmux("set-window-option", "-t", "rx-9876543210:@1", "@trb_key", "d" * 32)
        original = self.tmux("list-panes", "-a", "-F", "#{pane_pid}")
        with patch.dict(os.environ, self.env, clear=True):
            asyncio.run(helpers.preserve_legacy_jobs(self.generation, {self.key: {"wid": "@0"}}))
        self.assertEqual(
            self.tmux("show-options", "-qv", "-t", "rx-0123456789", "@trb_origin"), self.generation
        )
        self.assertEqual(self.tmux("show-options", "-qv", "-t", "rx-9876543210", "@trb_origin"), "")
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_pid}"), original)

    def test_sizing_focus_and_terminal_fidelity(self):
        master, process = self.open_view()
        self.assertEqual(self.grid(), "160x48")
        resize(master, 61, 27)
        time.sleep(0.15)
        self.assertEqual(self.grid(), "160x48")
        os.write(master, b"\x1b[I")
        self.assertIn("client-focus-in", self.events(3))
        self.command(self.view.resize(True))
        wait_for(lambda: self.grid() == "61x27")
        os.write(master, b"printf 'token-%s\\n' unique\r")
        wait_for(lambda: "token-unique" in self.tmux("capture-pane", "-pt", "0:@0"))
        self.assertEqual(self.tmux("capture-pane", "-pt", "0:@0").count("token-unique"), 1)
        resize(master, 70, 31)
        wait_for(lambda: self.grid() == "70x31")
        _, desktop = self.desktop()
        wait_for(lambda: self.client_info(desktop) == "0 on" and self.grid() == "145x52")
        os.write(master, b"\x1b[O")
        self.assertIn("client-focus-out", self.events(3))
        self.command(self.view.resize(False))
        wait_for(lambda: "ignore-size" in self.tmux("list-clients", "-F", "#{client_flags}"))
        resize(master, 38, 19)
        time.sleep(0.15)
        self.assertEqual(self.grid(), "145x52")
        self.release(process)

    def test_drift_while_controller_is_offline(self):
        _, process = self.open_view()
        self.close_control()
        self.tmux("switch-client", "-c", self.tty, "-t", "=0")
        self.assertEqual(process.wait(timeout=3), 0)
        self.assertEqual(set(self.source_windows()), {"@0"})

    def test_focus_does_not_consume_prefix(self):
        master, process = self.open_view()
        os.write(master, b"\x02")
        wait_for(lambda: "-prefix" in self.tmux("list-clients", "-F", "#{client_key_table}"))
        self.command(self.view.resize(True))
        wait_for(lambda: self.grid() == "80x24")
        os.write(master, b"[")
        wait_for(lambda: self.tmux("display-message", "-pt", "0:@0", "#{pane_in_mode}") == "1")
        self.release(process)

    def test_desktop_detach_does_not_evict_guard_while_watcher_is_offline(self):
        master, process = self.open_view()
        self.close_control()
        _, desktop = self.desktop("-d", "-t", "=0")
        wait_for(lambda: self.client_info(desktop) == "0 on" and self.grid() == "145x52")
        stop(desktop)
        wait_for(lambda: not self.client_info(desktop))
        resize(master, 44, 17)
        time.sleep(0.35)
        self.assertIsNone(process.poll())
        self.assertEqual(self.grid(), "145x52")

    def test_unrelated_detach_during_admission(self):
        def detach_desktop():
            _, desktop = self.desktop("-t", "=0")
            wait_for(lambda: self.client_info(desktop) == "0 on")
            stop(desktop)
            wait_for(lambda: not self.client_info(desktop))

        _, process = self.open_view(before_attach=detach_desktop)
        wait_for(lambda: self.client_info(process))
        self.release(process)

    def test_lost_watcher_cancels_unattached_ticket(self):
        def cancel_ticket():
            self.close_control()
            wait_for(lambda: not self.tmux("list-clients"))

        _, process = self.open_view(before_attach=cancel_ticket)
        process.wait(timeout=4)
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "0")
        self.assertEqual(set(self.source_windows()), {"@0"})

    def test_guard_disappearing_before_exec_aborts_attach(self):
        def detach_guard():
            guard = self.tmux("wait-for", "-El", "client-session-changed")
            self.tmux("detach-client", "-t", guard)
            wait_for(
                lambda: not self.tmux("wait-for", "-El", "client-session-changed", check=False)
            )

        _, process = self.open_view(before_attach=detach_guard)
        process.wait(timeout=4)
        self.assertNotIn(self.tty, self.tmux("list-clients", "-F", "#{client_tty}"))
        self.assertEqual(set(self.source_windows()), {"@0"})

    def test_recycled_numeric_ids_cannot_claim_another_servers_jobs(self):
        self.tmux("new-session", "-ds", "0")
        self.tmux("set-option", "-t", "0", "@trb_generation", self.generation)
        self.tmux("set-window-option", "-t", "0:@0", "@trb_key", self.key)
        src = Source("$0", self.generation, "0", str(self.sock))
        target = {"source": "$0", "wid": "@0", "generation": self.generation, "key": self.key}
        snapshot = [
            "list-windows",
            "-a",
            "-F",
            "#{session_name} #{window_id} #{pane_pid} #{key-table} #{@trb_owner}",
        ]
        before = []

        async def replace_server(*args):
            if args[0] == "link-window":
                self.tmux("kill-server")
                # kill-server can reply before its listening socket closes.
                # Require the replacement to reuse exactly $0 and $1.
                wait_for(
                    lambda: (
                        self.tmux("new-session", "-ds", "first", "-P", "-F", "#{session_id}")
                        == "$0"
                    )
                )
                self.assertEqual(
                    self.tmux("new-session", "-ds", "second", "-P", "-F", "#{session_id}"), "$1"
                )
                before.append(self.tmux(*snapshot))
            return await tmux(*args)

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(native, "tmux", replace_server),
            self.assertRaises(Unavailable),
        ):
            asyncio.run(native.prepare(src, target, "c" * 32, self.block, "/dev/pts/1", 100))
        self.assertEqual(before, [self.tmux(*snapshot)])
        self.assertEqual(self.tmux("show-hooks", "-t", "second", "window-linked"), "")

    def test_identity_change_between_admission_and_exec(self):
        def replace_key():
            self.tmux("set-window-option", "-t", "0:@0", "@trb_key", "d" * 32)

        _, process = self.open_view(before_attach=replace_key)
        process.wait(timeout=3)
        self.assertNotIn(self.tty, self.tmux("list-clients", "-F", "#{client_tty}"))
        self.assertEqual(set(self.source_windows()), {"@0"})

    def test_background_resize_does_not_undo_blur(self):
        master, process = self.open_view(with_desktop=True)
        visibility = Visibility()
        visibility.update_apps([{"client_id": "phone", "info": {"kind": "app"}}])
        layout = {"windows": [{"layers": [{"blocks": [{"block_id": self.block}]}]}]}
        sizing = False

        def pump():
            nonlocal sizing
            for event in self.events(0.6):
                visibility.report(self.block, event)
                desired = self.block in visibility.targets(layout)
                if desired != sizing:
                    sizing = desired
                    self.command(self.view.resize(sizing))
            return self.grid()

        self.assertEqual(pump(), "145x52")
        os.write(master, b"\x1b[I")
        self.assertEqual(pump(), "80x24")
        os.write(master, b"\x1b[O")
        self.assertEqual(pump(), "145x52")
        resize(master, 58, 27)
        self.assertEqual(pump(), "145x52", "The blurred PTY reclaimed the grid")
        self.release(process)
