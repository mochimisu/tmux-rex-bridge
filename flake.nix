{
  description = "Mirror tmux windows into native Rex terminals";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    rex = {
      url = "https://pkgs.superlogical.com/rex/nix/stable.tar.gz";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = {
    self,
    nixpkgs,
    rex,
  }: let
    eachSystem = nixpkgs.lib.genAttrs ["x86_64-linux" "aarch64-linux" "aarch64-darwin"];
    forPkgs = f: eachSystem (system: f nixpkgs.legacyPackages.${system} rex.packages.${system}.default);
  in {
    packages = forPkgs (pkgs: rexPackage: rec {
      tmux-rex-bridge = pkgs.callPackage ./nix/package.nix {inherit rexPackage;};
      default = tmux-rex-bridge;
    });

    checks = forPkgs (pkgs: rexPackage: {
      bridge = pkgs.callPackage ./nix/check.nix {
        inherit rexPackage;
        bridge = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      };
    });

    homeManagerModules.default = {
      imports = [
        rex.homeManagerModules.default
        ./nix/home-manager.nix
      ];
    };
    homeModules.default = self.homeManagerModules.default;
  };
}
