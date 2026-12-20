# tmux-rex-bridge

Open a normal tmux session on your desktop and see each window as a native terminal in [Rex](https://www.superlogical.com/rex/). Arrange those terminals into tabs, splits or floating panes independently of the desktop. Both clients talk to the same shells.

The bridge uses a local Rex server and tmux 3.8 or newer. The flake packages x86-64 Linux, ARM64 Linux and Apple silicon macOS. Linux uses a systemd user service. macOS uses launchd and includes the Rex app. The packaged Rex binaries are proprietary upstream releases.

## Install with Home Manager

Add the input to your flake and import one module in the user's Home Manager configuration.

```nix
inputs.tmux-rex-bridge = {
  url = "github:mochimisu/tmux-rex-bridge";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

```nix
{ inputs, ... }: {
  imports = [ inputs.tmux-rex-bridge.homeModules.default ];
  services.tmux-rex-bridge.enable = true;
  programs.zsh.enable = true;
}
```

The module includes the upstream Rex Home Manager module, tmux, the CLI, server and bridge. It installs startup hooks in Home Manager–enabled Zsh and Bash. Enable the one your account uses. If you already import the upstream Rex module separately, remove that import when migrating.

For NixOS with integrated Home Manager, you can import the module directly in the enclosing flake. A typical per-user configuration looks like this.

```nix
home-manager.sharedModules = [ inputs.tmux-rex-bridge.homeModules.default ];
home-manager.users.alice = {
  programs.bash.enable = true;
  services.tmux-rex-bridge = {
    enable = true;
    tailscale.enable = true;
  };
};
users.users.alice.linger = true;
```

The hook needs to match the **account login shell** Rex starts, even when tmux launches a different shell. Keep the registry and Rex server state on the individual machine. When sharing a home directory between machines, give each host its own state directory.

You can also set these options under `services.tmux-rex-bridge`.

| Option | Default | Purpose |
| --- | --- | --- |
| `session` | `null` | Adopt the single normal tmux session. Set a name if you have several. |
| `createSession` | `true` | Start a detached session when needed. The default name is `0`. Set false to wait for an existing session. |
| `tailscale.enable` | `false` | Enable Rex's built-in owner-only Tailscale listener. |
| `tailscale.hostname` | `rex-%l` on Linux | systemd expands the short hostname. macOS uses the configured hostname or username. |
| `package` | flake package | Override the bridge executable. |

For remote access, enable Tailscale, activate the configuration and run `rex server status` locally. Complete the one-time Tailscale sign-in for the Rex node and enter the full HTTPS address from that command in the app. The machine's own Tailscale login and the Rex node have separate identities. See [Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access). On Linux, enable lingering for the user if you want the service available after logout.

## Use it

1. Open the session named **tmux** in Rex. If that name was already in use, check `tmux-rex-bridge status` for the managed session ID.
2. On the desktop, use `tmux attach -t 0` or your configured session name.
3. Create a window in tmux. A background Rex tab appears. Create an interactive tab or split in the managed Rex session to add a tmux window. Custom commands that bypass interactive shell startup remain independent.
4. Move or zoom the Rex panes. The desktop retains its own window selection. A split **inside** a tmux window stays inside one Rex terminal.

### Close and recover

Closing a tmux window ends its mirrored terminal. Closing a Rex block moves the corresponding window out of the main tmux session into a recovery session. Its processes keep running. Rex can hold an undoable close for about a minute before reporting the final close. A disconnect or a missing snapshot alone never authorizes removal.

Use `tmux list-windows -a -F '#{session_name} #{window_id} #{window_name}'` to find a window under `rx-closed-…`, then run `tmux-rex-bridge recover @12` with its window ID. If only the last source window remains, it stays in the source session. Use `tmux-rex-bridge restore` to show it again. Close the actual shell when you want its job to end.

### Sizing and terminal behavior

Each window has one character grid. The module defaults to `window-size latest` and `aggressive-resize on`. The most recently active eligible viewer controls a shared grid. Visible Rex tiles for different tmux windows can each use their own dimensions. A background view keeps rendering, with its influence on sizing disabled.

Rex clients can select a tab locally. The bridge uses terminal focus reports, app connection state, size requests and the Rex layout to infer which views to size. A client that omits focus reports or sends background sizes can produce ambiguous hints. Full native history still belongs to tmux. Use tmux copy mode for older output.

Rex sees the terminal running the tmux client. Features that inspect the foreground process, working directory or ports can describe the client or relay. Use normal tmux features to inspect the program inside the window.

## Operations

- `tmux-rex-bridge status` lists live bindings, sizing eligibility and the event streams. On Linux check `systemctl --user status tmux-rex-bridge` and `journalctl --user -u tmux-rex-bridge`.
- `tmux-rex-bridge restore` asks the single writer to reconcile. It does not send commands into existing terminals.
- If a mapped terminal restarts as a plain login shell and fails to rejoin for 30 seconds, the controller leaves the shell alone and opens a fresh mirror. Check `independent_shells` in the status output and fix shell startup before the next Rex restart.
- `systemctl --user restart tmux-rex-bridge` restarts the Linux controller. The native terminal clients reconnect. Restarting Rex interrupts clients and restores its sessions via the login shell. The backing tmux processes survive independently.
- A reboot or tmux server exit ends the shells running under that server. New sessions get a fresh generation. A surviving Rex session label alone is never proof of ownership.
- To stop mirroring, stop the watcher, then close the managed Rex session. The main tmux windows stay alive. Disable the module for permanent removal. Keep the registry until migration is complete.

## Architecture

One controller holds a per-user lock and an atomically replaced registry under `$XDG_STATE_HOME/tmux-rex-bridge` (default `~/.local/state/tmux-rex-bridge`). Random identities on the tmux source and windows survive index changes. The registry records the Rex host, instance, session and block IDs, in-flight creation receipts and confirmed close requests. A private local socket carries control messages only.

The controller consumes tmux control-mode notifications and `rex events --all --json`. It coalesces bursts and performs a slower consistency check to repair missed events. Each Rex block runs a native tmux client linked to one window. A companion no-output control client keeps tmux's `ignore-size` behavior effective even when the last desktop disconnects. Temporary `rx-…` sessions appear in session listings. An ordinary desktop attachment to one is routed back to the source session with its normal status bar.

## Development

Use Python 3.11+, tmux 3.8+, Zsh and Rex. Run `./bridge watch --session work --no-create` for a foreground trial. For standalone shell integration, source `rex.zsh` from interactive Zsh or Bash with `tmux-rex-bridge` on PATH, or set `TRB_EXECUTABLE` to the absolute path to `bridge`. Keep the same socket and state paths in the daemon and the Rex server environment.

For an isolated instance set `TRB_TMUX_SOCKET`, `REX_SERVER`, `TRB_STATE_DIR` and `TRB_RUNTIME_DIR` in both environments. Use private directories (mode 0700). A second controller cannot take over an active registry or control socket.

```sh
nix build
nix flake check
python3 -B -m unittest discover -s tests -v
```

The integration suite uses temporary homes, independent Unix sockets, real Rex and tmux servers, and pseudo-terminals. It does not require a phone, network listener, Tailscale key or access to an existing session.
