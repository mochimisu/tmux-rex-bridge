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
| `session` | `null` | Adopt the sole normal tmux session on first use. Set a name if you have several. |
| `createSession` | `true` | Start a detached session when needed. The default name is `0`. Set false to wait for an existing session. |
| `tailscale.enable` | `false` | Enable Rex's built-in owner-only Tailscale listener. |
| `tailscale.hostname` | `rex-%l` on Linux | systemd expands the short hostname. macOS uses the configured hostname or username. |
| `package` | flake package | Override the bridge executable. |

For remote access, enable Tailscale, activate the configuration and run `rex server status` locally. Complete the one-time Tailscale sign-in for the Rex node and enter the full HTTPS address from that command in the app. The machine's own Tailscale login and the Rex node have separate identities. See [Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access). On Linux, enable lingering for the user if you want the service available after logout.

## Use it

1. Open the session named **tmux** in Rex. If that name was already in use, check `tmux-rex-bridge status` for the managed session ID.
2. On the desktop, use `tmux attach -t =0` or your configured session name. To detach another desktop, use `tmux attach -d -t =0`. Plain `tmux attach -d` lets tmux pick the most recent session, which can disconnect a Rex tab before the bridge can redirect the desktop.
3. Create a window in tmux. A background Rex tab appears. Create an interactive tab or split in the managed Rex session to add a tmux window. Custom commands that bypass interactive shell startup remain independent.
4. Move or zoom the Rex panes. The desktop retains its own window selection. A split **inside** a tmux window stays inside one Rex terminal.

The bridge follows a renamed source by identity and remembers its name across restarts. If the source disappears, the remembered name becomes the target for recreation or adoption. A different surviving session stays private. Set `session` explicitly if you reuse names for different work.

### Upgrading a running server

Home Manager installs the tmux settings for new servers. After activating an upgrade, reload the generated config once in an existing server so the desktop session-switch keys skip internal views. The usual Home Manager path is

```sh
tmux source-file "${XDG_CONFIG_HOME:-$HOME/.config}/tmux/tmux.conf"
```

This applies all your tmux settings. To load only the bridge defaults from a checkout, use `tmux source-file ./tmux.conf`. The module places these defaults before your own bindings. Redefining prefix + `(`, `)` or `L` replaces the corresponding guard.

Version 2.2 starts one native tmux client per new terminal. Activate the updated shell hook and restart the controller together. A running 2.0 or 2.1 relay can rejoin the new controller without replacing its terminal or interrupting the job. A verified 2.0 view receives the newer key bindings and guards in place. A displaced view is retired and replaced for its original job.

Check `native`, `legacy_relay` and `upgrade_error` per window in `tmux-rex-bridge status`. Existing relays retain their old process count until those terminals naturally exit. To migrate every tab at once, restart the **Rex server** after updating both the shell hook and controller. This interrupts Rex clients. The tmux jobs survive. A controller restart alone keeps the existing Rex terminals running.

### Close and recover

Closing a tmux window ends its mirrored terminal. Closing a Rex block moves the corresponding window out of the main tmux session into a recovery session. Its processes keep running. Rex can hold an undoable close for about a minute before reporting the final close. A disconnect or a missing snapshot alone never authorizes removal.

Run `tmux-rex-bridge status` and look under `recoverable`. Use `tmux-rex-bridge recover @12` with the listed window ID. Recovery covers archived windows and jobs left in detached internal sessions, including those from an earlier source recorded in this registry. Close the actual shell to end a job.

The last source window stays in place when you close its Rex tab. It appears as `parked` and remains hidden even when you create other windows. Use `tmux-rex-bridge restore` to show it again.

Moving a tab to another Rex session keeps the original job and block linked. Automatic sizing follows the managed session only. Closing a transferred view outside that session causes the bridge to reopen its mirror in the managed session.

### Sizing and terminal behavior

Each window has one character grid. The module defaults to `window-size latest` and `aggressive-resize on`. The most recently active eligible viewer controls a shared grid. Visible Rex tiles for different tmux windows can each use their own dimensions. A background view keeps rendering, with its influence on sizing disabled.

Typing is never required to connect a tab. Rex clients can select a tab locally. The bridge uses terminal focus reports, app connections, size requests and the Rex layout to infer which views to size. Explicit focus takes priority. Once a tab loses focus, a background resize alone cannot reclaim the grid.

Rex can omit a focus report for the initially active tab. If the app sends sizes for several tabs on connection and the wrong one controls the grid, switch away and back to send an explicit focus change. Multiple devices sharing one terminal can also give ambiguous signals.

Use Rex to switch tabs. Inside a Rex terminal, a separate tmux key table keeps input on its assigned window. It recognizes the source prefix, copy mode, paste, mouse selection, pane navigation, splits, zoom and resizing. Prefix + `c` creates a background window in the source session. Prefix + `!` breaks out a pane there. The view does not inherit arbitrary custom desktop key bindings. Use tmux copy mode for full scrollback.

