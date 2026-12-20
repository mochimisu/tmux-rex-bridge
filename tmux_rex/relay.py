"""A native tmux terminal, with a separate control channel for size arbitration.

Nothing in this module reads or replays the user's input. tmux talks to the
actual Rex PTY the whole time, including while another tab controls sizing.
"""

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import time

from .backends import Unavailable, tmux
from .common import encode, socket_path, state_dir, tmux_command, tmux_env, token


async def stop(proc):
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), 2)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


class View:
    def __init__(self, target):
        self.target = target
        self.name = "rx-" + token()[:10]
        self.tty = os.ttyname(0)
        if not re.fullmatch(r"/dev/[a-zA-Z0-9._/-]+", self.tty):
            raise ValueError("Unsupported tty name")
        self.terminal = self.control = None
        self.sizing = False
        self.ready = False
        self.control_name = None

    async def start(self):
        src, wid = self.target["source"], self.target["wid"]
        if not re.fullmatch(r"\$\d+", src) or not re.fullmatch(r"@\d+", wid):
            raise ValueError("Bad tmux target")
        # tmux ignores an ignore-size client only while an unflagged client
        # exists. This control client is unflagged but never supplies a size.
        # It lives with the view so a daemon upgrade cannot drop this guard.
        self.control = await asyncio.create_subprocess_exec(
            *tmux_command(
                "-N",
                "-C",
                "new-session",
                "-E",
                "-f",
                "no-output",
                "-s",
                self.name,
                shutil.which("sleep") or "sleep",
                "30",
                ";",
                "set-option",
                "-t",
                self.name,
                "destroy-unattached",
                "on",
                ";",
                "set-option",
                "-t",
                self.name,
                "@trb_internal",
                "view",
                ";",
                "set-option",
                "-t",
                self.name,
                "status",
                "off",
                ";",
                "display-message",
                "-p",
                "ready:#{client_name}:#{window_index}",
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=tmux_env(),
        )
        async with asyncio.timeout(8):
            while line := await self.control.stdout.readline():
                match = re.fullmatch(rb"ready:(client-\d+):(\d+)", line.strip())
                if match:
                    self.control_name = match[1].decode()
                    slot = match[2].decode()
                    break
            else:
                raise Unavailable("Could not start the tmux control client")
        check = await tmux(
            "display-message", "-p", "-t", src + ":" + wid, "#{@trb_generation}:#{@trb_key}"
        )
        if check != self.target["generation"] + ":" + self.target["key"]:
            raise Unavailable("Window identity changed")
        # An untargeted 'tmux attach' can choose the most recent helper.
        # Redirect other terminals to the real session, preserving its status.
        control = self.control_name
        setup = [
            "set-hook",
            "-t",
            self.name,
            "client-attached",
            (
                f"if-shell -F '#{{!=:#{{client_tty}},{self.tty}}}' "
                f"'switch-client -E -t {src}' 'display-message -c {control} trb-ready'"
            ),
            ";",
            "set-hook",
            "-t",
            self.name,
            "after-new-window",
            f"move-window -d -t '{src}:'",
        ]
        for event in ("client-focus-in", "client-focus-out", "client-active"):
            setup += [
                ";",
                "set-hook",
                "-t",
                self.name,
                event,
                f"display-message -c {control} trb-{event}",
            ]
        await tmux(
            *setup, ";", "link-window", "-k", "-s", src + ":" + wid, "-t", self.name + ":" + slot
        )
        self.terminal = await asyncio.create_subprocess_exec(
            *tmux_command("attach-session", "-E", "-f", "ignore-size", "-t", "=" + self.name),
            env=tmux_env(),
        )

    async def report_focus(self, enabled):
        # tmux makes the shared tty nonblocking. Its initial redraw can
        # temporarily fill the PTY. A focus request must never end a shell.
        data = b"\x1b[?1004h" if enabled else b"\x1b[?1004l"
        for _ in range(20):
            try:
                data = data[os.write(1, data) :]
                if not data:
                    return
            except BlockingIOError:
                pass
            except OSError:
                return
            await asyncio.sleep(0.01)

    def size(self, enabled):
        if not self.ready or self.sizing == enabled or self.control.returncode is not None:
            return
        flag = "!ignore-size" if enabled else "ignore-size"
        # Re-select on the *helper* only. This prompts tmux to recalculate
        # latest sizing immediately, including release back to a desktop.
        client = self.tty if enabled else self.control_name
        msg = (
            f"refresh-client -t {self.tty} -f {flag} ; "
            f"switch-client -E -c {client} -t ={self.name}\n"
        )
        self.control.stdin.write(msg.encode())
        self.sizing = enabled

    async def close(self):
        if self.ready:
            await self.report_focus(False)
        await stop(self.terminal)
        if self.control is not None and self.control.stdin:
            self.control.stdin.close()
        await stop(self.control)


async def register(message):
    reader, writer = await asyncio.open_unix_connection(socket_path())
    try:
        writer.write(encode(message))
        await writer.drain()
        response = await asyncio.wait_for(reader.readline(), 15)
        if not response:
            raise ConnectionError("Bridge disconnected during registration")
        return json.loads(response), reader, writer
    except BaseException:
        writer.close()
        raise


async def serve_view(view, hello, reader, writer):
    """Keep the terminal alive across daemon restarts. Never rebind a live TTY."""
    reader_task = asyncio.create_task(reader.readline())
    control_task = asyncio.create_task(view.control.stdout.readline())
    child = asyncio.create_task(view.terminal.wait())
    desired = False
    reconnect = None
    delay = 0.25
    try:
        while True:
            watched = [task for task in (child, control_task, reader_task, reconnect) if task]
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            if child in done:
                return
            if control_task in done:
                line = control_task.result()
                if not line:
                    return
                control_task = asyncio.create_task(view.control.stdout.readline())
                if line.startswith(b"%message trb-"):
                    event = line.split(b"trb-", 1)[1].strip().decode("ascii")
                    if event == "ready":
                        view.ready = True
                        await view.report_focus(True)
                        view.size(desired)
                        if writer is not None:
                            writer.write(encode({"event": "ready"}))
                    elif writer is not None and event in (
                        "client-focus-in",
                        "client-focus-out",
                        "client-active",
                    ):
                        writer.write(encode({"event": event}))
            if reader_task in done:
                try:
                    line = reader_task.result()
                except OSError:
                    line = b""
                if not line:
                    writer.close()
                    writer = reader_task = None
                    desired = False
                    view.size(False)
                    reconnect = asyncio.create_task(asyncio.sleep(delay))
                else:
                    command = json.loads(line)
                    if command.get("action") == "release":
                        return
                    desired = command.get("sizing", False)
                    view.size(desired)
                    reader_task = asyncio.create_task(reader.readline())
            if reconnect in done:
                try:
                    response, reader, writer = await register(hello)
                except (TimeoutError, OSError):
                    delay = min(5, delay * 2)
                    reconnect = asyncio.create_task(asyncio.sleep(delay))
                    continue
                if response.get("action") == "retry":
                    writer.close()
                    writer = None
                    delay = min(5, delay * 2)
                    reconnect = asyncio.create_task(asyncio.sleep(delay))
                    continue
                if response != view.target:
                    writer.close()
                    return
                if view.ready:
                    writer.write(encode({"event": "ready"}))
                delay = 0.25
                reconnect = None
                reader_task = asyncio.create_task(reader.readline())
    finally:
        for task in (child, control_task, reader_task, reconnect):
            if task:
                task.cancel()
        if writer:
            writer.close()


async def relay(key=None):
    block = os.environ.get("REX_BLOCK", "")
    if not re.fullmatch(r"block:[0-9a-f-]+", block) or not os.isatty(0):
        return 75
    hello = {"action": "join", "block": block, "key": key, "cwd": os.getcwd()}
    # A restored Rex shell can start before the service. Only known blocks
    # should wait for it. Foreign interactive shells must remain usable.
    known = bool(key)
    with contextlib.suppress(OSError, ValueError):
        known |= block.encode() in (state_dir() / "registry.json").read_bytes()
    deadline = time.monotonic() + (30 if known else 1)
    while True:
        try:
            target, reader, writer = await register(hello)
        except (TimeoutError, OSError):
            if time.monotonic() >= deadline:
                return 75
            await asyncio.sleep(0.2)
            continue
        if target.get("action") != "retry":
            break
        writer.close()
        if time.monotonic() >= deadline:
            return 75
        await asyncio.sleep(0.3)
    if target.get("action") != "bind":
        writer.close()
        return 0 if target.get("action") == "release" else 75
    hello["key"] = target["key"]
    view = View(target)
    # Rex can terminate the terminal while a helper is being constructed.
    # Close the control pipe and reap both clients even on a hangup.
    task = asyncio.current_task()
    for sig in (signal.SIGHUP, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, task.cancel)
    try:
        await view.start()
        await serve_view(view, hello, reader, writer)
    except asyncio.CancelledError:
        pass
    except (OSError, Unavailable, TimeoutError) as exc:
        # Already committed to this terminal. A bare shell here might
        # execute queued keystrokes intended for the mirrored process.
        with contextlib.suppress(OSError):
            os.write(2, f"Bridge connection failed: {exc}\r\n".encode())
    finally:
        writer.close()
        await view.close()
    return 0
