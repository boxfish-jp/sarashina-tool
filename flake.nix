{
  description = "Live speech recognition with PipeWire and the Sarashina ASR API";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { nixpkgs, ... }:
    let
      system = builtins.currentSystem or "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      mkLiveAsrPackage =
        packagePkgs:
        let
          live_asr_source = packagePkgs.runCommandLocal "live-asr-source" { } ''
            mkdir -p $out
            cp ${./live_asr.py} $out/live_asr.py
            cp ${./live_asr_daemon.py} $out/live_asr_daemon.py
          '';
        in
        packagePkgs.writeShellApplication {
          name = "asr-sarashina";
          runtimeInputs = [
            (packagePkgs.python3.withPackages (ps: [
              ps.requests
              ps.python-dotenv
            ]))
            packagePkgs.pipewire
          ];
          text = ''
            exec python3 ${live_asr_source}/live_asr.py "$@"
          '';
        };
      live_asr = mkLiveAsrPackage pkgs;
      mkVicinaeExtensionPackage = packagePkgs: packagePkgs.buildNpmPackage {
        pname = "vicinae-extension-asr-sarashina";
        version = "0.1.0";
        src = packagePkgs.lib.fileset.toSource {
          root = ./vicinae-extension;
          fileset = packagePkgs.lib.fileset.unions [
            ./vicinae-extension/package.json
            ./vicinae-extension/package-lock.json
            ./vicinae-extension/tsconfig.json
            ./vicinae-extension/src
            ./vicinae-extension/assets
          ];
        };
        nodejs = packagePkgs.nodejs_22;
        npmDepsHash = "sha256-SawhwqdutvRewiYu1rJPuqTv9EJZZrkVXL6nqQetBIM=";
        installPhase = ''
          runHook preInstall
          mkdir -p $out
          cp -r dist/. $out/
          runHook postInstall
        '';
      };
      vicinaeExtension = mkVicinaeExtensionPackage pkgs;
    in
    {
      packages.${system} = {
        default = live_asr;
        "vicinae-extension" = vicinaeExtension;
      };
      apps.${system}.default = {
        type = "app";
        program = "${live_asr}/bin/asr-sarashina";
      };
      homeModules.default = import ./home-manager/asr-sarashina.nix {
        inherit mkLiveAsrPackage mkVicinaeExtensionPackage;
      };
      devShells.${system} = {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [
              ps.requests
              ps.python-dotenv
              ps.pytest
            ]))
            pkgs.pipewire
          ];
        };
        vicinae = pkgs.mkShell {
          packages = [ pkgs.nodejs_22 ];
        };
      };
    };
}
