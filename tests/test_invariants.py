"""Window ownership, controller restart and focus regressions on real PTYs."""

import json
import os
import time

from test_bridge import BRIDGE, ROOT, Sandbox, stop, wait_for


class BridgeInvariants(Sandbox):
    def two_windows(self):
        self.start_rex()
        self.tmux("new-session", "-d", "-s", "0")
        self.tmux("new-window", "-dt", "0:")
        self.start_bridge()
        links = self.links(2)
        time.sleep(0.5)  # Let initial tab labels settle.
        return links

    def blocks(self, session):
        data = json.loads(self.rex("block", "ls", "-s", session, "--json"))
        return {row["block_id"]: row.get("window_id") for row in data["blocks"]}

    def test_rex_keys_stay_in_their_window(self):
        links = self.two_windows()
        self.rex("send", "-b", links["@1"], "\x02)")
        time.sleep(0.35)
        # The literal marker appears only in the output, never in the input.
        self.rex("send", "-b", links["@1"], "printf '%s%s\\n' review_ marker")
        self.rex("send-key", "-b", links["@1"], "enter")

        def destinations():
            return [
                w for w in links if "review_marker" in self.tmux("capture-pane", "-pt", "0:" + w)
            ]

        actual = wait_for(destinations, timeout=4)
        self.assertEqual(actual, ["@1"], "Rex @1 sent input to " + repr(actual))

    def test_desktop_stays_out_of_helpers(self):
        self.two_windows()
        master, desktop = self.desktop("-t", "=0")
        wait_for(lambda: self.client_info(desktop) == "0 on")
        os.write(master, b"\x02)")
        time.sleep(0.45)
        self.assertEqual(self.client_info(desktop), "0 on")

    def test_desktop_pipelined_switch_and_pending_prefix(self):
        self.two_windows()
        self.tmux("source-file", str(ROOT / "tmux.conf"))
        master, desktop = self.desktop("-t", "=0")
        wait_for(lambda: self.client_info(desktop) == "0 on")
        for index, key in enumerate(")(L"):
            # A hook alone fires too late if text is queued in the same read.
            marker = f"piped_{index}"
            os.write(master, f"\x02{key}printf '%s%s\\n' piped_ {index}\r".encode())
            wait_for(lambda marker=marker: marker in self.tmux("capture-pane", "-pt", "0:@0"))
            self.assertNotIn(marker, self.tmux("capture-pane", "-pt", "0:@1"))
            self.assertEqual(self.client_info(desktop), "0 on")

        def prefix():
            rows = self.tmux("list-clients", "-F", "#{client_pid} #{client_key_table}")
            return f"{desktop.pid} prefix" in rows.splitlines()

        os.write(master, b"\x02")
        wait_for(prefix)
        self.tmux("new-window", "-dt", "0:")
        self.links(3)
        self.assertTrue(prefix(), "An incoming view consumed the desktop's prefix")

    def test_foreign_link_cannot_become_a_source_window(self):
        initial = self.two_windows()
        helper = next(
            row.split()[0]
            for row in self.tmux(
                "list-sessions", "-F", "#{session_name} #{@trb_bound}"
            ).splitlines()
            if row.endswith(" @1")
        )
        self.tmux("new-session", "-d", "-s", "other")
        self.tmux("link-window", "-ds", "other:", "-t", helper + ":")
        wait_for(lambda: self.tmux("list-windows", "-t", helper, "-F", "#{window_id}") == "@1")
        self.assertEqual(set(self.source_windows()), set(initial))
        self.assertEqual(self.links(2), initial)

    def test_external_reattach_releases_only_one_relay(self):
        initial = self.two_windows()
        pids = self.source_windows()
        rows = self.tmux("list-clients", "-F", "#{client_tty} #{window_id}")
        tty = next(
            row.split()[0] for row in rows.splitlines() if "/dev/" in row and row.endswith("@1")
        )
        self.tmux("switch-client", "-c", tty, "-t", "=0")
        wait_for(
            lambda: (
                not any(
                    row["connected"] and row["block"] == initial["@1"]
                    for row in self.status()["links"]
                )
            )
        )
        final = self.links(2)
        self.assertNotEqual(final["@1"], initial["@1"])
        self.assertEqual(final["@0"], initial["@0"])
        self.assertEqual(self.source_windows(), pids)

    def test_explicit_socket_reaches_rex_with_other_defaults(self):
        self.env["TRB_TMUX_SOCKET"] = str(self.home / "wrong.sock")
        self.start_rex()
        self.env["TRB_TMUX_SOCKET"] = str(self.sock)
        self.start_bridge()
        self.links(1)
        self.assertFalse((self.home / "wrong.sock").exists())

    def test_source_loss_keeps_archives_and_orphans_recoverable(self):
        links = self.two_windows()
        pids = self.source_windows()
        self.rex("block", "close", links["@0"])
        wait_for(lambda: self.status()["recoverable"])
        self.tmux("new-session", "-ds", "private")
        self.tmux("kill-session", "-t", "=0")
        wait_for(lambda: len(self.status()["recoverable"]) == 2)
        self.assertEqual(self.status()["tmux_session"], "0")
        self.assertEqual({item["window"] for item in self.status()["recoverable"]}, set(links))
        guard = next(
            name
            for name in self.tmux("list-sessions", "-F", "#{session_name}").splitlines()
            if name.startswith("rx-guard-")
        )
        _, client = self.desktop("-t", "=" + guard)
        wait_for(lambda: self.client_info(client) == "0 on")
        stop(client)
        for item in self.status()["recoverable"]:
            _, client = self.desktop("-t", item["session"])
            wait_for(lambda client=client: self.client_info(client) == "0 on")
            stop(client)
        stop(self.daemon)
        self.start_bridge()
        for wid in pids:
            self.run_cmd(BRIDGE, "recover", wid)
        self.links(3)
        self.assertLessEqual(pids.items(), self.source_windows().items())
        self.assertEqual(self.tmux("list-windows", "-t", "private", "-F", "#{@trb_key}"), "")

    def test_late_archive_hook_respects_a_desktops_newer_selection(self):
        links = self.two_windows()
        self.tmux("source-file", str(ROOT / "tmux.conf"))
        self.rex("block", "close", links["@1"])
        archived = wait_for(lambda: self.status()["recoverable"])[0]
        # Sort an ordinary session immediately before the archive.
        self.tmux("new-session", "-d", "-s", "rx-closed")
        master, desktop = self.desktop("-t", "=rx-closed")
        wait_for(lambda: self.client_info(desktop) == "rx-closed on")
        os.write(master, b"\x02)printf 'queued-%s\\n' orig\r")
        time.sleep(0.35)
        os.write(master, b"printf 'followup-%s\\n' orig\r")
        wait_for(lambda: "followup-orig" in self.tmux("capture-pane", "-pt", "=rx-closed:"))
        self.assertEqual(self.client_info(desktop), "rx-closed on")
        self.assertNotIn("followup-orig", self.tmux("capture-pane", "-pt", "=0:"))
        tty = next(
            row.split()[1]
            for row in self.tmux("list-clients", "-F", "#{client_pid} #{client_tty}").splitlines()
            if row.startswith(f"{desktop.pid} ")
        )
        self.tmux("switch-client", "-c", tty, "-t", archived["session"])
        wait_for(lambda: self.client_info(desktop) == "0 on")

    def test_parked_window_remains_parked(self):
        self.start_rex()
        self.start_bridge()
        block = self.links(1)["@0"]
        pid = self.source_windows()["@0"]
        self.rex("block", "close", block)
        wait_for(lambda: self.status()["links"][0]["pending_close"])
        wait_for(lambda: self.status()["links"][0]["parked"])
        self.tmux("new-window", "-dt", "0:")
        wait_for(lambda: any(row["connected"] for row in self.status()["links"]))
        self.assertEqual(self.source_windows()["@0"], pid)
        self.run_cmd(BRIDGE, "restore")
        self.links(2)
        self.assertEqual(self.source_windows()["@0"], pid)

    def test_command_tab_remains_independent_after_rex_restart(self):
        self.verify_command_tab(offline=False)

    def test_unobserved_command_tab_stays_independent_after_both_restart(self):
        self.verify_command_tab(offline=True)

    def verify_command_tab(self, offline):
        self.two_windows()
        sid = self.status()["rex_session"]
        if offline:
            stop(self.daemon)
        tab = self.rex("window", "new", "-s", sid, "--json", "--shell=none", "--", "sleep", "300")
        block = json.loads(tab)["block_ids"][0]
        original = self.source_windows()
        self.stop_rex()
        self.start_rex()
        if offline:
            self.start_bridge()
        self.links(2)
        time.sleep(1.0)
        self.assertEqual(self.source_windows(), original)
        if block in self.blocks(sid):
            self.assertIn(block, self.status()["independent_shells"])

    def test_source_rename_persists_during_rex_outage(self):
        self.two_windows()
        self.stop_rex()
        self.tmux("rename-session", "-t", "=0", "work")
        wait_for(lambda: self.status()["tmux_session"] == "work")
        stop(self.daemon)
        self.tmux("new-session", "-d", "-s", "0")
        self.tmux("kill-session", "-t", "=work")
        self.start_rex()
        self.start_bridge()
        self.links(1)
        self.assertEqual(self.status()["tmux_session"], "work")
        self.assertEqual(self.tmux("display-message", "-pt", "=0:", "#{@trb_key}"), "")

    def test_new_session_hooks_cannot_lose_jobs_to_placeholder_cleanup(self):
        links = self.two_windows()
        pids = self.source_windows()
        self.tmux(
            "set-hook",
            "-g",
            "after-new-session",
            "new-window -b -n extra sleep 300 ; run-shell 'sleep 0.1'",
        )

        def extra_pids():
            rows = self.tmux("list-panes", "-a", "-F", "#{window_name} #{pane_pid}")
            return {row.split()[1] for row in rows.splitlines() if row.startswith("extra ")}

        self.tmux("new-window", "-dt", "0:")
        self.links(3)
        inserted = extra_pids()
        self.assertEqual(len(inserted), 1)
        self.rex("block", "close", links["@0"])
        wait_for(lambda: self.status()["recoverable"])
        self.assertLess(inserted, extra_pids())
        self.assertEqual(len(extra_pids()), 2)
        self.assertIn(pids["@0"], self.tmux("list-panes", "-a", "-F", "#{pane_pid}").splitlines())

    def test_archive_survives_global_destroy_unattached(self):
        original = self.two_windows()
        pids = self.source_windows()
        self.tmux("set-option", "-g", "destroy-unattached", "on")
        self.rex("block", "close", original["@0"])
        wait_for(lambda: self.status()["recoverable"])
        self.tmux("set-option", "-g", "destroy-unattached", "off")
        self.tmux("set-option", "-g", "destroy-unattached", "on")
        self.run_cmd(BRIDGE, "recover", "@0")
        self.links(2)
        self.assertEqual(self.source_windows(), pids)

    def test_swapping_helpers_never_swaps_destinations(self):
        original = self.two_windows()
        pids = self.source_windows()

        def helpers():
            rows = self.tmux("list-sessions", "-F", "#{session_id} #{@trb_bound}")
            return [row.split()[0] for row in rows.splitlines() if "@" in row]

        for _ in range(2):
            left, right = helpers()
            self.tmux("swap-window", "-s", left + ":", "-t", right + ":")
            wait_for(
                lambda original=original: all(
                    not row["connected"] or row["block"] not in original.values()
                    for row in self.status()["links"]
                )
            )
            original = self.links(2)
            self.assertEqual(set(original), set(pids))
            self.assertEqual(self.source_windows(), pids)
            self.assertEqual(len(helpers()), 2)
        self.tmux("kill-session", "-t", "=0")
        wait_for(lambda: {r["window"] for r in self.status()["recoverable"]} == set(pids))
        for wid in pids:
            self.run_cmd(BRIDGE, "recover", wid)
        self.links(3)
        self.assertLessEqual(pids.items(), self.source_windows().items())

    def test_broken_out_job_survives_view_close(self):
        links = self.two_windows()
        pid = self.tmux("split-window", "-P", "-F", "#{pane_pid}", "-t", "0:@1", "sleep", "300")
        self.rex("send", "-b", links["@1"], "\x02!")
        time.sleep(0.75)
        self.rex("block", "close", links["@1"])
        wait_for(lambda: "@1" not in self.source_windows())
        time.sleep(0.5)
        surviving = self.tmux("list-panes", "-a", "-F", "#{pane_pid}").splitlines()
        self.assertIn(pid, surviving, "Broken-out job disappeared from every tmux session")

    def test_transfer_preserves_destination(self):
        links = self.two_windows()
        source = self.status()["rex_session"]
        dest = json.loads(self.rex("new", "other", "--json"))["session_id"]
        payload = {
            "session_id": source,
            "to_session_id": dest,
            "window_id": self.blocks(source)[links["@1"]],
        }
        self.rex("api", "call", "session.transfer_window", json.dumps(payload))
        time.sleep(1.7)
        self.assertTrue(
            links["@1"] in self.blocks(dest) and "@1" in self.source_windows(),
            "A successful transfer removed the block or archived the source",
        )

    def test_valid_bindings_survive_capacity_failure(self):
        self.server = self.spawn(
            "rex",
            "server",
            "run",
            "--listen",
            self.rex_address,
            "--state-dir",
            str(self.home / "rex-state"),
            "--log-level",
            "warn",
            "--max-windows",
            "2",
        )
        wait_for(lambda: self.rex("server", "status", "--json"))
        self.tmux("new-session", "-d", "-s", "0")
        for _ in range(2):
            self.tmux("new-window", "-dt", "0:")
        self.daemon = self.spawn(BRIDGE, "watch")
        sid = wait_for(lambda: self.status().get("rex_session"))
        wait_for(lambda: len(self.blocks(sid)) == 2)

        def degraded():
            status = self.status()
            connected = sum(item["connected"] for item in status["links"])
            errors = [row for row in status["links"] if row["error"]]
            if connected == 2 and len(errors) == 1:
                return status, errors[0]["window"]

        status, waiting = wait_for(degraded)
        self.assertTrue(status["ready"])
        self.assertFalse(status["healthy"])
        first, second = [row for row in status["links"] if row["connected"]]
        self.tmux("kill-window", "-t", "0:" + first["window"])
        final = self.links(2)
        self.assertIn(waiting, final)
        self.assertEqual(final[second["window"]], second["block"])
        wait_for(lambda: self.status()["healthy"])

    def test_ordinary_tab_joins_across_brief_restart(self):
        self.start_rex()
        self.start_bridge()
        self.links(1)
        sid = self.status()["rex_session"]
        stop(self.daemon)
        result = self.rex(
            "window",
            "new",
            "-s",
            sid,
            "--json",
            "--shell=none",
            "--",
            self.env["SHELL"],
            "-il",
        )
        new_block = json.loads(result)["block_ids"][0]
        time.sleep(2.1)
        self.start_bridge()
        self.run_cmd(BRIDGE, "restore")
        time.sleep(2)
        status = self.status()
        joined = [row["block"] for row in status["links"] if row["connected"]]
        self.assertIn(
            new_block,
            joined,
            f"{len(self.blocks(sid))} Rex blocks, {len(self.source_windows())} tmux windows,"
            f" ready={status['ready']}, independent={len(status['independent_shells'])}",
        )
