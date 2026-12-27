"""Machine-readable tmux and Rex interfaces. User labels never become commands."""

import asyncio
import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .common import encode, executable, rex_command, tmux_command, tmux_env, token

BLOCK = re.compile(r"block:[a-f0-9-]+")
TTY = re.compile(r"/dev/[a-zA-Z0-9._/-]+")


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
    # Renaming a session leaves the existing control connection valid.
    name: str = field(compare=False)
    socket: str | None = None


@dataclass(frozen=True)
class Window:
    wid: str
    key: str
    label: str


def valid_key(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def valid_terminal(block, tty, pid):
    """The controller and launcher accept the same literal PTY identity."""
    return (
        isinstance(block, str)
        and BLOCK.fullmatch(block) is not None
        and isinstance(tty, str)
        and TTY.fullmatch(tty) is not None
        and type(pid) is int
        and pid > 0
    )


def title(value):
    text = "".join(c for c in value if c.isprintable()).strip()
    return text.encode()[:120].decode(errors="ignore") or "shell"


async def sources():
    try:
        lines = await tmux(
            "list-sessions",
            "-F",
            "#{session_id}\t#{@trb_generation}\t#{@trb_internal}\t#{socket_path}\t#{session_name}",
        )
    except NoTmuxServer:
        return []
    result = []
    for row in lines.split("\n"):
        sid, generation, internal, path, name = row.split("\t", 4)
        if not internal and not re.fullmatch(
            r"rx-(closed-\d+|guard-[a-f0-9]{12}|[a-f0-9]{10})", name
        ):
            result.append(Source(sid, generation, name, path))
    return result


async def source(config, previous, remembered=None):
    sessions = await sources()
    if previous and not config.session:
        for candidate in sessions:
            if candidate.generation == previous:
                return candidate
    # Adopt a sole session only on first use. An unrelated surviving session
    # must never silently become remotely visible if our source disappears.
    preferred = config.session or remembered
    matched = [s for s in sessions if s.name == preferred]
    if not matched and not preferred:
        if previous and sessions:
            raise Unavailable("Original tmux session missing. Configure a source session name.")
        if len(sessions) > 1:
            raise Unavailable("Several tmux sessions found. Configure a source session name.")
        matched = sessions
    if not matched:
        if not config.create:
            raise Unavailable("Waiting for a tmux session")
        name = preferred or "0"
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
    return Source(target.session, generation, target.name, target.socket)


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


async def live_views():
    """Window keys with a real terminal still attached to a view session.

    The controller may have just restarted. A surviving native tmux client
    remains authoritative even while its relay is between connection retries.
    """
    rows = await tmux("list-clients", "-F", "#{@trb_internal} #{@trb_key} #{client_tty}")
    return {
        fields[1]
        for row in rows.splitlines()
        if len(fields := row.split()) == 3 and fields[0] == "view" and valid_key(fields[1])
    }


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


def desktop_redirect(source, tty=None):
    # A desktop can already have switched away by the time a hook runs.
    # Check that the moving client still occupies the internal session and
    # target it by name. Other clients, including the relay, stay put.
    still_here = (
        "#{L:#{?#{&&:#{==:#{client_name},#{hook_client}},"
        "#{&&:#{==:#{client_session},#{hook_session_name}},"
        "#{&&:#{==:#{client_control_mode},0},#{==:#{I/e:TRB_NATIVE_VIEW},}}}},1,}}"
    )
    external = "#{m:/dev/*,#{hook_client}}"
    if tty:
        external = f"#{{&&:{external},#{{!=:#{{hook_client}},{tty}}}}}"
    foreign = f"#{{&&:{external},{still_here}}}"
    return (
        f"if-shell -F '{foreign}' "
        f"{{ run-shell -C 'switch-client -E -c #{{q/a:hook_client}} -t {source}' }}"
    )


PLACEHOLDER = "#{pane_id}:#{pane_pid}"


def finish_placeholder(receipt):
    """End only the original sleep process after adding a window without -k.

    An after-new-session hook can immediately insert, switch, split or
    renumber windows. A pane ID alone can also survive a respawn.
    """
    if not re.fullmatch(r"%\d+:\d+", receipt):
        raise Unavailable("Missing tmux placeholder identity")
    pane, pid = receipt.split(":")
    return ["if-shell", "-Ft", pane, f"#{{==:#{{pane_pid}},{pid}}}", f"kill-pane -t {pane}"]


async def archive(src, window):
    """Remove a closed view's link from the main workspace, preserving the job."""
    archive_name = "rx-closed-" + src.generation[:10]
    target = src.session + ":" + window.wid
    rows = await tmux("list-sessions", "-F", "#{@trb_internal}\t#{session_name}")
    cleanup = []
    if not any(
        row == "archive-" + src.generation + "\t" + archive_name for row in rows.splitlines()
    ):
        receipt = await tmux(
            "new-session",
            "-dP",
            "-F",
            PLACEHOLDER,
            "-s",
            archive_name,
            shutil.which("sleep") or "sleep",
            "30",
            ";",
            "set-option",
            "-t",
            archive_name,
            "destroy-unattached",
            "off",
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
            desktop_redirect(src.session),
            ";",
            "set-hook",
            "-t",
            archive_name,
            "client-session-changed",
            desktop_redirect(src.session),
        )
        cleanup = [";", *finish_placeholder(receipt)]
    # Revalidate inside the server on the very command that moves the window.
    identity = (
        "#{&&:#{==:#{@trb_key}," + window.key + "},#{==:#{@trb_generation}," + src.generation + "}}"
    )
    # Another desktop can close all the other windows after our snapshot.
    # A check inside this command queue protects the last live source.
    condition = "#{&&:#{>:#{session_windows},1}," + identity + "}"
    await tmux(
        "if-shell",
        "-Ft",
        target,
        condition,
        f"move-window -d -s '{target}' -t '{archive_name}:'",
        *cleanup,
    )
    if window.key in await windows(src, tag=False):
        raise Unavailable("Window moved or changed during close")


@dataclass(frozen=True)
class Recovery:
    sid: str
    wid: str
    generation: str
    orphan: bool
    guard_owner: str | None = None

    def guard(self):
        if self.guard_owner:
            # A user hook may have inserted an unrelated job before the
            # guard installed its window-linked rule. Never move the guard.
            return (
                "#{&&:#{==:#{@trb_internal},guard-" + self.guard_owner + "},"
                "#{&&:#{==:#{@trb_origin}," + self.generation + "},"
                "#{&&:#{@trb_guard_window},"
                "#{&&:#{!=:#{window_id},#{@trb_guard_window}},#{==:#{window_linked},0}}}}}"
            )
        if self.orphan:
            return (
                "#{&&:#{==:#{@trb_internal},view},"
                "#{&&:#{==:#{session_attached},0},#{==:#{@trb_origin}," + self.generation + "}}}"
            )
        return "#{==:#{@trb_internal},archive-" + self.generation + "}"


async def recoverable(generations):
    """Only consider recovery sessions created by this registry's generations."""
    fmt = (
        "#{session_id}\t#{window_id}\t#{@trb_internal}\t#{@trb_origin}\t#{@trb_view}"
        "\t#{session_attached}\t#{window_linked}\t#{@trb_key}\t#{@trb_owner}\t#{@trb_joined}"
        "\t#{session_created}\t#{@trb_guard_window}\t#{session_name}"
    )
    rows = await tmux("list-windows", "-a", "-F", fmt)
    result = {}
    for row in rows.splitlines():
        (
            sid,
            wid,
            internal,
            origin,
            bound,
            clients,
            linked,
            key,
            owner,
            joined,
            created,
            guard,
            name,
        ) = row.split("\t", 12)
        if internal.startswith("guard-"):
            guard_owner = internal.removeprefix("guard-")
            if (
                valid_key(guard_owner)
                and origin in generations
                and valid_key(origin)
                and re.fullmatch(r"@\d+", guard)
                and wid != guard
                and linked == "0"
            ):
                result[wid] = Recovery(sid, wid, origin, True, guard_owner)
            continue
        if internal == "view":
            if clients != "0" or not valid_key(bound) or origin not in generations:
                continue
            if linked == "1" and (key == bound or (owner and joined)):
                if owner and not joined and time.time() - int(created) < 15:
                    # The launcher can still be between admission and exec.
                    continue
                # A swap can leave two aliases of the same surviving job.
                # Drop only a redundant link, never the final one.
                guard = Recovery(sid, wid, origin, True).guard()
                await tmux(
                    "if-shell", "-Ft", sid + ":" + wid, guard, f"unlink-window -t '{sid}:{wid}'"
                )
                continue
            if linked != "0":
                continue
            generation = origin
        elif internal.startswith("archive-"):
            generation = internal.removeprefix("archive-")
            if name != "rx-closed-" + generation[:10] or not valid_key(key):
                continue
        else:
            continue
        if valid_key(generation) and generation in generations:
            result[wid] = Recovery(sid, wid, generation, internal == "view")
    return result


async def route_recovery(src, entry):
    """Old redirects must not point at a dead source session."""
    if entry.guard_owner:
        return  # Its redirect already follows the current source.
    redirect = desktop_redirect(src.session)
    await tmux(
        "if-shell",
        "-Ft",
        entry.sid + ":" + entry.wid,
        entry.guard(),
        f"set-option -t '{entry.sid}' destroy-unattached off ; "
        f"set-hook -t '{entry.sid}' client-attached {{ {redirect} }} ; "
        f"set-hook -t '{entry.sid}' client-session-changed {{ {redirect} }}",
    )


async def restore_window(src, wid, generations):
    if not re.fullmatch(r"@\d+", wid):
        raise ValueError("Use a window ID such as @4")
    record = (await recoverable(generations)).get(wid)
    if not record:
        raise Unavailable("The requested window is not in a verified recovery session")
    target = record.sid + ":" + wid
    # Revalidate both sides in the same tmux command queue. Never replace
    # a destination window, even if the snapshot raced another client.
    await tmux(
        "if-shell",
        "-Ft",
        target,
        record.guard(),
        f"if-shell -Ft '{src.session}' '#{{==:#{{@trb_generation}},{src.generation}}}' "
        f"'move-window -d -s {target} -t {src.session}:'",
    )
    if wid not in {window.wid for window in (await windows(src)).values()}:
        raise Unavailable("Recovery window or source changed")


async def rex_window(sid, window, operation):
    # Only the block needs the temporary crash receipt. A user can split or
    # rename the tab before we get a chance to relabel its first block.
    label = "trb-" + operation
    layout = {
        "block": {
            "flavor": "com.superlogical.terminal.shell",
            "label": label,
            "options": {
                "shell": "none",
                "command": [executable(), "relay", window.key],
                "exit": {"on_completion": True, "quick_exit_threshold_ms": 0},
            },
        }
    }
    result = await api(
        "session.new_window",
        session_id=sid,
        window_label=window.label,
        idempotency_key=operation,
        focus=False,
        layout=layout,
    )
    return result["block_ids"][0]


async def block_sessions(blocks):
    """Resolve exact IDs, including transferred blocks, without listing other sessions.

    A missing result may still be undoable. Unknown responses are never
    equivalent to a definite not_found.
    """
    if not blocks:
        return {}
    result = await api("target.resolve", kinds=["session"], queries=sorted(blocks))
    owners = {}
    for item in result.get("results") or []:
        block = item.get("query")
        target = item.get("target") or {}
        if block not in blocks or block in owners:
            raise Unavailable("Unexpected Rex block identity")
        if item.get("status") == "not_found":
            owners[block] = None
        elif (
            item.get("status") == "resolved"
            and target.get("kind") == "session"
            and target.get("session_id")
        ):
            owners[block] = target["session_id"]
        else:
            raise Unavailable("Ambiguous Rex block owner")
    if owners.keys() != set(blocks):
        raise Unavailable("Incomplete Rex ownership lookup")
    return owners


async def snapshot(sid):
    layout = await api("session.view", session_id=sid)
    blocks = await api("session.list_blocks", session_id=sid)
    return layout, {b["block_id"]: b for b in blocks.get("blocks") or []}


async def block_info(block, method):
    return json.loads(await command(rex_command("block", "call", "-b", block, method)))
