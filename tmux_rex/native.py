"""One native client per PTY. tmux owns the lifetime of attached terminals."""

import asyncio
import re
import shutil
import time
from dataclasses import dataclass

from . import helpers
from .backends import (
    PLACEHOLDER,
    Unavailable,
    desktop_redirect,
    finish_placeholder,
    tmux,
    valid_key,
    valid_terminal,
)
from .common import tmux_command, token

SESSION = re.compile(r"\$\d+")
CONTROL = re.compile(r"client-\d+")
EVENTS = ("client-focus-in", "client-focus-out", "client-active")


def client_test(tty, pid):
    return f"#{{&&:#{{==:#{{client_name}},{tty}}},#{{==:#{{client_pid}},{pid}}}}}"


@dataclass(frozen=True)
class View:
    sid: str
    wid: str
    key: str
    block: str
    owner: str
    tty: str
    pid: int

    def __post_init__(self):
        if not (
            SESSION.fullmatch(self.sid)
            and re.fullmatch(r"@\d+", self.wid)
            and valid_key(self.key)
            and valid_key(self.owner)
            and valid_terminal(self.block, self.tty, self.pid)
        ):
            raise Unavailable("Invalid tmux terminal identity")

    def setup(self):
        args = []
        for option, value in (
            ("@trb_owner", self.owner),
            ("@trb_block", self.block),
            ("@trb_tty", self.tty),
            ("@trb_pid", str(self.pid)),
        ):
            args.extend(["set-option", "-t", self.sid, option, value, ";"])
        # Use synchronous hooks for the whole focus transition. Yielding
        # the server hook queue between blur and focus can lose one event.
        watch = "@trb_watch_" + self.owner
        for event in EVENTS:
            # Record only explicit focus. A default tmux client starts
            # "focused" and a background SIGWINCH also emits client-active.
            remember = ""
            if event.startswith("client-focus-"):
                action = event.removeprefix("client-focus-")
                remember = (
                    f"set-option -Ft '{self.sid}' @trb_focus "
                    f"'{action}/#{{@trb_app_{self.owner}}}' ; "
                )
                if action == "in":
                    # A new foreground tab supersedes the old one even
                    # if the app never sent the old tab a blur.
                    remember += f"set-option -g @trb_last_{self.owner} {self.key} ; "
            notify = (
                f"if-shell -F '#{{==:#{{hook_client}},{self.tty}}}' {{ {remember}"
                f"if-shell -F '#{{{watch}}}' {{ set-hook -Rt '{self.sid}' {watch}_{event} }} }}"
            )
            args.extend(["set-hook", "-t", self.sid, event, notify, ";"])
        # Subscription lives in the server, including while the watcher is
        # offline. Also catch changes without a normal tmux notification.
        mismatch = f"#{{||:#{{!=:#{{window_id}},{self.wid}}},#{{!=:#{{@trb_key}},{self.key}}}}}"
        # Avoid iterating over all clients on every monitor tick. The
        # server only looks for a displaced client if its view is empty.
        condition = "#{||:" + mismatch + ",#{==:#{session_attached},0}}"
        args.extend(
            [
                "set-hook",
                "-t",
                self.sid,
                "-T",
                "-B",
                "@trb_check::" + condition,
                self.guarded("detach-client -t " + self.tty, same_session=False),
                ";",
            ]
        )
        return args

    def guarded(self, command, *, same_session=True):
        # Revalidate at execution, including PID. /dev/pts/N can be reused
        # by an unrelated desktop before a queued release or resize runs.
        match = client_test(self.tty, self.pid)
        if same_session:
            match = "#{&&:" + match + ",#{==:#{client_session},#{session_name}}}"
        cond = "#{&&:#{==:#{@trb_view}," + self.key + "},#{L:#{?" + match + ",1,}}}"
        return f"if-shell -Ft '{self.sid}' '{cond}' {{ {command} }}"

    def resize(self, enable):
        flag = "!ignore-size" if enable else "ignore-size"
        command = f"refresh-client -t {self.tty} -f {flag}"
        if enable:
            # Re-selecting also resets a prefix the user just pressed.
            # Capture its key table in the same tmux command queue.
            command += (
                f" ; run-shell -Ct '{self.sid}' 'switch-client -E -c {self.tty} -t #{{q/a:session_id}} ; "
                "#{L:#{?#{&&:#{==:#{client_name}," + self.tty + "},#{client_prefix}},"
                "switch-client -c #{q/a:client_name} -T #{q/a:client_key_table} ; ,}}'"
            )
        else:
            # refresh-client only updates flags. Reapply the local option
            # to trigger tmux sizing without stealing the desktop's focus.
            command += f" ; set-option -t '{self.sid}' status off"
        return self.guarded(command)


