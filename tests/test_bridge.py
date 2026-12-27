"""Integration tests using real local servers, disposable sockets and PTYs."""

import concurrent.futures
import fcntl
import json
import os
import pty
import pwd
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = os.environ.get("TRB_TEST_BINARY") or str(ROOT / "bridge")


def wait_for(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (FileNotFoundError, ConnectionError, subprocess.CalledProcessError):
            pass
        time.sleep(0.08)
    raise AssertionError(f"Timed out waiting for {predicate!r}")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def controlling_tty():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def resize(fd, width, height):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.sock = self.home / "tmux.sock"
        self.rex_address = "unix://" + str(self.home / "rex.sock")
        self.daemon_socket = self.home / "runtime/daemon.sock"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": tmp.name,
            "TERM": "xterm-256color",
            "TRB_TMUX": shutil.which("tmux"),
            "TRB_REX": shutil.which("rex"),
            "LANG": "C.UTF-8",
            "SHELL": shutil.which("zsh"),
            "TRB_EXECUTABLE": BRIDGE,
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_RUNTIME_DIR": tmp.name,
            "TMPDIR": tmp.name,
            "TMUX_TMPDIR": tmp.name,
            "REX_SERVER": self.rex_address,
            "TRB_TMUX_SOCKET": str(self.sock),
            "TRB_RUNTIME_DIR": str(self.daemon_socket.parent),
        }
        self.home.joinpath(".tmux.conf").write_text(
            "set -g window-size latest\nset -g aggressive-resize on\nset -g status on\n"
        )
        self.home.joinpath(".zshrc").write_text("unset HISTFILE\n" + (ROOT / "rex.zsh").read_text())
        self.log = (self.home / "log").open("w+")
        self.addCleanup(self.log.close)
        self.addCleanup(self.cleanup_servers)

    def run_cmd(self, *args, check=True):
        result = subprocess.run(
            args,
            env=self.env,
            cwd=self.home,
            text=True,
            capture_output=True,
            timeout=12,
            check=False,
        )
        if check and result.returncode:
            raise subprocess.CalledProcessError(
                result.returncode, args, result.stdout, result.stderr
            )
        return result.stdout.strip()

    def tmux(self, *args, **kwargs):
        return self.run_cmd("tmux", "-S", self.sock, *args, **kwargs)

    def rex(self, *args, **kwargs):
        # Sandbox accounts can have /noshell in passwd.
        if args[0] in ("new", "split"):
            args = (*args, "--shell=none", "--", self.env["SHELL"], "-il")
        return self.run_cmd("rex", "--autostart=false", "-S", self.rex_address, *args, **kwargs)

    def spawn(self, *args, **kwargs):
        return subprocess.Popen(
            args,
            cwd=self.home,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=self.log,
            **kwargs,
        )

    def start_rex(self):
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
        )
        wait_for(lambda: self.rex("server", "status", "--json"))

    def start_bridge(self, *args):
        self.daemon = self.spawn(BRIDGE, "watch", *args)
        wait_for(lambda: self.status().get("ready"))

    def status(self):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(str(self.daemon_socket))
            sock.sendall(b'{"action":"status"}\n')
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline())

    def links(self, count):
        def ready():
            status = self.status()
            links = status["links"]
            if (
                status["ready"]
                and status["streams"] == ["rex", "tmux"]
                and len(links) == count
                and all(x["connected"] for x in links)
            ):
                return {entry["window"]: entry["block"] for entry in links}

        try:
            # Each real Rex block starts a PTY and a tmux client. Allow
            # slower runners (including ARM emulation) a per-window budget.
            return wait_for(ready, 15 + 3 * count)
        except AssertionError:
            print(self.status(), self.tmux("list-sessions"), self.rex("ls"))
            print((self.home / "log").read_text()[-900:])
            for link in self.status()["links"]:
                if not link["connected"] and link["block"]:
                    print(self.rex("capture", "-b", link["block"], "--trim", check=False)[-450:])
            raise

    def cleanup_servers(self):
        if hasattr(self, "daemon"):
            stop(self.daemon)
        if hasattr(self, "server"):
            stop(self.server)
        self.tmux("kill-server", check=False)

    def stop_rex(self):
        self.rex("server", "stop")
        self.server.wait(timeout=8)

    def source_windows(self):
        rows = self.tmux("list-windows", "-t", "0", "-F", "#{window_id} #{pane_pid}")
        return dict(line.split() for line in rows.splitlines())

    def desktop(self, *args):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        resize(master, 145, 53)
        self.consume_display(master)
        return master, self.terminal(slave, ["tmux", "-S", self.sock, "attach-session", *args])

    def consume_display(self, master):
        # Act like a real terminal. Without a reader, redraws fill the
        # PTY, and tmux can stall on flush or stop processing test input.
        def read_display():
            try:
                while os.read(master, 65536):
                    pass
            except OSError:
                pass  # Linux reports EIO on the last slave close.

        thread = threading.Thread(target=read_display, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)

    def terminal(self, slave, args, **env):
        # Establish a controlling terminal in a fresh interpreter. A Python
        # preexec callback is unsafe if another test still has a reader thread.
        program = (
            "import fcntl, os, sys, termios\n"
            "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            "os.execvp(sys.argv[1], sys.argv[1:])"
        )
        process = subprocess.Popen(
            [sys.executable, "-EsB", "-c", program, *args],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**self.env, **env},
            start_new_session=True,
            cwd=self.home,
        )
        os.close(slave)
        self.addCleanup(stop, process)
        return process

    def client_info(self, process):
        raw = self.tmux("list-clients", "-F", "#{client_pid} #{session_name} #{status}")
        for line in raw.splitlines():
            if line.startswith(f"{process.pid} "):
                return line.partition(" ")[2]
        return None


