"""Process counts, control outages and server-side protection on stock tmux."""

import json
import os
import pwd
import shutil
import signal
import time
from pathlib import Path

from test_bridge import BRIDGE, Sandbox, stop, wait_for


class NativeLifecycle(Sandbox):
    def launch(self, count):
        self.start_rex()
        self.tmux("new-session", "-ds", "0", "-x", "155", "-y", "51")
        for _ in range(count - 1):
            self.tmux("new-window", "-dt", "0:")
        self.start_bridge()
        return self.links(count)

    def clients(self):
        fmt = "#{client_name} #{client_pid} #{client_control_mode} #{session_id} #{@trb_block}"
        return [row.split() for row in self.tmux("list-clients", "-F", fmt).splitlines()]

    def controls(self):
        return {row[0] for row in self.clients() if row[2] == "1"}

    def terminals(self):
        return {row[-1]: int(row[1]) for row in self.clients() if row[2] == "0" and len(row) == 5}

    def test_one_native_process_per_window_in_either_direction(self):
        (self.home / ".bashrc").write_text((self.home / ".zshrc").read_text())
        self.launch(6)
        sid = self.status()["rex_session"]
        for shell in ("bash", "zsh"):
            self.rex(
                "window",
                "new",
                "-s",
                sid,
                "--json",
                "--shell=none",
                "--",
                shutil.which(shell),
                "-i",
            )
        links = self.links(8)
        self.assertEqual(len(self.clients()), len(links) + 2)
        self.assertEqual(len(self.controls()), 2)
        self.assertTrue(all(row["native"] for row in self.status()["links"]))
        clients = self.terminals()
        self.assertEqual(set(clients), set(links.values()))
        for block, pid in clients.items():
            # This also detects a Python relay or idle login shell as the
            # parent even if tmux itself only sees one client per window.
            child = json.loads(self.rex("block", "call", "-b", block, "process"))["child"]
            self.assertEqual(child["pid"], pid)
        original = self.source_windows()
        for _ in range(2):
            self.daemon.kill()
            self.daemon.wait(timeout=5)
            wait_for(lambda: len(self.controls()) == 1)
            self.assertEqual(self.terminals(), clients)
            self.start_bridge()
            self.assertEqual(self.links(8), links)
            self.assertEqual(self.source_windows(), original)
            self.assertEqual(self.terminals(), clients)
            self.assertEqual(len(self.controls()), 2)

    def test_continue_typing_without_controller_and_repair_guard(self):
        links = self.launch(3)
        clients = self.terminals()
        guard = self.tmux("list-clients", "-F", "#{client_name} #{@trb_guard_pid}")
        anchor = next(row.split()[0] for row in guard.splitlines() if len(row.split()) == 2)
        self.assertIn(anchor, self.controls())
        old = {r[1] for r in self.clients() if r[2] == "1"}
        self.tmux("detach-client", "-t", anchor)
        wait_for(
            lambda: (
                len(self.controls()) == 2
                and any(r[1] not in old for r in self.clients() if r[2] == "1")
            )
        )
        self.assertEqual(self.terminals(), clients)
        self.daemon.kill()
        self.daemon.wait(timeout=5)
        wait_for(lambda: len(self.controls()) == 1)
        for wid, block in links.items():
            self.rex("send", "-b", block, "printf 'offline-%s\\n' " + wid)
            self.rex("send-key", "-b", block, "enter")

        def captured(wid):
            output = self.tmux("capture-pane", "-pt", "0:" + wid)
            return output if "offline-" + wid in output else None

        for wid in links:
            output = wait_for(lambda wid=wid: captured(wid))
            for other in links.keys() - {wid}:
                self.assertNotIn("offline-" + other, output)
        self.start_bridge()
        self.assertEqual(self.links(3), links)
        self.assertEqual(self.terminals(), clients)

    def test_shared_guard_and_helpers_exit_with_the_last_terminal(self):
        self.launch(6)
        shells = self.source_windows()
        stop(self.daemon)
        wait_for(lambda: len(self.controls()) == 1)
        self.stop_rex()
        wait_for(lambda: not self.clients())
        wait_for(lambda: self.tmux("list-sessions", "-F", "#{session_name}") == "0")
        self.assertEqual(self.source_windows(), shells)

    def test_watcher_restart_reuses_a_single_guard_for_new_windows(self):
        self.launch(1)
        original = self.terminals()
        stop(self.daemon)
        wait_for(lambda: len(self.controls()) == 1)
        guard = self.controls().pop()
        self.tmux("new-window", "-dt", "0:")
        self.start_bridge()
        self.links(2)
        self.assertLess(original.items(), self.terminals().items())
        self.assertEqual(len(self.controls()), 2)
        self.assertIn(guard, self.controls())
        self.assertIn(guard, self.tmux("wait-for", "-El", "client-session-changed").splitlines())

    def test_rapid_rex_restart_with_stale_controller_snapshot(self):
        original = self.launch(3)
        jobs = self.source_windows()
        os.kill(self.daemon.pid, signal.SIGSTOP)
        try:
            self.stop_rex()
            wait_for(lambda: not self.terminals())
            self.start_rex()
            # Restored login shells can request admission before the
            # controller sees its old PTYs disconnect.
            time.sleep(0.5)
        finally:
            os.kill(self.daemon.pid, signal.SIGCONT)
        wait_for(lambda: len(self.terminals()) == 3, timeout=25)
        restored = self.links(3)
        self.assertEqual(self.source_windows(), jobs)
        self.assertFalse(self.status()["independent_shells"])
        # Build accounts can have /noshell in passwd. Those Rex terminals
        # exit immediately and can only be recovered as new blocks.
        if Path(pwd.getpwuid(os.getuid()).pw_shell).name == "zsh":
            self.assertEqual(restored, original)

    def test_offline_guard_covers_other_views_and_destination_local_hooks(self):
        original = self.launch(4)
        jobs = self.source_windows()
        rows = {r[-1]: r for r in self.clients() if len(r) == 5}
        self.tmux("new-session", "-ds", "third")
        self.tmux(
            "set-hook", "-t", "third", "client-session-changed", "set-option -t third @test yes"
        )
        stop(self.daemon)
        wait_for(lambda: len(self.controls()) == 1)
        guard = self.controls().pop()
        for wid, dest in (("@1", "=0"), ("@2", rows[original["@0"]][3]), ("@3", "=third")):
            tty, _, _, sid, _ = rows[original[wid]]
            # No original helper survives to look for the misplaced client.
            self.tmux("switch-client", "-c", tty, "-t", dest, ";", "kill-session", "-t", sid)
            wait_for(lambda tty=tty: all(r[0] != tty for r in self.clients()), timeout=3)
            self.assertIn(
                guard, self.tmux("wait-for", "-El", "client-session-changed").splitlines()
            )
        self.assertEqual(set(self.terminals()), {original["@0"]})
        self.assertEqual(self.source_windows(), jobs)

    def test_controller_offline_never_redirects_a_rex_terminal(self):
        links = self.launch(2)
        shells = self.source_windows()
        clients = self.terminals()
        stop(self.daemon)
        tty = next(row[0] for row in self.clients() if row[-1] == links["@1"])
        self.tmux("switch-client", "-c", tty, "-t", "=0")
        wait_for(lambda: not any(row[0] == tty for row in self.clients()), timeout=3)
        self.assertEqual(self.terminals(), {links["@0"]: clients[links["@0"]]})
        self.start_bridge()
        final = self.links(2)
        self.assertEqual(links["@0"], final["@0"])
        self.assertNotEqual(links["@1"], final["@1"])
        self.assertEqual(shells, self.source_windows())

    def test_displacement_during_guard_repair(self):
        links = self.launch(2)
        jobs = self.source_windows()
        for wid, target in (("@1", "@0"), ("@0", "third")):
            rows = {r[-1]: r for r in self.clients() if len(r) == 5}
            tty, _, _, sid, _ = rows[links[wid]]
            if target == "third":
                self.tmux("new-session", "-ds", "third")
                self.tmux(
                    "set-hook",
                    "-t",
                    "third",
                    "client-session-changed",
                    "set-option -t third @test yes",
                )
                dest = "=third"
            else:
                dest = rows[links[target]][3]
            guard = self.tmux("wait-for", "-El", "client-session-changed")
            self.tmux("detach-client", "-t", guard)
            wait_for(lambda: not self.tmux("wait-for", "-El", "client-session-changed"))
            self.tmux("switch-client", "-c", tty, "-t", dest, ";", "kill-session", "-t", sid)
            wait_for(lambda tty=tty: not any(r[0] == tty for r in self.clients()), timeout=2)
            before = links
            wait_for(
                lambda wid=wid, before=before: all(
                    row["block"] != before[wid] for row in self.status()["links"]
                )
            )
            links = self.links(2)
            self.assertNotEqual(links[wid], before[wid])
            self.assertEqual(jobs, self.source_windows())

    def test_guard_repair_preserves_jobs_from_a_user_hook(self):
        self.start_rex()
        self.tmux("new-session", "-ds", "0")
        self.tmux(
            "set-hook",
            "-g",
            "after-new-session",
            "new-window -b -n extra sleep 300 ; run-shell 'sleep 0.1'",
        )
        self.start_bridge()
        original = self.links(1)
        self.tmux("set-hook", "-gu", "after-new-session")
        guard = self.tmux("wait-for", "-El", "client-session-changed")
        before = self.tmux("list-panes", "-a", "-F", "#{window_name} #{pane_pid}")
        extras = {r for r in before.splitlines() if r.startswith("extra ")}
        self.assertGreaterEqual(len(extras), 2)
        self.tmux("detach-client", "-t", guard)
        self.tmux("new-window", "-dt", "0:")
        self.assertEqual(self.links(2)["@0"], original["@0"])
        wait_for(lambda: self.status()["healthy"])
        after = self.tmux("list-panes", "-a", "-F", "#{window_name} #{pane_pid}")
        self.assertLessEqual(extras, set(after.splitlines()))
        self.assertEqual(len(self.controls()), 2)
        extra = wait_for(lambda: self.status()["recoverable"])[0]
        self.run_cmd(BRIDGE, "recover", extra["window"])
        self.links(3)
        self.assertIn("extra " + self.source_windows()[extra["window"]], extras)
        self.assertEqual(len(self.controls()), 2)

    def test_guard_never_swallows_an_ordinary_new_window(self):
        original = self.launch(2)
        command = ("list-sessions", "-F", "#{session_name}")
        guard = next(
            name for name in self.tmux(*command).splitlines() if name.startswith("rx-guard-")
        )
        pid = self.tmux("new-window", "-dP", "-F", "#{pane_pid}", "-t", guard + ":", "sleep", "120")
        wait_for(lambda: pid in self.source_windows().values())
        self.assertLess(original.items(), self.links(3).items())
        self.assertEqual(len(self.controls()), 2)

    def test_displaced_guard_repairs_itself(self):
        before = self.launch(2)
        pid = next(r[1] for r in self.clients() if r[2] == "1" and r[0].startswith("/dev/"))
        guard = self.tmux("wait-for", "-El", "client-session-changed")
        self.tmux("switch-client", "-c", guard, "-t", "=0")
        wait_for(lambda: len(self.controls()) == 2 and all(r[1] != pid for r in self.clients()))
        self.tmux("new-window", "-dt", "0:")
        self.assertLess(before.items(), self.links(3).items())
        self.assertTrue(self.status()["native_guard"])
