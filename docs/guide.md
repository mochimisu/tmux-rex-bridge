# Using tmux with Rex

[Quick start](../README.md#install-with-home-manager) · [Configuration](#configuration) · [Remote access](#remote-access) · [Recovery](#recover-a-window) · [Troubleshooting](#troubleshooting)

## Windows and splits

Each window in the **source** tmux session has a corresponding Rex terminal, also called a block. A Rex tab can hold several of these terminals.

<picture>
  <source media="(max-width: 660px) and (prefers-reduced-motion: reduce)" srcset="media/layout-mobile.png">
  <source media="(max-width: 660px)" srcset="media/layout-mobile.gif">
  <source media="(prefers-reduced-motion: reduce)" srcset="media/layout.png">
  <img alt="Two tmux windows start as two Rex tabs. Splitting code in tmux leaves both panes in one Rex terminal. Splitting tests in Rex adds a third tmux window named logs to the same Rex tab." src="media/layout.gif">
</picture>

[View the final layout](media/layout.png)

| Action | Result |
| --- | --- |
| Create a tmux window | A new tab appears in the background in Rex. |
| Split a tmux pane | Both panes remain in the same Rex terminal. |
| Open an interactive tab or split in the managed Rex session | The login shell hook adds a tmux window. Commands that bypass interactive startup stay independent. |
| Switch, rearrange or zoom Rex terminals | Your desktop keeps its own window selection. |
| Move a tab to another Rex session | Its terminal remains linked. Automatic sizing follows only the managed session. Closing the transferred view reopens its mirror in the managed session. |
| Close a Rex terminal | The bridge preserves the job. See [Recover a window](#recover-a-window). |
| End the tmux window | Its Rex terminal closes too. |

Inside Rex, use its own controls to switch tabs. The bridge recognizes your tmux prefix and provides bindings for copy mode, paste, mouse selection, pane navigation, splits, zoom and resizing. Prefix + `c` creates a background window in the source. Prefix + `!` moves the current pane into a new source window. For the full scrollback, use tmux copy mode.

Custom desktop key bindings do not automatically carry over to Rex. Rex sees the attached tmux client, so its process, working directory and port indicators may describe tmux. Inspect the program inside the window with tmux.

## Configuration

Start with the [flake input](../README.md#install-with-home-manager). The module includes the upstream Rex module, the CLI, the server, the tmux defaults and shell startup hooks. Remove a separate import of the upstream Rex module when migrating. The Rex binaries are proprietary upstream releases.

### NixOS with integrated Home Manager

Inside your flake's `outputs`, an inline NixOS module can use the flake's `inputs` binding directly. Replace `alice` and `work` with your account and session names.

```nix
{
  home-manager.sharedModules = [
    inputs.tmux-rex-bridge.homeModules.default
  ];

  home-manager.users.alice = {
    programs.bash.enable = true;
    services.tmux-rex-bridge = {
      enable = true;
      session = "work";
      tailscale.enable = true;
    };
  };

  # Optional on Linux. Keep the user services available after logout.
  users.users.alice.linger = true;
}
```

Enable Bash or Zsh in Home Manager to match the **account login shell** Rex starts. This can differ from the shell you run inside tmux. Linux uses systemd user services. On Apple silicon macOS the module installs the Rex app and runs the services via launchd.

### Options

All options below live under `services.tmux-rex-bridge`.

| Option | Default | Meaning |
| --- | --- | --- |
| `enable` | `false` | Install and start the bridge. |
| `session` | `null` | Adopt the sole ordinary tmux session on first use. Set a name to choose among several. |
| `createSession` | `true` | Create a detached session if needed. Set `false` to wait for a session you start yourself. |
| `tailscale.enable` | `false` | Run Rex's built-in Tailscale node with owner-only access. |
| `tailscale.hostname` | `rex-%l` on Linux | systemd expands `%l` to the short hostname. On macOS the default uses `rex-` followed by the configured hostname or username. |
| `package` | Packaged bridge | Override the executable and shell integration. |

With no existing sessions and no explicit name, the bridge creates `0`. In automatic mode it follows a renamed source by identity. If that session disappears, the remembered name guides recreation or adoption. An unrelated surviving session stays private. If you reuse session names for different projects, choose the source explicitly.

Keep the bridge registry and Rex server state local to each host, especially when sharing a home directory across machines.

### Existing tmux servers

Home Manager installs the defaults for new servers. To load the switch guards into a running server, reload the generated configuration once. This reapplies all your tmux settings.

```sh
tmux source-file "${XDG_CONFIG_HOME:-$HOME/.config}/tmux/tmux.conf"
```

From a checkout, `tmux source-file ./tmux.conf` loads just the bridge defaults. The module puts them before your own bindings. Redefining prefix + `(`, `)` or `L` replaces the corresponding guard.

On the desktop, target the source explicitly. For a session called `work`, run `tmux attach -t =work`. Use `tmux attach -d -t =work` only when you want to detach another desktop. A bare `tmux attach -d` can pick an internal session and disconnect a Rex terminal.

## Remote access

Rex handles remote connections. The bridge talks to Rex and tmux locally on each host.

- **Built-in Tailscale.** Enable `tailscale.enable`, activate the configuration and run `rex server status` on the host. Complete the one-time sign-in for the Rex node. Your tailnet needs MagicDNS and HTTPS certificates. Connect the phone as the same Tailscale owner and add the exact HTTPS address from the status output. The host's own Tailscale login is separate. A bare machine name with port `7297` targets a different connection mode.
- **SSH.** If you already use SSH to reach the host, add `ssh://alice@workstation` in Rex with your actual username and host. The bridge needs no separate tunnel.

Open the managed session named `tmux`. If the name was taken, the bridge adds a suffix. Check `rex_session` in `tmux-rex-bridge status` for the ID. See [Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access) for connection requirements and other transports.

## Sizing and focus

**Different windows can have different sizes.** Keep an editor wide on the desktop while a separate test window fits your phone. Several visible tiles in Rex can each size their corresponding window.

**One window has one character grid.** When both devices show the same window, the most recently active eligible viewer controls its size. Background views keep rendering without resizing the job. The module sets `window-size latest` and `aggressive-resize on`.

You can focus a tab without typing. The bridge combines focus reports, app connections, resize requests and the Rex layout. Explicit focus takes priority. After a blur, a background resize alone cannot reclaim the grid. Some clients send several initial sizes without a clear focus report. If the wrong tab controls the grid, switch away and back once. Multiple devices viewing the same terminal can also send ambiguous signals.

## Recover a window

Closing a Rex terminal can leave it available for Undo for about a minute. When Rex confirms the close, the bridge moves the corresponding tmux window into a recovery session. Its processes keep running. A disconnect or missed event alone cannot trigger archival.

1. Run `tmux-rex-bridge status` and find the window ID in `recoverable`. The ID starts with `@` and can differ from the tab number.
2. Run `tmux-rex-bridge recover @5`, substituting the ID you found.
3. Check the source session and Rex. The recovered window retains the original job and gets a fresh Rex terminal.

Recovery also covers detached internal windows the registry recognizes from an earlier source. If you close the Rex terminal for the **last source window**, the window stays in place and appears as `parked`. Run `tmux-rex-bridge restore` to show it again. Adding other windows leaves it parked.

To end a job, exit its shell. Recovery requires a running tmux server and cannot bring back processes after a reboot.

## Troubleshooting

Run `tmux-rex-bridge status` first. The command reports the source and Rex session IDs, event streams, window bindings and errors.

| Symptom | What to check |
| --- | --- |
| `ready` is false | Confirm the Rex server is running and the source session exists. If you have several sessions, configure `session`. |
| `ready` is true but `healthy` is false | Check `streams` for both `tmux` and `rex`. Review `waiting_for_undo`, `recovery_error`, `visibility_error`, `independent_shells` and each link's errors. A Rex window limit can block one mirror while others work. |
| A terminal is missing | Check `recoverable` and `parked` first. `tmux-rex-bridge restore` retries reconciliation without typing commands into existing terminals. |
| A restored tab opens a plain shell | Check the login shell hook. After 30 seconds the bridge leaves an unclaimed restored shell alone and opens a fresh mirror. Unknown terminals at the first snapshot after a Rex restart stay independent. Try a new interactive tab once `ready` is true. |
| A background tab affects the desktop size | Check `sizing` on the links, then [switch focus](#sizing-and-focus). |

On Linux, inspect the user service and its logs.

```sh
systemctl --user status tmux-rex-bridge
journalctl --user -u tmux-rex-bridge
```

## Upgrading

Activate the updated login hook and controller together. On Linux, `systemctl --user restart tmux-rex-bridge` restarts just the controller. Existing tmux jobs and attached Rex terminals stay up. Review the [switch guards](#existing-tmux-servers) if the server predates them.

Version 2.2 uses one native tmux client for each new terminal. A 2.0 or 2.1 relay can reconnect to the new controller and keep its current terminal. The bridge updates guards and bindings on verified 2.0 views in place. If a view has moved away from its assigned window, the bridge replaces it for the original job.

Look for `native`, `legacy_relay` and `upgrade_error` on each link. Older relays retain their process count until the terminals exit. Restarting the **Rex server** after updating the hook and controller migrates all tabs at once, but interrupts Rex clients. The backing tmux jobs survive.

To stop mirroring, stop the watcher first and then close the managed Rex session. Disable the module for permanent removal. Keep the registry until you have recovered or migrated any archived jobs.