class LiveBridge(Sandbox):
    def test_last_window_is_recoverable_after_restart(self):
        self.start_rex()
        self.start_bridge()
        original = self.links(1)
        pids = self.source_windows()
        sid = self.status()["rex_session"]
        self.rex("block", "close", original["@0"])
        wait_for(lambda: self.status()["links"][0]["pending_close"])
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.source_windows(), pids)
        self.assertTrue(self.status()["links"][0]["pending_close"])
        self.run_cmd(BRIDGE, "restore")
        self.assertNotEqual(self.links(1), original)
        self.assertEqual(self.status()["rex_session"], sid)
        self.assertEqual(self.source_windows(), pids)

    def test_session_selection_is_conservative_and_survives_renames(self):
        self.start_rex()
        self.tmux("new-session", "-d", "-s", "first")
        self.tmux("new-session", "-d", "-s", "second")
        self.daemon = self.spawn(BRIDGE, "watch")
        wait_for(lambda: self.status().get("error"))
        self.assertIn("Several tmux sessions", self.status()["error"])
        self.assertIsNone(self.status()["rex_session"])
        self.tmux("rename-session", "-t", "first", "work")
        self.tmux("kill-session", "-t", "second")
        links = self.links(1)
        self.assertEqual(self.status()["tmux_session"], "work")
        self.tmux("rename-session", "-t", "work", "renamed")
        self.tmux("new-session", "-d", "-s", "second")
        wait_for(lambda: self.status()["tmux_session"] == "renamed")
        self.assertEqual(self.links(1), links)
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.status()["tmux_session"], "renamed")
        self.assertEqual(self.links(1), links)

    def test_login_hooks_and_tmux_prefix_use_the_same_source(self):
        # Match the module's assignment + source, including when no
        # bridge executable is exported in the server's environment.
        self.env.pop("TRB_EXECUTABLE")
        hook = f"TRB_EXECUTABLE={shlex.quote(BRIDGE)} source {shlex.quote(str(ROOT / 'rex.zsh'))}\n"
        for filename in (".bashrc", ".zshrc"):
            (self.home / filename).write_text("unset HISTFILE\n" + hook)
        self.start_rex()
        self.start_bridge()
        first = self.links(1)["@0"]
        sid = self.status()["rex_session"]
        blocks = {first}
        for shell in ("bash", "zsh"):
            tab = self.rex(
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
            blocks.add(json.loads(tab)["block_ids"][0])
        self.assertEqual(set(self.links(3).values()), blocks)
        self.rex("send", "-b", first, "\x02c")
        current = self.links(4)
        self.assertTrue(blocks < set(current.values()))
        self.assertEqual(current.keys(), self.source_windows().keys())
        self.assertEqual(self.tmux("display-message", "-pt", "0:", "#{window_id}"), "@0")
        sessions = self.tmux("list-sessions", "-F", "#{session_name} #{session_windows}")
        self.assertTrue(
            all(row.endswith(" 1") for row in sessions.splitlines() if row.startswith("rx-"))
        )

    def test_two_way_restart_and_recovery(self):
        self.start_rex()
        self.tmux("new-session", "-d", "-s", "0", "-x", "155", "-y", "51")
        self.start_bridge()
        first = self.links(1)["@0"]
        sid = self.status()["rex_session"]
        self.assertEqual(self.status()["streams"], ["rex", "tmux"])
        self.assertEqual(self.tmux("display-message", "-pt", "0:", "#{window_width}"), "155")

        def tab():
            return json.loads(self.rex("window", "ls", "-s", sid, "--json"))["active_window_id"]

        initial = tab()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            desktop_create = pool.submit(
                self.tmux, "new-window", "-dt", "0:", "-P", "-F", "#{window_id}", "-n", "from cli"
            )
            phone_create = pool.submit(
                self.rex, "split", "-s", sid, "-b", first, "--json", "--focus=false"
            )
            other = desktop_create.result()
            split = json.loads(phone_create.result())["block_ids"][0]
        links = self.links(3)
        self.assertEqual(len(set(links.values())), 3)
        self.assertEqual(tab(), initial)
        self.assertEqual(links["@0"], first)
        split_wid = next(w for w, b in links.items() if b == split)
        self.assertNotEqual(split_wid, other)

        # Exercise the real PTY. A single string must arrive in exactly the intended window.
        self.rex("send", "-b", split, "printf 'relay-%s\\n' works")
        self.rex("send-key", "-b", split, "enter")
        wait_for(lambda: "relay-works" in self.tmux("capture-pane", "-pt", "0:" + split_wid))
        self.assertNotIn("relay-works", self.tmux("capture-pane", "-pt", "0:@0"))
        self.tmux("send-keys", "-t", "0:" + other, "echo desktop-message", "Enter")
        wait_for(lambda: "desktop-message" in self.rex("capture", "-b", links[other], "--trim"))

        _, desktop = self.desktop()
        wait_for(lambda: self.client_info(desktop) == "0 on")
        original = self.source_windows()
        stop(self.daemon)
        self.start_bridge()
        self.assertEqual(self.links(3), links)
        self.assertEqual(self.source_windows(), original)
        self.stop_rex()
        self.assertEqual(self.source_windows(), original)
        self.start_rex()
        resumed = self.links(3)
        self.assertEqual(resumed.keys(), links.keys())
        self.assertEqual(len(set(resumed.values())), 3)
        self.assertEqual(self.source_windows(), original)
        # Rex restores each block through the account's login shell. Nix build
        # accounts use /noshell, exercising fresh blocks on the same processes.
        if Path(pwd.getpwuid(os.getuid()).pw_shell).name == "zsh":
            self.assertEqual(resumed, links)
            self.assertEqual(self.status()["rex_session"], sid)
        sid = self.status()["rex_session"]
        links = resumed
        split = links[split_wid]
        self.assertEqual(len(json.loads(self.rex("block", "ls", "-s", sid, "--json"))["blocks"]), 3)
        self.rex("block", "close", split)
        self.assertNotIn(split_wid, self.links(2))
        self.assertNotIn(split_wid, self.source_windows())
        self.run_cmd(BRIDGE, "recover", split_wid)
        recovered = self.links(3)
        self.assertEqual(self.source_windows(), original)
        self.assertNotEqual(recovered[split_wid], split)
        self.tmux("kill-window", "-t", "0:" + other)
        self.assertNotIn(other, self.links(2))
        wait_for(lambda: links[other] not in self.rex("block", "ls", "-s", sid, "--json"))

        # Even if the new server recycles @0, it must receive a fresh identity.
        self.tmux("kill-server")
        after = self.links(1)
        self.assertNotIn(first, after.values())
        self.assertEqual(self.status()["rex_session"], sid)

    def test_foreign_session_and_burst(self):
        self.start_rex()
        foreign = json.loads(self.rex("new", "tmux", "--json"))["session_id"]
        self.start_bridge()
        first = self.links(1)
        self.assertNotEqual(self.status()["rex_session"], foreign)
        self.rex("split", "-s", foreign, "--json")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            windows = list(
                pool.map(
                    lambda _: self.tmux("new-window", "-dt", "0:", "-P", "-F", "#{window_id}"),
                    range(9),
                )
            )
        links = self.links(10)
        self.assertEqual(set(links), set(first) | set(windows))
        self.assertEqual(len(set(links.values())), 10)
        self.assertEqual(self.source_windows().keys(), links.keys())
        for _ in range(3):
            self.run_cmd(BRIDGE, "restore")
        time.sleep(0.8)
        self.assertEqual(links, self.links(10))
        self.assertEqual(
            len(json.loads(self.rex("block", "ls", "-s", foreign, "--json"))["blocks"]), 2
        )

    def test_wait_for_source(self):
        self.start_rex()
        self.daemon = self.spawn(BRIDGE, "watch", "--session", "work", "--no-create")
        wait_for(lambda: self.status().get("error"))
        self.assertFalse(self.sock.exists())
        self.tmux("new-session", "-d", "-s", "work")
        self.links(1)
        self.assertEqual(self.status()["tmux_session"], "work")

    def test_second_controller_cannot_steal_the_runtime_socket(self):
        self.start_rex()
        self.start_bridge()
        original = self.links(1)
        duplicate = subprocess.run(
            [BRIDGE, "watch"],
            cwd=self.home,
            env={**self.env, "TRB_STATE_DIR": str(self.home / "alternate-state")},
            capture_output=True,
            text=True,
            check=False,
            timeout=8,
        )
        self.assertEqual(duplicate.returncode, 1)
        self.assertIn("Another bridge is running", duplicate.stderr)
        self.assertEqual(original, self.links(1))
