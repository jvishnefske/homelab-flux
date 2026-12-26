# Edge apps: the image preload contract

`overlays/edge/apps` builds two Deployments, `site` and `aluda`:

- **`aluda`** pulls its public, cosign-signed image from GHCR
  (`ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c`,
  `imagePullPolicy: IfNotPresent`, `linux/amd64`), patched in
  `overlays/edge/apps/kustomization.yaml`. Edge nodes do not need to preload
  it (outbound HTTPS to `ghcr.io` is enough; the full cluster in
  `apps/vishnefske` still uses the Nix-preloaded `localhost/aluda/aluda-app`).
- **`site`** runs `imagePullPolicy: Never` on an image that is **built by Nix
  and published nowhere** (no registry holds it). Flux applies the manifest on
  any node, but the `site` pod starts only if the node already has the image in
  its containerd store. On the NixOS slot images (apu2, Wyse) it does; on any
  other node (Fedora CoreOS + k3s, a stock Ubuntu k3s, ...) it does not, and
  you must put it there yourself.

## Required images

| Deployment | Image (exact, as the pod asks for it) | Pull policy | Source |
|---|---|---|---|
| `site` | `vishnefske/site:cc0ae04` | `Never` (must preload) | `apps/vishnefske/kustomization.yaml` `images:` (`name: vishnefske/site`) |
| `aluda` | `ghcr.io/jvishnefske/aluda-app:f02e3b3@sha256:e023d9075d7ce47e853e5017474655503ae6b16318b5ed6ffa3ad71416dd522c` | `IfNotPresent` (pulled from GHCR) | `overlays/edge/apps/kustomization.yaml` patch |

For `site`, `apps/vishnefske/site.yaml` carries the placeholder tag
`set-in-kustomization` and `apps/vishnefske/kustomization.yaml`'s `images:`
block rewrites it. **That block is the source of truth.** When it is bumped (by
`deploy-site.sh` in the NixOS repo, via a `deploy-site/<tag>` PR) this table
must follow; check with:

```sh
kustomize build overlays/edge/apps | grep -E 'image:'
```

The tag on `site` is the short git revision of `jvishnefske/vishnefske.com`.
The other Nix-built images the full cluster pins the same way
(`vishnefske/admin`, `localhost/mw/*`, ...) are not part of the edge; only
`vishnefske/site` needs preloading on an edge node.

## How they are built

| Image | Repo | Build / publish |
|---|---|---|
| `vishnefske/site` | `jvishnefske/vishnefske.com` (private, `main` only) | `nix build github:jvishnefske/vishnefske.com#site-image`, i.e. `legacyPackages.x86_64-linux.images.site` (`nix/images.nix`, `dockerTools.buildLayeredImage`, name `vishnefske/site`, tag = flake `shortRev`) |
| `ghcr.io/jvishnefske/aluda-app` | `jvishnefske/aludaModelBasedDevelopment` | Built and pushed to GHCR by `publish-image.yml` on `main`, cosign keyless signed (`https://github.com/jvishnefske/aludaModelBasedDevelopment/.github/workflows/publish-image.yml@refs/heads/main`) |

For `vishnefske/site`, the Nix result is a **docker-archive tarball** (`result`
is the file). Build at the rev named in the table (`...?rev=<tag>` or a
checkout of it) so the tag inside the tarball equals the tag in the manifest.
Both `vishnefske/site` and `ghcr.io/jvishnefske/aluda-app` are `x86_64-linux`
(`linux/amd64`); an aarch64 node has no image.

## How NixOS slot images preload `site`

The NixOS repo (`jvishnefske/nixos-x86-squashfs`) takes the site flake as an
input (`vishnefske-site`) and lists the tarball in `services.k3s.images`:

- `hosts/apu2.nix` (the edge node): `siteImages.site` (`aludaImages` is no
  longer required by `overlays/edge/apps`, which pulls `aluda` from GHCR)
- `hosts/wyse.nix`: every site image, the middleware images and `aludaImages`
  (used by the full cluster in `apps/vishnefske`)

NixOS links each tarball into `/var/lib/rancher/k3s/agent/images/`
(bind-mounted from `/persist/rancher`, see `modules/k3s/node.nix`), and k3s
imports that directory into containerd at startup. The `site` image is
therefore present before Flux's first reconcile. The flake input's locked rev
must equal the tag above, or the node preloads a different tag than the
manifest asks for.

## Non-NixOS node: what to do

Only `site` requires manual preloading (`aluda` pulls automatically from GHCR):

1. Build the `site` tarball on a machine with Nix (see above) at the tag in the
   table, and copy it to the node.
2. Import it into containerd's `k8s.io` namespace (the one the kubelet uses;
   the default namespace does not work):

   ```sh
   sudo k3s ctr -n k8s.io images import site-cc0ae04.tar
   sudo k3s ctr -n k8s.io images ls | grep 'vishnefske/site'
   ```

   Alternative (airgap): copy the tarball to
   `/var/lib/rancher/k3s/agent/images/`. k3s imports that directory only when
   it **starts**, so the k3s service needs a restart after adding files.
3. Check the listed name equals the table exactly (`vishnefske/site:cc0ae04`;
   containerd may show it with a `docker.io/` prefix, which is the same
   reference). A tarball with another name or tag imports fine and is still not
   found.
4. Repeat for every new tag when `images:` is bumped. Nothing does this off
   NixOS; Flux does not know about it.

Importing is per node. On a multi-node cluster the `site` image is needed on
every node a `site` pod can land on.

## Failure symptom

Flux reports `Ready` (it applied the manifests; it does not prove the pods
run), but the `site` pod never starts:

```
$ kubectl -n vishnefske get pods
site-...    0/1   ErrImageNeverPull   0   5m
aluda-...   1/1   Running             0   5m
$ kubectl -n vishnefske describe pod site-...
  Warning  Failed  kubelet  Container image "vishnefske/site:cc0ae04" is not present with pull policy of Never
```

`ErrImageNeverPull` means the `site` image is missing from that node's
containerd store, or present under a different name or tag: do the import
above. It is not a registry, credential or network problem, and removing
`imagePullPolicy: Never` does not help, since `vishnefske/site` is not
published to any registry.

See also: `../allowed-objects.txt` (what this overlay may build),
`../preloaded-images.txt` (the `imagePullPolicy: Never` images checked by
`scripts/validate.sh`), `apps/vishnefske/kustomization.yaml` (`images:`), and
the top-level README's "Images" section.
