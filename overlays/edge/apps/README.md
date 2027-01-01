# Edge apps: image delivery and preload contract

`overlays/edge/apps` builds four Deployments (`site`, `aluda`, `admin`, `dex`)
plus two one-shot secret Jobs (`dex-secrets`, `admin-secrets`). All of them pull
public, digest-pinned `linux/amd64` images with `imagePullPolicy: IfNotPresent`
(`site`, `aluda`, and `admin` are patched to their cosign-signed GHCR images in
`overlays/edge/apps/kustomization.yaml`; `dex` and the secret Jobs already use
digest-pinned registry images):

- **`site`** pulls
  `ghcr.io/jvishnefske/vishnefske-site:23de0a0@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54`
- **`admin`** pulls
  `ghcr.io/jvishnefske/vishnefske-admin:c48c05d@sha256:9c92675e7770152539e59b032abedba8a62f60b2beb683a5ea793bbbc12de463`
- **`aluda`** pulls
  `ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c`
- **`dex`** pulls
  `ghcr.io/dexidp/dex:v2.46.1@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab`
- **`dex-secrets` / `admin-secrets`** Jobs pull
  `docker.io/alpine/k8s:1.35.10@sha256:6b9b607247ab8f0d0bd2d6173a0b842b4d173c652475c9a715eec0c7ef27eac5`

An edge node — whether NixOS (apu2), Fedora CoreOS + k3s, or any stock Linux
k3s host — needs no preloaded images as long as it has outbound HTTPS to
`ghcr.io` and `docker.io`. The full cluster in `apps/vishnefske` is unchanged
and continues to use its Nix-preloaded images (`vishnefske/site`,
`vishnefske/admin`, `localhost/aluda/aluda-app`, etc.) with
`imagePullPolicy: Never`.

## Required images

| Workload | Image (exact, as the pod asks for it) | Pull policy | Source |
|---|---|---|---|
| `Deployment/site` | `ghcr.io/jvishnefske/vishnefske-site:23de0a0@sha256:85e08923f56684a81671f84d822b47806a22e1b96f0469eb02254ec8a0a8fe54` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |
| `Deployment/admin` | `ghcr.io/jvishnefske/vishnefske-admin:c48c05d@sha256:9c92675e7770152539e59b032abedba8a62f60b2beb683a5ea793bbbc12de463` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |
| `Deployment/aluda` | `ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |
| `Deployment/dex` | `ghcr.io/dexidp/dex:v2.46.1@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab` | `IfNotPresent` (upstream GHCR) | `apps/vishnefske/dex.yaml` |
| `Job/dex-secrets`, `Job/admin-secrets` | `docker.io/alpine/k8s:1.35.10@sha256:6b9b607247ab8f0d0bd2d6173a0b842b4d173c652475c9a715eec0c7ef27eac5` | `IfNotPresent` (upstream Docker Hub) | `apps/vishnefske/{dex,admin}-secrets.yaml` |

Check the rendered image refs at any time with:

```sh
kustomize build overlays/edge/apps | grep -E 'image:|imagePullPolicy:'
```

## How they are built and signed

| Image | Repo | Build / publish |
|---|---|---|
| `ghcr.io/jvishnefske/vishnefske-site` | `jvishnefske/homelab-flux` (`vishnefske.com/`) | Built from `vishnefske.com#site-image` (`nix/images.nix`) and pushed to GHCR by `.github/workflows/publish-vishnefske-images.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/homelab-flux/.github/workflows/publish-vishnefske-images.yml@refs/heads/main`) |
| `ghcr.io/jvishnefske/vishnefske-admin` | `jvishnefske/homelab-flux` (`vishnefske.com/`) | Built from `vishnefske.com#admin-image` (`nix/images.nix`) and pushed to GHCR by `.github/workflows/publish-vishnefske-images.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/homelab-flux/.github/workflows/publish-vishnefske-images.yml@refs/heads/main`) |
| `ghcr.io/jvishnefske/aluda-app` | `jvishnefske/aludaModelBasedDevelopment` | Built and pushed to GHCR by `publish-image.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/aludaModelBasedDevelopment/.github/workflows/publish-image.yml@refs/heads/main`) |
| `ghcr.io/dexidp/dex` | Upstream `dexidp/dex` | Upstream release pinned by tag and digest in `apps/vishnefske/dex.yaml` |

All our GHCR images are `x86_64-linux` (`linux/amd64`); an aarch64 node has no image.

Verify our cosign signatures offline/keyless before bumping a digest:

```sh
cosign verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/jvishnefske/homelab-flux/.github/workflows/publish-vishnefske-images.yml@refs/heads/main \
  ghcr.io/jvishnefske/vishnefske-admin@sha256:9c92675e7770152539e59b032abedba8a62f60b2beb683a5ea793bbbc12de463
```

## NixOS slot images and optional airgap preloading

Because every edge workload uses `imagePullPolicy: IfNotPresent` against
digest-pinned registry refs:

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
