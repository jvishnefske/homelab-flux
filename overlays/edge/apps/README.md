# Edge apps: image delivery and preload contract

`overlays/edge/apps` builds two Deployments, `site` and `aluda`. Both now pull
public, digest-pinned, cosign-signed `linux/amd64` images from GHCR with
`imagePullPolicy: IfNotPresent` (patched in
`overlays/edge/apps/kustomization.yaml`):

- **`site`** pulls
  `ghcr.io/jvishnefske/vishnefske-site:23de0a0@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54`
- **`aluda`** pulls
  `ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c`

An edge node — whether NixOS (apu2), Fedora CoreOS + k3s, or any stock Linux
k3s host — needs no preloaded images as long as it has outbound HTTPS to
`ghcr.io`. The full cluster in `apps/vishnefske` is unchanged and continues to
use its Nix-preloaded images (`vishnefske/site`, `localhost/aluda/aluda-app`,
etc.) with `imagePullPolicy: Never`.

## Required images

| Deployment | Image (exact, as the pod asks for it) | Pull policy | Source |
|---|---|---|---|
| `site` | `ghcr.io/jvishnefske/vishnefske-site:23de0a0@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |
| `aluda` | `ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |

Check the rendered image refs at any time with:

```sh
kustomize build overlays/edge/apps | grep -E 'image:|imagePullPolicy:'
```

## How they are built and signed

| Image | Repo | Build / publish |
|---|---|---|
| `ghcr.io/jvishnefske/vishnefske-site` | `jvishnefske/homelab-flux` (`vishnefske.com/`) | Built from `vishnefske.com#site-image` (`nix/images.nix`) and pushed to GHCR by `.github/workflows/publish-vishnefske-images.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/homelab-flux/.github/workflows/publish-vishnefske-images.yml@refs/heads/main`) |
| `ghcr.io/jvishnefske/aluda-app` | `jvishnefske/aludaModelBasedDevelopment` | Built and pushed to GHCR by `publish-image.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/aludaModelBasedDevelopment/.github/workflows/publish-image.yml@refs/heads/main`) |

Both images are `x86_64-linux` (`linux/amd64`); an aarch64 node has no image.

Verify either signature offline/keyless before bumping a digest:

```sh
cosign verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/jvishnefske/homelab-flux/.github/workflows/publish-vishnefske-images.yml@refs/heads/main \
  ghcr.io/jvishnefske/vishnefske-site@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54
```

## NixOS slot images and optional airgap preloading

Because both edge Deployments use `imagePullPolicy: IfNotPresent` against
public GHCR refs:

- **NixOS slot images (`jvishnefske/nixos-x86-squashfs`)**:
  - `hosts/apu2.nix` (edge node) no longer needs `siteImages.site` or
    `aludaImages` in `services.k3s.images` when it can reach `ghcr.io`. Existing
    preloaded tarballs remain harmless (and are still used when switching to
    the full `apps/vishnefske` overlay).
  - `hosts/wyse.nix` (full cluster, `apps/vishnefske`) continues to preload
    `siteImages`, middleware images, and `aludaImages` via `services.k3s.images`.
- **Air-gapped / offline edge node (optional preload)**:
  To satisfy `imagePullPolicy: IfNotPresent` without outbound registry access,
  save the exact published OCI manifests (preserving the pinned digest) into
  `/var/lib/rancher/k3s/agent/images/` (or import them with `k3s ctr -n k8s.io images import`):

  ```sh
  skopeo copy \
    docker://ghcr.io/jvishnefske/vishnefske-site:23de0a0@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54 \
    docker-archive:vishnefske-site.tar:ghcr.io/jvishnefske/vishnefske-site:23de0a0
  sudo k3s ctr -n k8s.io images import vishnefske-site.tar
  ```

  Do the same for `ghcr.io/jvishnefske/aluda-app`. Note that retagging a
  locally built Nix tarball (`vishnefske/site:<tag>`) will only match a
  digest-pinned Deployment if its manifest digest is identical to the pinned
  GHCR digest; copying the published manifest with `skopeo` guarantees the
  digest matches.

## Validation guard

`scripts/validate.sh` inspects every `imagePullPolicy: Never` image rendered by
`overlays/edge/apps` and diffs the names against
`overlays/edge/preloaded-images.txt` (currently empty). If a future change
re-introduces a `Never`-pull image on the edge overlay without acknowledging it
there, `validate.sh` fails.

See also: `../allowed-objects.txt` (what this overlay may build),
`../preloaded-images.txt` (the `imagePullPolicy: Never` allowlist checked by
`scripts/validate.sh`), `apps/vishnefske/kustomization.yaml` (`images:`), and
the top-level README's "Images" section.