async def new_helper(name, internal, redirect, command, options=()):
    """Install the same isolation and desktop routing on all private sessions."""
    args = ["new-session", "-dPE", "-F", "#{session_id}:" + PLACEHOLDER, "-s", name, *command]
    for opt, value in (
        ("destroy-unattached", "off"),
        ("detach-on-destroy", "on"),
        ("@trb_internal", internal),
        *options,
    ):
        args.extend([";", "set-option", "-t", name, opt, value])
    for event in ("client-attached", "client-session-changed"):
        args.extend([";", "set-hook", "-t", name, event, redirect])
    return await tmux(*args)


async def prepare(src, target, owner, block, tty, pid):
    """Construct a single-window session and return its unpredictable name."""
    wid = target["wid"]
    name = "rx-" + token()[:10]
    dst = src.session + ":" + wid
    check = await tmux(
        "display-message", "-p", "-t", dst, "#{@trb_generation}:#{@trb_key}\t#{prefix}\t#{prefix2}"
    )
    identity, *prefixes = check.split("\t")
    if identity != src.generation + ":" + target["key"]:
        raise Unavailable("Window identity changed")
    receipt = await new_helper(
        name,
        "view",
        desktop_redirect(src.session, tty),
        [shutil.which("sleep") or "sleep", "30"],
        [("status", "off")],
    )
    sid, _, placeholder = receipt.partition(":")
    view = View(sid, wid, target["key"], block, owner, tty, pid)
    # Never replace an occupied slot. Verify both ends before releasing the
    # attachment ticket, including when a server was replaced during setup.
    result = await tmux(
        "link-window",
        "-s",
        dst,
        "-t",
        "=" + name + ":",
        ";",
        *finish_placeholder(placeholder),
        ";",
        *helpers.setup(target, sid, None, tty, prefixes, native=view),
        ";",
        "display-message",
        "-pt",
        sid,
        "#{session_name}:#{window_id}:#{@trb_key}",
    )
    if result != f"{name}:{wid}:{view.key}":
        raise Unavailable("The tmux view changed before attach")
    return view, name


def guard_session(owner):
    return "rx-guard-" + owner[:12]


def guard_marker(owner):
    return "guard-" + owner


# This is a tmux command queue, not a shell or a polling loop. It sleeps
# inside tmux until a session switch and runs even if a destination's
# local client-session-changed hook shadows the global one.
DRIFT = (
    "#{L:#{?#{&&:#{m:rx-*,#{I/e:TRB_NATIVE_VIEW}},"
    "#{!=:#{I/e:TRB_NATIVE_VIEW},#{client_session}}},"
    "detach-client -t #{q/a:client_name} ; ,}}"
)


def guard_loop(name):
    # Control clients have no terminal environment for #{I/e:...}. The
    # guard therefore also checks its own target every time it wakes.
    return (
        f"run-shell -C '{DRIFT}' ; wait-for -E client-session-changed ; "
        f"if-shell -F '#{{==:#{{client_session}},{name}}}' "
        "{ run-shell -C '#{@trb_loop}' } { detach-client }"
    )


def is_guard(owner, internal, pid, expected_pid, flags):
    """The sole guard is the control client running as its own pane's job."""
    return internal == guard_marker(owner) and pid == expected_pid and "control-mode" in flags


async def find_guard(owner):
    fmt = "#{@trb_internal}\t#{client_pid}\t#{@trb_guard_pid}\t#{client_flags}"
    for row in (await tmux("list-clients", "-F", fmt)).splitlines():
        internal, pid, expected_pid, flags = row.split("\t")
        if is_guard(owner, internal, pid, expected_pid, flags):
            return int(pid)
    return None


