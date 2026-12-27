# How the bridge works

[Quick start](../README.md) · [Usage guide](guide.md) · [Development](#development)

tmux owns the shells. Rex owns the layout. The bridge keeps a mapping between a tmux window and a Rex terminal, called a **block** in the Rex API.

## Terminal data path

For each window the bridge creates a private tmux session containing a link to that window. A desktop client can select a different window in the source session without changing what a Rex terminal displays.

```mermaid
flowchart LR
  desktop["Desktop tmux client"] <--> source["Source session"]
  source <--> code["Window 0 · editor"]
  source <--> tests["Window 1 · tests"]
  code <--> c0["tmux client in Rex terminal 0"]
  tests <--> c1["tmux client in Rex terminal 1"]
```

When Rex starts a managed terminal, a short-lived [launcher](../tmux_rex/relay.py) requests its assignment, enables terminal focus reports and replaces itself with tmux. Interactive Bash and Zsh tabs use the same process through the [login hook](../rex.zsh). The tmux server verifies the assignment again in its command queue before attaching.

Terminal input and output now flow directly between the native tmux client and the Rex pseudo-terminal. If the controller stops, **existing terminals remain interactive**. Creating or closing windows can take effect on the other side once the controller returns.

## Client count

A fresh deployment with *N* mirrored windows uses **N terminal clients plus two shared control clients**. This count excludes ordinary desktop clients and [older relays](guide.md#upgrading). Both control clients use `no-output`.

| Client | Responsibility |
| --- | --- |
| One native client per terminal | Display its linked window, carry keystrokes and keep the selected window independent of the desktop. |
| One controller client | Follow tmux events and apply foreground size changes. |
| One shared guard client | Keep sizing rules effective and detach clients that stray from their assigned views. |

tmux honors `ignore-size` only while some attached client is unflagged. The guard supplies that client without contributing dimensions. It runs in a private `rx-guard-…` session and survives a controller restart or a targeted desktop detach. Server hooks revoke size control when the watcher disappears. When both the watcher and all native views are gone, the guard detaches.

The per-window `rx-…` sessions are visible in tmux tools. Each stores the client and block identities that a new controller needs to rediscover the live terminal. The [native client code](../tmux_rex/native.py) routes ordinary desktop attachments back to the source session with its usual status bar.

## Keeping the two sides in sync

1. **Observe.** The [controller](../tmux_rex/controller.py) listens for tmux control-mode notifications and `rex events --all --json`. It groups bursts of changes and rechecks state every 45 seconds to repair missed events.
2. **Decide.** For each window, the [binding logic](../tmux_rex/bindings.py) compares a snapshot with live attachments, block ownership and recorded close requests. A missing block may still be undoable. Uncertain ownership defers archival.
3. **Apply.** The [backend](../tmux_rex/backends.py) checks identities before it changes a window. It records creation requests so a retry after a lost reply can locate the existing terminal.
4. **Size.** A separate [visibility monitor](../tmux_rex/visibility.py) combines focus, layout, app connections and requested dimensions. It limits concurrent queries and retries failures independently.

### Identity and restarts

A single controller holds a per-user lock and saves an atomically replaced [registry](../tmux_rex/common.py) under `$XDG_STATE_HOME/tmux-rex-bridge`, normally `~/.local/state/tmux-rex-bridge`. It records Rex host, server instance, session and block identities, outstanding creation requests and confirmed close requests. A private local socket carries control messages.

The tmux session and windows carry random identities that survive renumbering. A matching name or recycled numeric ID alone cannot establish ownership after a server restart. A reboot or tmux server exit ends the shells in that server. A new server starts with fresh identities.

## Development

Use Python 3.11 or later, tmux 3.8 or later, Zsh, Bash and Rex. From the repository root, build the package and run the integration suite with Nix.

```sh
nix build
nix flake check
```

To run the tests directly, install a Python `websockets` release providing `websockets.sync.client.unix_connect`.

```sh
python3 -B -m unittest discover -s tests -v
```

The [integration tests](../tests/test_bridge.py) start real tmux and Rex servers in temporary homes with independent Unix sockets and pseudo-terminals. The [app protocol tests](../tests/test_app.py) exercise focus, resize and undo through a local client. The [native client tests](../tests/test_native.py) check process counts, controller outages and recovery. No phone, Tailscale enrollment or network listener is required.

### Foreground trial

Use a dedicated tmux session and a separate Rex server for experiments. Before starting either server, set `TRB_TMUX_SOCKET`, `REX_SERVER`, `TRB_STATE_DIR` and `TRB_RUNTIME_DIR` in the environments of the controller and Rex server. Keep the directories private with mode `0700`. Point ordinary tmux commands at the same socket with `tmux -S "$TRB_TMUX_SOCKET"`. A second controller cannot take over an active registry or control socket.

Load [tmux.conf](../tmux.conf) into the test server. For interactive terminals, source [rex.zsh](../rex.zsh) from the test user's Bash or Zsh startup file with `tmux-rex-bridge` on `PATH`, or set `TRB_EXECUTABLE` to the absolute path of the checkout's `bridge` script. Start the test session named `work` and run the watcher in the foreground.

```sh
./bridge watch --session work --no-create
```
