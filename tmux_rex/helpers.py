"""tmux server-side rules for a native terminal pinned to one linked window."""

import re

from .backends import Unavailable, desktop_redirect, tmux, valid_key


def keys(source, generation, prefixes):
    # Key tables are server-wide. Only our helpers opt in. In particular never
    # change the desktop's root or prefix table, or replay input via Python.
    root = "trb-" + generation
    prefix = root + "-prefix"
    commands = []

    def bind(table, key, *command):
        commands.extend(["bind-key", "-T", table, "--", key, *command, ";"])

    for key in prefixes:
        if key and key != "None":
            key = r"\;" if key == ";" else key
            bind(root, key, "switch-client", "-T", prefix)
            bind(prefix, key, "send-keys", "--", key)

    # Session/window navigation belongs to Rex. Each creation targets the
    # real session without ever switching the client to the newly created job.
    bind(prefix, "c", "new-window", "-d", "-t", source + ":", "-c", "#{pane_current_path}")
    bind(prefix, "!", "if-shell", "-F", "#{>:#{window_panes},1}", f"break-pane -d -t '{source}:'")
    for key, command in {
        "[": ["copy-mode"],
        "PageUp": ["copy-mode", "-u"],
        "]": ["paste-buffer", "-p"],
        "q": ["display-panes"],
        "o": ["select-pane", "-t", ":.+"],
        r"\;": ["last-pane"],
        "z": ["resize-pane", "-Z"],
        "Space": ["next-layout"],
        "{": ["swap-pane", "-U"],
        "}": ["swap-pane", "-D"],
        "x": ["confirm-before", "kill-pane"],
        "&": ["confirm-before", "kill-window"],
        ",": ["command-prompt", "-I", "#W", "rename-window '%%'"],
        "s": ["split-window", "-c", "#{pane_current_path}"],
        "v": ["split-window", "-h", "-c", "#{pane_current_path}"],
        '"': ["split-window"],
        "%": ["split-window", "-h"],
    }.items():
        bind(prefix, key, *command)
    for key, flag in (("Left", "-L"), ("Right", "-R"), ("Up", "-U"), ("Down", "-D")):
        bind(prefix, key, "select-pane", flag)
        bind(prefix, "C-" + key, "resize-pane", flag)
    # Preserve native application mouse handling, copy selection and scrolling.
    bind(root, "MouseDown1Pane", "select-pane", "-t", "=", r"\;", "send-keys", "-M")
    bind(root, "MouseDown1Border", "select-pane", "-t", "=")
    bind(root, "MouseDrag1Border", "resize-pane", "-M")
    for key, fallback in (("MouseDrag1Pane", "-M"), ("WheelUpPane", "-e")):
        bind(
            root,
            key,
            "if-shell",
            "-F",
            "-t",
            "=",
            "#{||:#{pane_in_mode},#{mouse_any_flag}}",
            "send-keys -M",
            "copy-mode " + fallback,
        )
    return root, commands


def setup(target, sid, control, tty, prefixes, native=None):
    source, wid = target["source"], target["wid"]
    root, commands = keys(source, target["generation"], prefixes)
    for option, value in (
        ("prefix", "None"),
        ("prefix2", "None"),
        ("@trb_bound", wid),
        ("@trb_view", target["key"]),
        ("@trb_origin", target["generation"]),
    ):
        commands.extend(["set-option", "-t", sid, option, value, ";"])
    # tmux resets *all* clients' pending prefixes on a key-table change.
    # Capture and restore them in the same server queue. -C runs tmux
    # commands, with client/table names quoted by tmux itself.
    commands.extend(
        [
            "run-shell",
            "-C",
            (
                f"set-option -t {sid} key-table {root} ; "
                "#{L:#{?client_prefix,switch-client -c #{q/a:client_name} -T #{q/a:client_key_table} ; ,}}"
            ),
            ";",
        ]
    )

    def hook(name, cmd):
        commands.extend(["set-hook", "-t", sid, name, cmd, ";"])

    def notify(message):
        return f"display-message -c {control} trb-{message}"

    redirect = desktop_redirect(source, tty)
    if native:
        commands.extend(native.setup())
        hook("client-attached", redirect)
    else:
        hook(
            "client-attached",
            f"if-shell -F '#{{==:#{{hook_client}},{tty}}}' "
            "{ " + notify("ready") + " } { " + redirect + " }",
        )
    hook("client-session-changed", redirect)
    # This also covers commands issued outside the key table. tmux sets the
    # hook target to the exact linked window even for detached new-window.
    hook(
        "window-linked",
        f"if-shell -F '#{{||:#{{!=:#{{hook_window}},{wid}}},#{{>:#{{session_windows}},1}}}}' "
        f"{{ if-shell -F '#{{window_linked}}' 'unlink-window' 'move-window -d -t {source}:' }}",
    )
    # unlink-window (without -k) refuses to remove the last link to a job.
    # Leave unexpected jobs intact even if the relay dies or a move fails.
    if not native:
        hook(
            "client-detached",
            f"if-shell -F '#{{==:#{{session_attached}},0}}' 'unlink-window -t {sid}:'",
        )
        for event in ("client-focus-in", "client-focus-out", "client-active"):
            hook(event, notify(event))
    # swap-window emits no normal tmux event. Guard at the server boundary
    # so a swapped helper cannot keep forwarding input to its new window.
    commands.extend(
        [
            "set-hook",
            "-g",
            "after-swap-window[tmux-rex-bridge]",
            (
                "run-shell -C '#{S:#{?#{&&:#{==:#{@trb_internal},view},"
                "#{&&:#{@trb_bound},#{!=:#{@trb_bound},#{window_id}}}},"
                "detach-client -s #{session_id} ; ,}}'"
            ),
        ]
    )
    return commands


