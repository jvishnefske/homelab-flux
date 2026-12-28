{
  description = "vishnefske.com: container images built with Nix (for the homelab k3s cluster)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    # mw-pki (the admin image's board enrolment); its source when the flake
    # does not package it. Same nixos-26.05 as ours.
    middleware = {
      url = "github:jvishnefske/middleware";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, middleware }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      # Image tag = this repo's git revision ("-dirty" for uncommitted trees).
      tag = self.shortRev or self.dirtyShortRev or "dev";
      rev = self.rev or self.dirtyRev or tag;
      images = import ./nix/images.nix { inherit pkgs tag rev middleware; src = self; };
    in {
      # images.<name>: docker-archive tarballs (services.k3s.images takes them).
      legacyPackages.${system} = { inherit images tag; };
      # Flat aliases for `nix build .#site-image` etc.
      packages.${system} = pkgs.lib.mapAttrs' (n: v: { name = "${n}-image"; value = v; }) images;
    };
}