async def ensure_guard(src, owner):
    """Keep ignore-size effective even if the watcher and desktop both exit.

    The guard has its own session so a desktop attaching to the source
    with -d cannot evict it. Its job execs a silent control client on its PTY.
    A deterministic session name prevents duplicate guards after a crash.
    """
    if pid := await find_guard(owner):
        return pid
    binary = shutil.which(tmux_command()[0])
    if not binary or not src.socket or not SESSION.fullmatch(src.session) or not valid_key(owner):
        raise Unavailable("No tmux executable or source socket")
    name = guard_session(owner)
    # The guard may outlive a source session. Follow its replacement.
    redirect = desktop_redirect("#{q/a:@trb_source_" + owner + "}")
    # The child inherits its exact tmux pane ID. Target that pane even if
    # an after-new-session hook inserts other jobs or changes the selection.
    cmd = (
        'pane=$TMUX_PANE; unset TMUX TMUX_PANE TRB_NATIVE_VIEW; exec "$1" -S "$2" -N -C '
        'attach-session -E -f no-output -t "$pane" ";" '
        'select-pane -d -t "$pane" ";" set-option -pt "$pane" remain-on-exit off ";" '
        'set-option -Ft "$pane" @trb_guard_pid "#{client_pid}" ";" '
        'set-option -Ft "$pane" @trb_guard_window "#{window_id}" ";" '
        'set-option -t "$pane" @trb_loop "$3" ";" '
        "run-shell -C '#{@trb_loop}' >/dev/null 2>&1"
    )
    job = [
        "-n",
        name,
        "-c",
        "/",
        shutil.which("sh") or "/bin/sh",
        "-c",
        cmd,
        "tmux-rex-guard",
        binary,
        src.socket,
        guard_loop(name),
    ]
    try:
        await new_helper(
            name, guard_marker(owner), redirect, job, [("@trb_origin", src.generation)]
        )
    except Unavailable:
        # An unrelated job or a user after-new-session hook can keep the
        # session alive. Reuse only our verified session and never replace
        # a pane. An existing guard job may still be between fork and exec.
        fmt = "#{@trb_internal} #{pane_pid} #{@trb_guard_pid}"
        panes = await tmux("list-panes", "-s", "-t", "=" + name + ":", "-F", fmt)
        rows = [row.split(" ", 2) for row in panes.splitlines()]
        if not rows or any(r[0] != guard_marker(owner) for r in rows):
            raise
        if all(len(r) == 3 and r[2] and r[1] != r[2] for r in rows):
            # Exclude the replacement from recovery until it records its
            # own window ID, including the interval between fork and exec.
            dst = "=" + name + ":"
            await tmux(
                "set-option",
                "-t",
                dst,
                "@trb_guard_window",
                "",
                ";",
                "new-window",
                "-dt",
                dst,
                *job,
            )
    # A plain 'tmux new-window' can choose the last active session. Send
    # new jobs to the source. Never turn a foreign linked job into a mirror.
    route = (
        f"if-shell -F '#{{!=:#{{window_name}},{name}}}' {{ "
        "if-shell -F '#{window_linked}' 'unlink-window' "
        "{ run-shell -C 'move-window -d -s #{hook_session}:#{hook_window} "
        "-t #{q/a:@trb_source_" + owner + "}:' } }"
    )
    # A subscription uses the first sample as a baseline. If the watcher
    # already vanished before that tick, keep the sample changing until
    # the cleanup command acknowledges the exit.
    membership = "#{L:#{client_pid}/}#{?" + missing_watch(owner) + ",#{T:#{l:%s}},}"
    await tmux(
        "set-hook",
        "-t",
        "=" + name + ":",
        "window-linked",
        route,
        ";",
        "set-hook",
        "-t",
        "=" + name + ":",
        "-B",
        "@trb_clients::" + membership,
        closed_hook(owner),
    )
    for _ in range(50):
        await asyncio.sleep(0.04)
        if pid := await find_guard(owner):
            return pid
    raise Unavailable("The tmux sizing guard did not attach")


def missing_watch(owner):
    watch = "@trb_watch_" + owner
    return "#{&&:#{" + watch + "},#{==:#{L:#{?#{==:#{client_name},#{" + watch + "}},1,}},}}"


