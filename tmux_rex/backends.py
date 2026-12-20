"""Machine-readable tmux and Rex interfaces. User labels never become commands."""

import asyncio
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .common import encode, executable, rex_command, tmux_command, tmux_env, token


class Unavailable(Exception):
    """A backend is transiently unavailable or a snapshot went stale."""


async def command(argv, *, data=None, env=None):
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        raise Unavailable(f"Cannot launch {argv[0]}: {exc.strerror}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), 9)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise Unavailable(f"{argv[0]} timed out") from exc
    if proc.returncode:
        # Do not log command arguments, screen data, shell environment or server URLs.
        reason = err.decode(errors="replace").partition("\n")[0]
        if "no server running" in reason or "error connecting to" in reason:
            raise NoTmuxServer("tmux server unavailable")
        raise Unavailable(f"{Path(argv[0]).name} returned {proc.returncode}")
    return out.decode(errors="replace").removesuffix("\n")


class NoTmuxServer(Unavailable):
    pass


async def tmux(*args):
    return await command(tmux_command(*args), env=tmux_env())


async def api(method, **kwargs):
    try:
        out = await command(rex_command("api", "call", method, "-"), data=encode(kwargs))
        return json.loads(out)
    except (Unavailable, ValueError) as exc:
        raise Unavailable(f"Rex {method} failed ({exc})") from exc


@dataclass(frozen=True)
class Source:
    session: str
    generation: str
    name: str


@dataclass(frozen=True)
class Window:
    wid: str
    key: str
    label: str


def valid_key(value):
    return re.fullmatch("[0-9a-f]{32}", value or "") is not None


def title(value):
    text = "".join(c for c in value if c.isprintable()).strip()
    return text.encode()[:120].decode(errors="ignore") or "shell"


async def sources():
    try:
        lines = await tmux(
            "list-sessions",
            "-F",
            "#{session_id}\t#{@trb_generation}\t#{@trb_internal}\t#{session_name}",
        )
    except NoTmuxServer:
        return []
    result = []
    for row in lines.split("\n"):
        sid, generation, internal, name = row.split("\t", 3)
        if not internal and not re.fullmatch(r"rx-(closed-\d+|[a-f0-9]{10})", name):
            result.append(Source(sid, generation, name))
    return result


async def source(config, previous):
    sessions = await sources()
    if previous and not config.session:
        for candidate in sessions:
            if candidate.generation == previous:
                return candidate
    matched = [s for s in sessions if s.name == config.session]
    if not matched and not config.session:
        if len(sessions) > 1:
            raise Unavailable("Several tmux sessions found. Configure a source session name.")
        matched = sessions
    if not matched:
        if not config.create:
            raise Unavailable("Waiting for a tmux session")
        name = config.session or "0"
        argv = tmux_command("new-session", "-d", "-s", name, "-c", str(Path.home()))
        if config.scope:
            # Keep the tmux server and its shells outside the watcher's cgroup.
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", *argv]
        await command(argv, env=tmux_env())
        matched = [s for s in await sources() if s.name == name]
        if not matched:
            raise Unavailable("Source session did not start")
    target = matched[0]
    if valid_key(target.generation):
        return target
    generation = token()
    await tmux("set-option", "-t", target.session, "@trb_generation", generation)
    return Source(target.session, generation, target.name)


async def windows(src, *, tag=True):
    # A session number alone is reusable across server restarts.
    fmt = "#{session_id}\t#{@trb_generation}\t#{window_id}\t#{@trb_key}\t#{window_index}\t#{window_name}"
    lines = await tmux("list-windows", "-t", src.session, "-F", fmt)
    found = {}
    for row in lines.split("\n"):
        sid, generation, wid, key, index, name = row.split("\t", 5)
        if sid != src.session or generation != src.generation:
            raise Unavailable("The tmux session changed during reconciliation")
        if not valid_key(key):
            if not tag:
                continue
            key = token()
            await tmux("set-window-option", "-t", src.session + ":" + wid, "@trb_key", key)
        if key in found:
            raise Unavailable("Duplicate tmux window identity")
        found[key] = Window(wid, key, title(f"{index} · {name}"))
    return found


async def create_window(src, key, cwd):
    # Use a unique temporary name so a single tmux command queue can stamp
    # the window before we yield. Never target the current/focused window.
    name = "trb-" + key
    target = src.session + ":=" + name
    await tmux(
        "new-window",
        "-d",
        "-t",
        src.session + ":",
        "-n",
        name,
        "-c",
        cwd,
        ";",
        "set-window-option",
        "-t",
        target,
        "@trb_key",
        key,
        ";",
        "set-window-option",
        "-ut",
        target,
        "automatic-rename",
    )
    return (await windows(src))[key]


async def archive(src, window):
    """Remove a closed view's link from the main workspace, preserving the job."""
    archive_name = "rx-closed-" + src.generation[:10]
    target = src.session + ":" + window.wid
    rows = await tmux("list-sessions", "-F", "#{@trb_internal}\t#{session_name}")
    if not any(
        row == "archive-" + src.generation + "\t" + archive_name for row in rows.splitlines()
    ):
        slot = await tmux(
            "new-session",
            "-dP",
            "-F",
            "#{window_index}",
            "-s",
            archive_name,
            shutil.which("sleep") or "sleep",
            "30",
            ";",
            "set-option",
            "-t",
            archive_name,
            "@trb_internal",
            "archive-" + src.generation,
            ";",
            "set-hook",
            "-t",
            archive_name,
            "client-attached",
            f"switch-client -E -t {src.session}",
        )
        dst = archive_name + ":" + slot
        flags = "-dk"
    else:
        dst = archive_name + ":"
        flags = "-d"
    # Revalidate inside the server on the very command that moves the window.
    identity = (
        "#{&&:#{==:#{@trb_key}," + window.key + "},#{==:#{@trb_generation}," + src.generation + "}}"
    )
    # Another desktop can close all the other windows after our snapshot.
    # A check inside this command queue protects the last live source.
    condition = "#{&&:#{>:#{session_windows},1}," + identity + "}"
    await tmux(
        "if-shell", "-Ft", target, condition, f"move-window {flags} -s '{target}' -t '{dst}'"
    )
    if window.key in await windows(src, tag=False):
        raise Unavailable("Window moved or changed during close")


async def restore_window(src, wid):
    if not re.fullmatch(r"@\d+", wid):
        raise ValueError("Use a window ID such as @4")
    archive_name = "rx-closed-" + src.generation[:10]
    marker = await tmux("show-options", "-qv", "-t", archive_name, "@trb_internal")
    if marker != "archive-" + src.generation:
        raise Unavailable("Wrong recovery session")
    archived = await tmux("list-windows", "-t", archive_name, "-F", "#{window_id}")
    if wid not in archived.splitlines():
        raise Unavailable("The requested window is not in the recovery session")
    await tmux("move-window", "-d", "-s", archive_name + ":" + wid, "-t", src.session + ":")


async def rex_window(sid, key, operation):
    # The temporary label doubles as the receipt if we exit after the RPC
    # commits but before persisting the response. It is replaced on adoption.
    label = "trb-" + operation
    layout = {
        "block": {
            "flavor": "com.superlogical.terminal.shell",
            "label": label,
            "options": {
                "shell": "none",
                "command": [executable(), "relay", key],
                "exit": {"on_completion": True, "quick_exit_threshold_ms": 0},
            },
        }
    }
    result = await api(
        "session.new_window",
        session_id=sid,
        window_label=label,
        idempotency_key=operation,
        focus=False,
        layout=layout,
    )
    return result["block_ids"][0]


async def snapshot(sid):
    layout = await api("session.view", session_id=sid)
    blocks = await api("session.list_blocks", session_id=sid)
    return layout, {b["block_id"]: b for b in blocks.get("blocks") or []}


async def block_info(block, method):
    return json.loads(await command(rex_command("block", "call", "-b", block, method)))
