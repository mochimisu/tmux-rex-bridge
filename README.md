# tmux-rex-bridge

**Open each tmux window as a separate terminal in [Rex](https://www.superlogical.com/rex).** Run tests from your phone while your desktop stays in the editor. Switch to the same window on both devices and you're typing into the same shell.

[Install](#install-with-home-manager) · [Connect your phone](#connect-your-phone) · [Recover a window](docs/guide.md#recover-a-window) · [Architecture](docs/architecture.md)

<picture>
  <source media="(max-width: 660px) and (prefers-reduced-motion: reduce)" srcset="docs/media/shared-shell-mobile.png">
  <source media="(max-width: 660px)" srcset="docs/media/shared-shell-mobile.gif">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/media/shared-shell.png">
  <img alt="Rex runs pytest in the tests window while tmux shows Neovim. Switching tmux to tests reveals the same results. Running echo $$ on the desktop shows the same shell PID in both views." src="docs/media/shared-shell.gif">
</picture>

<sub>Real tmux and Rex terminal output in illustrated device frames. [View the still image](docs/media/shared-shell.png)</sub>

## How windows and splits work

The bridge mirrors **one tmux session per machine** into a Rex session named `tmux`. Each new tmux window opens a background tab in Rex. You can then rearrange the terminals into splits or floating panes.

<picture>
  <source media="(max-width: 660px)" srcset="docs/media/layout-mobile.png">
  <img alt="Three tmux windows arranged in two Rex tabs. The editor and shell share one tmux window and stay together. Tests and logs are separate windows stacked in the second Rex tab." src="docs/media/layout.png">
</picture>

- **Split in tmux** and both panes stay inside one Rex terminal.
- **Split in Rex** with an interactive shell and you get another tmux window. [Watch the layout change](docs/guide.md#windows-and-splits).
- **Close a Rex terminal** and the bridge keeps the job available for recovery. Exiting the shell itself ends the job.

## Install with Home Manager

The Home Manager module installs tmux, the bridge, and the Rex CLI and server on x86-64 Linux, ARM64 Linux and Apple silicon macOS. It requires tmux 3.8 or later.

Add this input to `flake.nix`.

```nix
inputs.tmux-rex-bridge = {
  url = "github:mochimisu/tmux-rex-bridge";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

In your flake's `outputs`, add the bridge to your Home Manager `modules` list. This example uses `inputs` for the flake inputs and Zsh for the account's login shell.

```nix
modules = [
  ./home.nix
  inputs.tmux-rex-bridge.homeModules.default
  {
    programs.zsh.enable = true;
    services.tmux-rex-bridge.enable = true;
  }
];
```

For a Bash login, use `programs.bash.enable = true;` instead. If you have several tmux sessions, set `services.tmux-rex-bridge.session = "work";` to choose one. See the [NixOS example and options](docs/guide.md#configuration) for more setups.

Activate your configuration and run `tmux-rex-bridge status`. Look for `"healthy": true` and the source name under `tmux_session`. [Already running tmux?](docs/guide.md#existing-tmux-servers)

## Connect your phone

For direct access over Tailscale, enable `services.tmux-rex-bridge.tailscale.enable = true;` and activate the change. Run `rex server status` on the host and follow the one-time sign-in link. Rex joins your tailnet as its own device, even if the host already uses Tailscale.

On your phone, connect to Tailscale, add the **full HTTPS address** from `rex server status` in Rex and open the `tmux` session. [Remote access and SSH](docs/guide.md#remote-access)

## Try it

1. Attach to the source session on your desktop. For the default session, run `tmux attach -t =0`.
2. Inside tmux, run `tmux new-window -d -n tests`. Your current window stays selected.
3. Open the new `tests` tab in Rex and run `echo $$`.
4. On the desktop, run `tmux select-window -t :tests`. You'll see the command and its output. Run `echo $$` again to verify the same shell ID.

[Usage and troubleshooting](docs/guide.md) · [Upgrading](docs/guide.md#upgrading) · [How it works](docs/architecture.md) · [Development and tests](docs/architecture.md#development)
