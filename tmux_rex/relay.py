"""Short-lived admission for a Rex terminal. The process becomes tmux."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import time

from .backends import BLOCK, Unavailable, block_sessions, valid_key, valid_terminal
from .common import encode, socket_path, state_dir, tmux_command, tmux_env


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


async def register(message):
    reader, writer = await asyncio.open_unix_connection(socket_path())
    try:
        writer.write(encode(message))
        await writer.drain()
        response = await asyncio.wait_for(reader.readline(), 15)
        if not response:
            raise ConnectionError("Bridge disconnected during registration")
        return json.loads(response)
    finally:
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


async def request_view(block, key, tty, pid):
    hello = {
        "action": "join",
        "protocol": 3,
        "block": block,
        "key": key,
        "tty": tty,
        "pid": pid,
        "cwd": os.getcwd(),
    }
    # A restored Rex shell can start before the service. Only known blocks
    # should wait for it. Foreign interactive shells must remain usable.
    started = time.monotonic()
    known = bool(key)
    claimed = False
    while True:
        try:
            target = await register(hello)
        except (TimeoutError, OSError):
            pass
        else:
            action = target.get("action")
            if action == "bind" and "view" not in target and valid_key(target.get("key")):
                # The shell hook can upgrade before the watcher. A v2
                # watcher may have already created the tmux window for this
                # exact split. Wait for its successor to issue the ticket.
                if hello["key"] and hello["key"] != target["key"]:
                    return {"action": "release"}
                hello["key"] = target["key"]
                known = claimed = True
            elif claimed and (
                action == "skip" or (action == "bind" and target.get("key") != hello["key"])
            ):
                return {"action": "release"}
            elif action != "retry":
                return target
        if not known and time.monotonic() - started >= 1:
            known = await managed_startup(block)
            if not known:
                return {"action": "skip"}
        if time.monotonic() - started >= 30:
            return {"action": "release" if claimed else "skip"}
        await asyncio.sleep(0.3)


def attach_argv(target, block, tty, pid, key=None):
    """Check the attachment at the point of use, inside tmux's command queue."""
    name, path = target.get("view", ""), target.get("tmux_socket", "")
    wid, assigned = target.get("wid", ""), target.get("key", "")
    generation = target.get("generation", "")
    guard = target.get("guard")
    if not (
        re.fullmatch(r"rx-[a-f0-9]{10}", name)
        and os.path.isabs(path)
        and re.fullmatch(r"@\d+", wid)
        and valid_key(assigned)
        and (not key or assigned == key)
        and valid_key(generation)
        and valid_terminal(block, tty, pid)
        and type(guard) is int
        and guard > 0
    ):
        raise Unavailable("Unverified native attachment")
    expected = f"{generation}/{assigned}/{wid}/{block}/{tty}/{pid}/1"
    actual = (
        "#{@trb_origin}/#{@trb_key}/#{window_id}/#{@trb_block}/"
        "#{@trb_tty}/#{@trb_pid}/#{window_linked}"
    )
    guarded = "#{L:#{?#{&&:#{client_control_mode},#{==:#{client_pid}," + str(guard) + "}},1,}}"
    return [
        tmux_command()[0],
        "-S",
        path,
        "-N",
        "if-shell",
        "-Ft",
        "=" + name + ":",
        "#{&&:#{==:" + actual + "," + expected + "}," + guarded + "}",
        f"attach-session -E -f ignore-size -t ={name} ; set-option -t {name} @trb_joined 1",
    ]


def relay(key=None, shell_pid=None):
    block = os.environ.get("REX_BLOCK", "")
    if not BLOCK.fullmatch(block) or not os.isatty(0):
        return 75
    tty = os.ttyname(0)
    target = asyncio.run(request_view(block, key, tty, shell_pid or os.getpid()))
    if target.get("action") != "bind":
        return 0 if target.get("action") == "release" else 75

    # Admission commits this PTY to a job. Never return to a shell prompt
    # with queued input intended for a different process.
    try:
        argv = attach_argv(target, block, tty, shell_pid or os.getpid(), key)
        # Request focus reports on this PTY only. tmux leaves the mode set
        # on entry. A Rex shell using --prepare captures stdout for exec.
        with contextlib.suppress(OSError):
            os.write(0, b"\x1b[?1004h")
        if shell_pid is not None:
            argv[0] = shutil.which(argv[0])
            if not argv[0] or any("\n" in arg for arg in argv):
                raise Unavailable("Invalid tmux binary or socket")
            print(target["view"], *argv, sep="\n")
            return 0
        os.execvpe(argv[0], argv, {**tmux_env(), "TRB_NATIVE_VIEW": target["view"]})
    except (OSError, Unavailable) as exc:
        with contextlib.suppress(OSError):
            os.write(2, f"Bridge connection failed: {exc}\r\n".encode())
        return 0