async def preserve_legacy_jobs(generation, links):
    """Protect a last 2.0 link if the source vanished before first upgrade."""
    if not valid_key(generation):
        return
    fmt = (
        "#{@trb_internal} #{@trb_origin} #{window_linked} #{window_id} #{@trb_key} #{session_name}"
    )
    for row in (await tmux("list-windows", "-a", "-F", fmt)).splitlines():
        fields = row.split(" ", 5)
        if fields[:3] != ["view", "", "0"] or len(fields) != 6:
            continue
        wid, key, name = fields[3:]
        if (
            not valid_key(key)
            or not re.fullmatch(r"@\d+", wid)
            or not re.fullmatch(r"rx-[a-f0-9]{10}", name)
            or links.get(key, {}).get("wid") != wid
        ):
            continue
        # The old relay uses destroy-unattached. It will leave as soon
        # as the new watcher tells it that this binding has retired.
        await tmux(
            "if-shell",
            "-Ft",
            "=" + name + ":" + wid,
            "#{==:#{@trb_internal}/#{@trb_origin}/#{@trb_key},view//" + key + "}",
            f"set-option -t {name} destroy-unattached off ; "
            f"set-option -t {name} @trb_origin {generation} ; "
            f"set-option -t {name} @trb_view {key}",
        )


async def upgrade(target):
    """Harden a 2.0 helper in place. Return None for a verified but stale TTY.

    Old relays supply no helper name. Locate their original window even if
    the client has switched away, then verify the hook and its control client
    before changing any options. Never destroy or kill a session to repair it.
    """
    src, wid = target["source"], target["wid"]
    fmt = "#{session_id} #{@trb_internal} #{@trb_key} #{window_id}"
    rows = (await tmux("list-windows", "-a", "-F", fmt)).splitlines()
    matches = {f[0] for row in rows if (f := row.split())[1:] == ["view", target["key"], wid]}
    if len(matches) != 1:
        raise Unavailable("Ambiguous legacy tmux helper")
    sid = matches.pop()
    hook = await tmux("show-hooks", "-t", sid, "client-attached")
    tty_match = re.search(
        r"#\{(?:!=|==):#\{(?:client_tty|hook_client)\},(/dev/[a-zA-Z0-9._/-]+)\}", hook
    )
    control_match = re.search(r"display-message -c (client-\d+) trb-ready", hook)
    if not tty_match or not control_match or not re.fullmatch(r"\$\d+", sid):
        raise Unavailable("Legacy helper has no matching attach hook")
    tty, control = tty_match[1], control_match[1]
    clients = await tmux(
        "list-clients", "-F", "#{session_id} #{client_name} #{client_control_mode}"
    )
    if f"{sid} {control} 1" not in clients.splitlines():
        raise Unavailable("Legacy helper lost its control client")
    current = await tmux(
        "display-message",
        "-pt",
        src + ":" + wid,
        "#{@trb_generation}:#{@trb_key}\t#{prefix}\t#{prefix2}",
    )
    identity, *prefixes = current.split("\t")
    if identity != target["generation"] + ":" + target["key"]:
        raise Unavailable("Legacy source identity changed")
    # Protect unexpected jobs *before* ending a misplaced relay. An extra
    # window may have been created by break-pane under the old bindings.
    await tmux(
        "set-option",
        "-t",
        sid,
        "destroy-unattached",
        "off",
        ";",
        "set-option",
        "-t",
        sid,
        "detach-on-destroy",
        "on",
        ";",
        "set-hook",
        "-ut",
        sid,
        "after-new-window",
        ";",
        *setup(target, sid, control, tty, prefixes),
    )
    check = await tmux("list-clients", "-F", "#{session_id} #{client_tty} #{window_id} #{@trb_key}")
    if f"{sid} {tty} {wid} {target['key']}" not in check.splitlines():
        return None
    return tty, sid