Rex sees the terminal running the tmux client. Features that inspect the foreground process, working directory or ports can describe tmux. Use normal tmux features to inspect the program inside the window.

## Operations

- `tmux-rex-bridge status` lists bindings, sizing, event streams and recoverable jobs. `ready` means the controller can accept joins. `healthy` also checks both streams, the native guard when needed, unpaired terminals, pending undo, recovery and per-window errors. For example, a Rex window limit can block one mirror while all other terminals continue working. On Linux check `systemctl --user status tmux-rex-bridge` and `journalctl --user -u tmux-rex-bridge`.
- `tmux-rex-bridge restore` asks the single writer to reconcile. It does not send commands into existing terminals.
- If a mapped terminal restarts as a plain login shell and fails to rejoin for 30 seconds, the controller leaves the shell alone and opens a fresh mirror. Check `independent_shells` in the status output and fix shell startup before the next Rex restart.
- Rex may restore a custom command as an ordinary login shell. Unrecognized terminals already present at the first snapshot after a Rex restart remain independent. Open a new interactive tab after `ready` if you want a new tmux window.
- `systemctl --user restart tmux-rex-bridge` restarts the Linux controller. The controller rediscovers the attached terminals in tmux. Restarting Rex interrupts clients and restores its sessions via the login shell. The backing tmux processes survive independently.
- A reboot or tmux server exit ends the shells running under that server. New sessions get a fresh generation. A surviving Rex session label alone is never proof of ownership.
- To stop mirroring, stop the watcher, then close the managed Rex session. The main tmux windows stay alive. Disable the module for permanent removal. Keep the registry until migration is complete.

## Architecture

One controller holds a per-user lock and an atomically replaced registry under `$XDG_STATE_HOME/tmux-rex-bridge` (default `~/.local/state/tmux-rex-bridge`). Random identities on the tmux source and windows survive index changes. The registry records the Rex host, instance, session and block IDs, in-flight creation receipts and confirmed close requests. A private local socket carries control messages only.

The controller consumes tmux control-mode notifications and `rex events --all --json`. It coalesces bursts and performs a slower consistency check to repair missed events. A per-window planner compares a snapshot with confirmed close requests, live clients and block ownership. Uncertain ownership delays a close. Size collection runs separately with bounded concurrency and independent retries.

Each Rex block uses one native tmux client. A short-lived launcher obtains a binding, enables terminal focus reports and replaces itself with tmux. Interactive Bash and Zsh tabs also replace the initial login shell. tmux verifies the assignment again in its own command queue before attaching. Terminal input and output flow directly between tmux and the Rex PTY.

For N mirrored windows, a fresh deployment has N terminal clients plus two shared control clients, independent of window count. Both use `no-output`.

- The controller's client watches tmux events and applies foreground size changes. The per-window `rx-…` sessions contain links to the original windows and store their client and block identities. A replacement controller reads those identities from tmux. Ordinary desktop attachments to internal sessions are routed back to the source with its usual status bar.
- The tmux server runs one silent control client in a private `rx-guard-…` session. tmux honors `ignore-size` only when some attached client is unflagged. This client supplies no dimensions and survives both a controller restart and a desktop `tmux attach -d` targeting the source. It waits for session changes and detaches a terminal that has moved away from its assigned view. Server hooks revoke size control on watcher loss. When the watcher and all native views have gone, the guard detaches.

Creating or closing a window while the controller is offline can delay synchronization. Existing terminals remain interactive. A missing close event never authorizes removing a job. The `rx-…` sessions are visible to tmux tools. Use the source session for normal desktop work.

## Development

Use Python 3.11+, tmux 3.8+, Zsh, Bash and Rex. Run `./bridge watch --session work --no-create` for a foreground trial. For standalone shell integration, source `rex.zsh` from interactive Zsh or Bash with `tmux-rex-bridge` on PATH, or set `TRB_EXECUTABLE` to the absolute path to `bridge`. Load `tmux.conf` in tmux. Keep the same socket and state paths in the daemon and the Rex server environment.

For an isolated instance set `TRB_TMUX_SOCKET`, `REX_SERVER`, `TRB_STATE_DIR` and `TRB_RUNTIME_DIR` in both environments. Use private directories (mode 0700). A second controller cannot take over an active registry or control socket.

```sh
nix build
nix flake check
python3 -B -m unittest discover -s tests -v
```

Direct Python tests require the `websockets` package with `websockets.sync.client.unix_connect`. The flake check supplies this test dependency. The integration suite uses temporary homes, independent Unix sockets, real Rex and tmux servers, pseudo-terminals and an app protocol client. It does not require a phone, network listener, Tailscale key or access to an existing session.
