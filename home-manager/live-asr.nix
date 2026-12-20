{ mkLiveAsrPackage }:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.live-asr;
  serveArguments =
    [ "serve" ]
    ++ lib.optionals (cfg.socketPath != null) [
      "--socket-path"
      cfg.socketPath
    ]
    ++ lib.optionals (cfg.pwCatTarget != null) [
      "--pw-cat-target"
      cfg.pwCatTarget
    ]
    ++ cfg.extraArgs;
  escapeServeArgument = argument: lib.escapeShellArg (lib.replaceStrings [ "%" ] [ "%%" ] argument);
in
{
  options.services.live-asr = {
    enable = lib.mkEnableOption "the live ASR transcription daemon";

    package = lib.mkOption {
      type = lib.types.package;
      default = mkLiveAsrPackage pkgs;
      defaultText = lib.literalExpression "mkLiveAsrPackage pkgs";
      description = "The live_asr package to run. It must provide bin/live_asr.";
    };

    socketPath = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Unix socket path passed to serve as --socket-path.";
    };

    pwCatTarget = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "PipeWire target name or serial passed to pw-cat as --target.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Absolute path of a systemd environment file. Each line must be in KEY=value form.
        Do not pass a Nix path: it would be copied to the world-readable Nix store.
        Use a runtime location such as /run/user/<uid>/live-asr.env instead.
        $HOME is not expanded by systemd.
      '';
    };

    workingDirectory = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Working directory of the service. Point it at the directory containing .env so the daemon can read the API key itself.";
    };

    extraArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional arguments passed to the serve subcommand.";
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];

    systemd.user.services.live-asr = {
      Unit = {
        Description = "Live ASR transcription daemon";
        Wants = [
          "pipewire.service"
          "wireplumber.service"
        ];
        After = [
          "pipewire.service"
          "wireplumber.service"
        ];
      };
      Service =
        {
          ExecStart = "${cfg.package}/bin/live_asr ${lib.concatMapStringsSep " " escapeServeArgument serveArguments}";
          Restart = "on-failure";
          RestartPreventExitStatus = [ 2 ];
          RestartSec = "2s";
          SuccessExitStatus = [ 130 ];
        }
        // lib.optionalAttrs (cfg.environmentFile != null) {
          EnvironmentFile = cfg.environmentFile;
        }
        // lib.optionalAttrs (cfg.workingDirectory != null) {
          WorkingDirectory = cfg.workingDirectory;
        };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