def closed_hook(owner):
    """Handle terminal and watcher exits even when no bridge process is left.

    MSG_EXITING can clear a client's session before client-detached. Use
    the server-wide client-closed hook and explicit identities instead of
    assuming tmux has selected the original session as the hook target.
    """
    watch = "@trb_watch_" + owner
    ours = "#{==:#{@trb_owner}," + owner + "}"
    # Also used by the guard's membership monitor if a user session
    # overrides the global client-closed hook.
    reset = (
        "#{S:#{?" + ours + ","
        "#{L:#{?#{&&:#{==:#{client_pid},#{@trb_pid}},#{==:#{client_name},#{@trb_tty}}},"
        "refresh-client -t #{q/a:client_name} -f ignore-size ; ,}},}}"
        "set-option -gu " + watch
    )
    # A detached view may be the only link to a surviving job. Never
    # force an unlink or dispose of an unexpected window.
    # Protect a ticket in flight from unrelated closes. When the watcher
    # exits first, cancel unattached tickets alongside completed views.
    ended = "#{||:#{@trb_joined},#{==:#{" + watch + "},}}"
    clean = (
        "#{S:#{?#{&&:" + ours + ",#{&&:" + ended + ","
        "#{&&:#{==:#{session_attached},0},#{window_linked}}}},"
        "unlink-window -t #{session_id}:#{window_id} ; ,}}"
    )
    busy = "#{||:#{" + watch + "},#{S:#{?#{&&:" + ours + ",#{session_attached}},1,}}}"
    stop_guard = (
        "#{S:#{?#{==:#{@trb_internal}," + guard_marker(owner) + "},"
        "#{L:#{?#{&&:#{client_control_mode},#{==:#{client_pid},#{@trb_guard_pid}}},"
        "detach-client -t #{q/a:client_name} ; ,}},}}"
    )
    return (
        f"if-shell -F '{missing_watch(owner)}' {{ run-shell -C '{reset}' }} ; "
        f"run-shell -C '{clean}' ; "
        f"if-shell -F '{busy}' {{ }} {{ run-shell -C '{stop_guard}' }}"
    )


