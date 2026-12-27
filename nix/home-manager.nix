{
  config,
  lib,
  pkgs,
  osConfig ? {},
  ...
}: let
  cfg = config.services.tmux-rex-bridge;
  host = osConfig.networking.hostName or null;
  secure = isLinux && config.programs.tmux.secureSocket;
  inherit (pkgs.stdenv.hostPlatform) isDarwin isLinux;
  inherit (lib) mkIf mkOption types;
  rex = config.programs.rex.package;
  bin = lib.getExe cfg.package;
  watch =
    [bin "watch"]
    ++ lib.optionals (cfg.session != null) ["--session" cfg.session]
    ++ lib.optionals (!cfg.createSession) ["--no-create"]
    ++ lib.optional isLinux "--scope";
  hook = ''
    if [[ -n ''${REX_BLOCK:-} && -z ''${TMUX:-} ]]; then
      TRB_SECURE_SOCKET=${lib.boolToString secure} TRB_EXECUTABLE=${lib.escapeShellArg bin} source ${cfg.package}/share/tmux-rex-bridge/interactive.sh
    fi
  '';
  launch = args: {
    enable = true;
    config = {
      ProgramArguments = args;
      RunAtLoad = true;
      KeepAlive.SuccessfulExit = false;
      ThrottleInterval = 5;
    };
  };
in {
  options.services.tmux-rex-bridge = {
    enable = lib.mkEnableOption "a persistent mirror of one tmux session in Rex";
    package = mkOption {
      type = types.package;
      default = pkgs.callPackage ./package.nix {
        rexPackage = rex;
        tmux = config.programs.tmux.package;
      };
      defaultText = lib.literalExpression "tmux-rex-bridge";
      description = "Bridge package built with the configured Rex and tmux clients.";
    };
    session = mkOption {
      type = types.nullOr (types.strMatching "[a-zA-Z0-9_][a-zA-Z0-9_-]*");
      default = null;
      description = "Source session name. Null adopts the sole normal session.";
    };
    createSession = mkOption {
      type = types.bool;
      default = true;
      description = "Start a detached session when none exists. Auto-detection creates session 0.";
    };
    tailscale = {
      enable = lib.mkEnableOption "Rex's embedded, owner-only Tailscale service";
      hostname = mkOption {
        type = types.str;
        default =
          if isLinux
          then "rex-%l"
          else "rex-${
            if host == null || host == ""
            then config.home.username
            else host
          }";
        description = "Tailscale device name. systemd expands %l to the short hostname.";
      };
    };
  };

  config = mkIf cfg.enable (lib.mkMerge [
    {
      assertions = [
        {
          assertion = lib.versionAtLeast config.programs.tmux.package.version "3.8";
          message = "tmux-rex-bridge requires tmux 3.8 or newer.";
        }
      ];
      programs.tmux.enable = true;
      programs.tmux.extraConfig = lib.mkBefore (builtins.readFile ../tmux.conf);
      programs.rex.enable = true;
      programs.rex.sshGuard = lib.mkDefault config.programs.ssh.enable;
      home.packages = [cfg.package];
      home.file.".local/bin/rex".source = "${rex}/bin/rex";
      programs.zsh.initContent = mkIf config.programs.zsh.enable (lib.mkOrder 510 hook);
      programs.bash.initExtra = mkIf config.programs.bash.enable (lib.mkBefore hook);
    }
    (mkIf isLinux {
      services.rex = {
        enable = true;
        tailscale = {
          inherit (cfg.tailscale) enable hostname;
          allowTailnetMembers = false;
        };
      };
      systemd.user.services.tmux-rex-bridge = {
        Unit = {
          Description = "Mirror tmux windows into Rex";
          Wants = ["rex.service"];
          After = ["rex.service"];
        };
        Service = {
          ExecStart = lib.escapeShellArgs watch;
          # The controller passes the resolved socket to each launcher. An
          # overridden package must see the same server as login shells.
          Environment = lib.optional secure "TMUX_TMPDIR=%t";
          Restart = "on-failure";
          RestartSec = 3;
          TimeoutStopSec = 10;
        };
        Install.WantedBy = ["default.target"];
      };
    })
    (mkIf isDarwin {
      home.packages = [(pkgs.callPackage ./mac-app.nix {})];
      launchd.agents.rex =
        launch (["${rex}/bin/rex" "server" "run"]
          ++ lib.optionals cfg.tailscale.enable ["--tailscale" "--tailscale-hostname" cfg.tailscale.hostname]);
      launchd.agents.tmux-rex-bridge = launch watch;
    })
  ]);
}
