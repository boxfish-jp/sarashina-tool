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
          name = "live_asr";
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
      vicinaeExtension = pkgs.buildNpmPackage {
        pname = "vicinae-extension-live-asr";
        version = "0.1.0";
        src = pkgs.lib.fileset.toSource {
          root = ./vicinae-extension;
          fileset = pkgs.lib.fileset.unions [
            ./vicinae-extension/package.json
            ./vicinae-extension/package-lock.json
            ./vicinae-extension/tsconfig.json
            ./vicinae-extension/src
            ./vicinae-extension/assets
          ];
        };
        nodejs = pkgs.nodejs_22;
        npmDepsHash = "sha256-cDDFI3zQPFu+ROPuuDnMKT7kDuuyXt54CXQyuL3ubCQ=";
        installPhase = ''
          runHook preInstall
          mkdir -p $out
          cp -r dist/. $out/
          runHook postInstall
        '';
      };
    in
    {
      packages.${system} = {
        default = live_asr;
        "vicinae-extension" = vicinaeExtension;
      };
      apps.${system}.default = {
        type = "app";
        program = "${live_asr}/bin/live_asr";
      };
      homeModules.default = import ./home-manager/live-asr.nix { inherit mkLiveAsrPackage; };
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
