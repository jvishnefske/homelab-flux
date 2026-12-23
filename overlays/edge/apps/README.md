# Edge apps: the image preload contract

`overlays/edge/apps` builds two Deployments, `site` and `aluda`. Both run
`imagePullPolicy: Never` on images that are **built by Nix and published
nowhere** (no registry holds them). Flux applies the manifests on any node,
but the pods start only if the node already has the image in its containerd
store. On the NixOS slot images (apu2, Wyse) it does; on any other node
(Fedora CoreOS + k3s, a stock Ubuntu k3s, ...) it does not, and you must put
it there yourself.

## Required images

| Deployment | Image (exact, as the pod asks for it) | Source of the tag |
|---|---|---|
| `site` | `vishnefske/site:cc0ae04` | `apps/vishnefske/kustomization.yaml` `images:` (`name: vishnefske/site`) |
| `aluda` | `localhost/aluda/aluda-app:438881f` | same file (`name: localhost/aluda/aluda-app`) |

The manifests (`apps/vishnefske/site.yaml`, `aluda.yaml`) carry the placeholder
tag `set-in-kustomization`; the `images:` block rewrites it. **That block is
the source of truth.** When it is bumped (by `deploy-site.sh` in the NixOS
repo, via a `deploy-site/<tag>` PR) this table must follow; check with:

```sh
kustomize build overlays/edge/apps | grep -E 'image: (vishnefske/site|localhost/aluda/aluda-app):'
```

The tag is the short git revision of the repo the image is built from. The
other Nix-built images the full cluster pins the same way (`vishnefske/admin`,
`localhost/mw/*`, ...) are not part of the edge; only these two are needed.

## How they are built

| Image | Repo (private) | Flake output |
|---|---|---|
| `vishnefske/site` | `jvishnefske/vishnefske.com` (`main` only) | `nix build github:jvishnefske/vishnefske.com#site-image`, i.e. `legacyPackages.x86_64-linux.images.site` (`nix/images.nix`, `dockerTools.buildLayeredImage`, name `vishnefske/site`, tag = flake `shortRev`) |
| `localhost/aluda/aluda-app` | `jvishnefske/aludaModelBasedDevelopment` | `nix build github:jvishnefske/aludaModelBasedDevelopment#image-aluda-app` (`nix/image.nix`; tag = flake `shortRev`) |

Each result is a **docker-archive tarball** (`result` is the file). Build at
the rev named in the table (`...?rev=<tag>` or a checkout of it) so the tag
inside the tarball equals the tag in the manifest. Both outputs are
`x86_64-linux`; an aarch64 node has no image.

## How NixOS slot images preload them

The NixOS repo (`jvishnefske/nixos-x86-squashfs`) takes both flakes as inputs
(`vishnefske-site`, `aluda`) and lists the tarballs in `services.k3s.images`:

- `hosts/apu2.nix` (the edge node): `siteImages.site` and `aludaImages`
- `hosts/wyse.nix`: every site image, the middleware images and `aludaImages`

NixOS links each tarball into `/var/lib/rancher/k3s/agent/images/`
(bind-mounted from `/persist/rancher`, see `modules/k3s/node.nix`), and k3s
imports that directory into containerd at startup. The image is therefore
present before Flux's first reconcile. The flake inputs' locked revs must
equal the tags above, or the node preloads a different tag than the manifest
asks for.

## Non-NixOS node: what to do

1. Build both tarballs on a machine with Nix (see above) at the tags in the
   table, and copy them to the node.
2. Import them into containerd's `k8s.io` namespace (the one the kubelet
   uses; the default namespace does not work):

   ```sh
   sudo k3s ctr -n k8s.io images import site-cc0ae04.tar
   sudo k3s ctr -n k8s.io images import aluda-app-438881f.tar
   sudo k3s ctr -n k8s.io images ls | grep -E 'vishnefske/site|aluda/aluda-app'
   ```

   Alternative (airgap): copy the tarballs to
   `/var/lib/rancher/k3s/agent/images/`. k3s imports that directory only when
   it **starts**, so the k3s service needs a restart after adding files.
3. Check the listed names equal the table exactly (`vishnefske/site:cc0ae04`,
   `localhost/aluda/aluda-app:438881f`; containerd may show the first with a
   `docker.io/` prefix, which is the same reference). A tarball with another
   name or tag imports fine and is still not found.
4. Repeat for every new tag when `images:` is bumped. Nothing does this off
   NixOS; Flux does not know about it.

Importing is per node. `aluda` is not pinned to a node, so on a multi-node
cluster the images are needed on every node a pod can land on.

## Failure symptom

Flux reports `Ready` (it applied the manifests; it does not prove the pods
run), but the pods never start:

```
$ kubectl -n vishnefske get pods
site-...    0/1   ErrImageNeverPull   0   5m
aluda-...   0/1   ErrImageNeverPull   0   5m
$ kubectl -n vishnefske describe pod site-...
  Warning  Failed  kubelet  Container image "vishnefske/site:cc0ae04" is not present with pull policy of Never
```

`ErrImageNeverPull` means the image is missing from that node's containerd
store, or present under a different name or tag: do the import above. It is
not a registry, credential or network problem, and removing
`imagePullPolicy: Never` does not help, since there is nothing to pull.

See also: `../allowed-objects.txt` (what this overlay may build),
`apps/vishnefske/kustomization.yaml` (`images:`), and the top-level README's
"Images" section.