class Terminals:
    """Discover native attachments from tmux, without a live socket per view."""

    def __init__(self, owner):
        self.owner = owner
        self.control = self.guard_pid = None
        self.views = {}
        self.pending = {}
        self.sizing = set()
        self.stale = set()
        self.focus = {}
        self.app = None

    def command(self, command):
        if self.control and not self.control.is_closing():
            self.control.write((command + "\n").encode())

    def correct_focus(self, blurred, focused):
        """Recheck both PTYs in tmux. The last key can cycle back in a burst."""
        old, new = self.views.get(blurred), self.views.get(focused)
        if not old or not new or not self.app or self.app == "-":
            return
        last = "@trb_last_" + self.owner
        self.command(
            f"if-shell -Ft '{old.sid}' '#{{==:#{{{last}}}/#{{@trb_focus}},{old.key}/out/{self.app}}}' "
            f"{{ if-shell -Ft '{new.sid}' '#{{==:#{{@trb_focus}},in/{self.app}}}' "
            f"{{ set-option -g {last} {new.key} }} }}"
        )

    def release(self, block):
        view = self.views.pop(block, None)
        self.pending.pop(block, None)
        self.sizing.discard(block)
        self.focus.pop(block, None)
        if view:
            self.command(view.guarded("detach-client -t " + view.tty))

    def apply(self, allowed, app):
        if not self.control:
            return
        if app and app != self.app:
            self.command(f"set-option -g @trb_app_{self.owner} {app}")
            self.app = app
        desired = allowed & self.views.keys()
        for block in (self.sizing ^ desired) | (self.stale & desired):
            if view := self.views.get(block):
                self.command(view.resize(block in desired))
        self.stale.clear()
        self.sizing = desired

    async def connect(self, src, name, control):
        if not CONTROL.fullmatch(name) or not valid_key(self.owner):
            raise Unavailable("Unexpected tmux watcher identity")
        # Every view resolves the current watcher through shared hooks.
        # A reconnect changes the destination once, including for old PTYs.
        watch = "@trb_watch_" + self.owner
        notify = []
        for event in EVENTS:
            notify.extend(
                [
                    "set-hook",
                    "-g",
                    watch + "_" + event,
                    f"display-message -c {name} 'trb-{event}:#{{@trb_view}}'",
                    ";",
                ]
            )
        await tmux(
            *notify,
            "set-option",
            "-g",
            watch,
            name,
            ";",
            "set-option",
            "-g",
            "@trb_source_" + self.owner,
            src.session,
            ";",
            "set-hook",
            "-g",
            "client-session-changed[tmux-rex-bridge]",
            f"run-shell -C '{DRIFT}'",
            ";",
            "set-hook",
            "-g",
            "client-closed[trb-" + self.owner + "]",
            closed_hook(self.owner),
        )
        self.control = control

    def disconnect(self):
        self.control = self.guard_pid = None
        self.app = None
        self.sizing.clear()

    async def provision(self, src, target, request):
        if not self.control:
            raise Unavailable("Waiting for the shared tmux control channel")
        if not self.guard_pid:
            self.guard_pid = await ensure_guard(src, self.owner)
        block = request["block"]
        view, name = await prepare(src, target, self.owner, block, request["tty"], request["pid"])
        self.pending[block] = (view, time.monotonic())
        return {"view": name, "guard": self.guard_pid}

    async def refresh(self, src, links):
        fmt = (
            "#{session_id}\t#{client_name}\t#{client_pid}\t#{client_flags}\t#{@trb_guard_pid}"
            "\t#{@trb_owner}\t#{@trb_block}\t#{@trb_origin}\t#{@trb_view}\t#{@trb_bound}"
            "\t#{window_id}\t#{@trb_key}\t#{@trb_tty}\t#{@trb_pid}\t#{@trb_internal}\t#{@trb_focus}"
            f"\t#{{@trb_last_{self.owner}}}\t#{{@trb_app_{self.owner}}}"
            "\t#{client_width}x#{client_height}\t#{window_width}x#{window_height}"
        )
        before = self.sizing
        # Check existing drift before reading inventory, including events
        # missed while the independent control client was being repaired.
        rows = await tmux("run-shell", "-C", DRIFT, ";", "list-clients", "-F", fmt)
        active = {}
        sizing = set()
        other_viewers = set()
        stale = set()
        focus = {}
        guard_pid = None
        for row in rows.splitlines():
            (
                sid,
                tty,
                pid,
                flags,
                guard,
                owner,
                block,
                origin,
                view_key,
                bound,
                wid,
                key,
                expected_tty,
                expected_pid,
                internal,
                signal,
                last,
                app,
                client_size,
                grid,
            ) = row.split("\t")
            if is_guard(self.owner, internal, pid, guard, flags):
                guard_pid = int(pid)
                continue
            if (
                owner != self.owner
                or internal != "view"
                or (tty, pid) != (expected_tty, expected_pid)
            ):
                if "control-mode" not in flags and "ignore-size" not in flags:
                    other_viewers.add(wid)
                continue
            view = View(sid, bound, view_key, block, owner, tty, int(pid))
            if (
                origin != src.generation
                or (wid, key) != (bound, view_key)
                or links.get(key, {}).get("block") != block
                or block in active
            ):
                self.command(view.guarded("detach-client -t " + tty))
                continue
            active[block] = view
            # During client-closed processing tmux can skip a focus hook.
            # Only an actual blur clears CLIENT_FOCUSED. The positive flag
            # also occurs at attach and on switch-client, so never infer in.
            if "focused" not in flags and not signal:
                signal = "out/" + app
            if signal:
                if signal.startswith("in/") and ("focused" not in flags or (last and last != key)):
                    signal = "out/" + signal.removeprefix("in/")
                focus[block] = signal
            if "ignore-size" not in flags:
                sizing.add(block)
                if client_size != grid:
                    stale.add(block)
        self.views = active
        self.focus = focus
        # Under latest + aggressive-resize, the desktop may have left
        # its grid behind when switching away from a still-visible tile.
        self.stale = {b for b in stale if active[b].wid not in other_viewers}
        # An in-flight focus event may have already queued newer commands.
        changed = before ^ self.sizing
        self.sizing = ((sizing - changed) | (self.sizing & changed)) & active.keys()
        self.pending = {
            b: pending
            for b, pending in self.pending.items()
            if b not in active and time.monotonic() - pending[1] < 10
        }
        self.guard_pid = guard_pid
        if (active or self.pending) and not guard_pid:
            self.guard_pid = await ensure_guard(src, self.owner)
