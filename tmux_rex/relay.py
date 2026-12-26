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

from . import helpers
from .backends import (
    PLACEHOLDER,
    Unavailable,
    block_sessions,
    desktop_redirect,
    finish_placeholder,
    tmux,
    valid_key,
)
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
        self.sid = None

    async def start(self):
        src, wid = self.target["source"], self.target["wid"]
        if not re.fullmatch(r"\$\d+", src) or not re.fullmatch(r"@\d+", wid):
            raise ValueError("Bad tmux target")
        if not valid_key(self.target["generation"]) or not valid_key(self.target["key"]):
            raise ValueError("Bad tmux identity")
        # tmux ignores an ignore-size client only while an unflagged client
        # exists. This control client is unflagged but never supplies a size.
        # It lives with the view so a daemon upgrade cannot drop this guard.
        redirect = desktop_redirect(src, self.tty)
        self.control = await asyncio.create_subprocess_exec(
            *tmux_command(
                "-N",
                "-C",
                "new-session",
                "-P",
                "-F",
                "placeholder:" + PLACEHOLDER,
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
                "off",
                ";",
                "set-option",
                "-t",
                self.name,
                "detach-on-destroy",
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
                "set-hook",
                "-t",
                self.name,
                "client-attached",
                redirect,
                ";",
                "set-hook",
                "-t",
                self.name,
                "client-session-changed",
                redirect,
                ";",
                "display-message",
                "-p",
                "ready:#{client_name}:#{session_id}",
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=tmux_env(),
        )
        receipt = ""
        async with asyncio.timeout(8):
            while line := await self.control.stdout.readline():
                if line.startswith(b"placeholder:"):
                    receipt = line.strip().split(b":", 1)[1].decode("ascii")
                match = re.fullmatch(rb"ready:(client-\d+):(\$\d+)", line.strip())
                if match:
                    self.control_name = match[1].decode()
                    self.sid = match[2].decode()
                    break
            else:
                raise Unavailable("Could not start the tmux control client")
        check = await tmux(
            "display-message",
            "-p",
            "-t",
            src + ":" + wid,
            "#{@trb_generation}:#{@trb_key}\t#{prefix}\t#{prefix2}",
        )
        identity, *prefixes = check.split("\t")
        if identity != self.target["generation"] + ":" + self.target["key"]:
            raise Unavailable("Window identity changed")
        await tmux(
            "link-window",
            "-s",
            src + ":" + wid,
            "-t",
            self.sid + ":",
            ";",
            *finish_placeholder(receipt),
            ";",
            *helpers.setup(self.target, self.sid, self.control_name, self.tty, prefixes),
        )
        self.control.stdin.write(
            b"refresh-client -B 'trb-bound::#{session_id}/#{window_id}/#{@trb_key}'\n"
        )
        self.terminal = await asyncio.create_subprocess_exec(
            *tmux_command("-N", "attach-session", "-E", "-f", "ignore-size", "-t", "=" + self.name),
            env=tmux_env(),
        )

    async def bound(self):
        # Recheck the actual TTY, not the control client's current target.
        fmt = "#{client_tty} #{session_id} #{window_id} #{@trb_key}"
        expected = f"{self.tty} {self.sid} {self.target['wid']} {self.target['key']}"
        return expected in (await tmux("list-clients", "-F", fmt)).splitlines()

    def changed(self, line):
        parts = line.split()
        if line.startswith(b"%client-session-changed "):
            return (
                len(parts) > 2 and parts[1] == self.tty.encode() and parts[2] != self.sid.encode()
            )
        if line.startswith(b"%session-window-changed "):
            return (
                len(parts) > 2
                and parts[1] == self.sid.encode()
                and parts[2] != self.target["wid"].encode()
            )
        return line.startswith(
            (b"%window-close ", b"%window-add ", b"%subscription-changed trb-bound ")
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
            f"refresh-client -t {self.tty} -f {flag} ; switch-client -E -c {client} -t {self.sid}\n"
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


def same_binding(target, response):
    if (
        target.get("tmux_socket")
        and response.get("tmux_socket")
        and target["tmux_socket"] != response["tmux_socket"]
    ):
        return False
    return response.get("action") == "bind" and all(
        response.get(field) == target[field] for field in ("source", "wid", "generation", "key")
    )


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


async def rejoin(hello):
    """Retry the handshake without pausing terminal identity monitoring."""
    delay = 0.25
    while True:
        await asyncio.sleep(delay)
        try:
            response, reader, writer = await register(hello)
        except (TimeoutError, OSError):
            pass
        else:
            if response.get("action") != "retry":
                return response, reader, writer
            writer.close()
        delay = min(5, delay * 2)


async def serve_view(view, hello, reader, writer):
    """Keep the terminal alive across daemon restarts. Never rebind a live TTY."""
    reader_task = asyncio.create_task(reader.readline())
    control_task = asyncio.create_task(view.control.stdout.readline())
    child = asyncio.create_task(view.terminal.wait())
    desired = False
    reconnect = None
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
                if view.ready and view.changed(line) and not await view.bound():
                    return
                if line.startswith(b"%message trb-"):
                    event = line.split(b"trb-", 1)[1].strip().decode("ascii")
                    if event == "ready":
                        if not await view.bound():
                            return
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
                    reconnect = asyncio.create_task(rejoin(hello))
                else:
                    command = json.loads(line)
                    if command.get("action") == "release":
                        return
                    desired = command.get("sizing", False)
                    view.size(desired)
                    reader_task = asyncio.create_task(reader.readline())
            if reconnect in done:
                response, reader, writer = reconnect.result()
                reconnect = None
                if not same_binding(view.target, response) or not await view.bound():
                    writer.close()
                    return
                if view.ready:
                    writer.write(encode({"event": "ready"}))
                reader_task = asyncio.create_task(reader.readline())
    finally:
        for task in (child, control_task, reader_task):
            if task:
                task.cancel()
        if reconnect:
            reconnect.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError, ValueError):
                _, _, unused = await reconnect
                unused.close()
        if writer:
            writer.close()


async def managed_startup(block):
    """A new interactive tab can race the controller's service restart."""
    try:
        state = json.loads((state_dir() / "registry.json").read_bytes())
        if block in state.get("preserved", []):
            return False
        if any(link.get("block") == block for link in state["links"].values()):
            return True
        if state.get("session"):
            owners = await asyncio.wait_for(block_sessions({block}), 2)
            return owners[block] == state["session"]
    except (OSError, ValueError, KeyError, TypeError, TimeoutError, Unavailable):
        pass
    return False


async def relay(key=None):
    block = os.environ.get("REX_BLOCK", "")
    if not re.fullmatch(r"block:[0-9a-f-]+", block) or not os.isatty(0):
        return 75
    hello = {"action": "join", "block": block, "key": key, "cwd": os.getcwd(), "protocol": 2}
    # A restored Rex shell can start before the service. Only known blocks
    # should wait for it. Foreign interactive shells must remain usable.
    started = time.monotonic()
    known = bool(key)
    while True:
        try:
            target, reader, writer = await register(hello)
        except (TimeoutError, OSError):
            pass
        else:
            if target.get("action") != "retry":
                break
            writer.close()
        if not known and time.monotonic() - started >= 1:
            known = await managed_startup(block)
            if not known:
                return 75
        if time.monotonic() - started >= 30:
            return 75
        await asyncio.sleep(0.3)
    if target.get("action") != "bind":
        writer.close()
        return 0 if target.get("action") == "release" else 75
    hello["key"] = target["key"]
    if target.get("tmux_socket"):
        os.environ["TRB_TMUX_SOCKET"] = target["tmux_socket"]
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
