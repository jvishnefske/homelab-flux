# Gitless Flux on Fedora CoreOS in QEMU

A throwaway experiment: can one Butane file turn a stock Fedora CoreOS image
into a single-node k3s that Flux drives **from an OCI artifact only**, with no
git source, no `flux bootstrap` and no one logged in? It is the apu2 edge
(`clusters/homelab-edge`) on a different OS, and a reusable recipe for other
gitless sites.

Nothing here is deployed. `publish.yml` packs only `clusters apps
infrastructure overlays` into the artifact, so `experiments/` never reaches a
cluster. The local mode changes only a **staged copy** of the tree in the cache,
never the repository.

## Files

| file | what |
|---|---|
| `node.bu` | the one node config: k3s binary (hash-pinned by Ignition), the rendered Flux entry point and `cluster-vars` in k3s's manifests dir, the image-cache importer, a ghcr.io mirror, a Zincati window |
| `run.sh` | fetch / build / up / status / events / mem / push / roll / down / clean |
| `pins.env` | every hash the run trusts: FCOS release and its xz and qcow2 sha256, the Fedora signing key, the k3s binary and airgap tarball |
| `images.txt` | images the edge needs beyond k3s's airgap tarball, derived from the manifests (`run.sh fetch` fails when they drift) |
| `mk-image.py` | a busybox stand-in for Nix-built images nothing publishes (none are left on the edge now) |
| `NOTES-dependson-latency.md` | the earlier dependsOn first-boot study (#54) |

## How it works

```
Butane (node.bu) --butane --strict--> Ignition --fw_cfg--> FCOS first boot
  cache-images.service   host image cache (guestfwd 10.0.2.100) -> k3s agent/images
  k3s.service            applies /var/lib/rancher/k3s/server/manifests/*:
    00-flux-system.yaml  kustomize build clusters/homelab-edge/flux-system
                         (slim source/kustomize/helm controllers + OCIRepository + Kustomization)
    01-cluster-vars.yaml TEST values (scripts/ci-cluster-vars.env keys, .invalid hosts)
    02-cosign-pub.yaml   ARTIFACT=local: the public key the OCIRepository verifies with
  Flux                   OCIRepository -> flux-system -> infra-controllers -> infra-configs -> apps
```

Two artifact sources:

* `ARTIFACT=published` (default): the production artifact
  `oci://ghcr.io/jvishnefske/homelab-flux-manifests:main`, cosign keyless
  verified against `publish.yml@refs/heads/main`. This is exactly what the apu2
  pulls.
* `ARTIFACT=local`: `flux push artifact` of **this checkout** to a
  `distribution` registry on the host (127.0.0.1:38050, reached by the guest as
  `10.0.2.101:5000` through a QEMU guestfwd). It is then signed with a throwaway
  cosign key (`--tlog-upload=false`, no Rekor and no OIDC). The staged
  `gotk-sync.yaml` points the OCIRepository at that registry
  (`insecure: true`, `verify.secretRef: cosign-pub`), so Flux's own reconcile
  of `clusters/homelab-edge` keeps pointing there. The cert-manager chart is
  pushed there too (OCI HelmRepository), so a node with **no internet at all**
  converges.

With `SOURCE=cache` (default) the digest-pinned GHCR app images
(`site`, `aluda`) are copied into the same registry with their digests, and the
node's `/etc/rancher/k3s/registries.yaml` mirrors `ghcr.io` to it. containerd
falls back to ghcr.io when the mirror lacks an image.

```sh
./run.sh fetch                      # ~1.9 GB cache: FCOS (gpg+sha256), k3s, images
ARTIFACT=local ./run.sh up          # cold boot, prints the stage timeline
ARTIFACT=local ./run.sh roll        # push a marked revision, time until applied
./run.sh events; ./run.sh mem; ./run.sh status
./run.sh down
```

Tools come from `nix shell` (run.sh re-execs itself). It needs `/dev/kvm`.

## Measurements

Host: rainier (NixOS, KVM). Guest: 2048 MiB, 2 vCPU, FCOS 45.20261201.3.2,
k3s v1.35.8+k3s1, Flux controllers source/kustomize v1.9.5 and helm v1.6.4.
Each run is a cold boot from a fresh qcow2 overlay with a warm host cache.
Seconds are counted from QEMU start and polled once a second over ssh.
`site-ready` means the site pod is Ready (`readyReplicas >= 1`), not the
Deployment's `Available`, which the edge's `maxUnavailable: 1` makes True
immediately.

| run | ssh | node Ready | OCIRepository Ready | site pod Ready | apps Ready |
|---|---|---|---|---|---|
| local, net normal (local2) | 24.5 | 56.3 | 94.4 | 246.1 | 253.7 |
| local, net normal (local3) | 23.2 | 51.3 | 85.2 | 212.9 | 221.7 |
| local, **no network** (`NET=restricted`) | 32.4 | 76.2 | 106.8 | 237.8 | 246.8 |
| local, **no network** (restricted2) | 18.2 | 35.4 | 68.7 | 174.4 | 186.4 |
| published (ghcr.io, keyless) (published1) | 30.4 | 62.3 | 93.7 | 224.5 | 231.1 |
| published (ghcr.io, keyless) (published2) | 22.2 | 48.3 | 88.9 | 219.4 | 227.8 |

No network means QEMU `restrict=on`. After restricted2 converged, the guest got
DNS failure (curl rc 6) for `ghcr.io` and `charts.jetstack.io`, connect
failure (rc 7) for `1.1.1.1`, and HTTP 200 only from the local registry
`10.0.2.101:5000`.

Flux objects Ready, seconds after guest kernel start (`run.sh events`, local2):
OCIRepository 88, Kustomization flux-system 106, HelmRelease cert-manager 174,
infra-controllers 192, infra-configs 228, apps 248. About half of first boot is
k3s plus the controllers coming up (about 90 s). The rest is the dependsOn chain
(cert-manager's Helm install, then each link's health checks); see
`NOTES-dependson-latency.md`.

Updates (`run.sh roll`, node running): from push to the probe ConfigMap applied
took **53.2 / 69.0 / 68.6 s**, i.e. at most the OCIRepository's `interval: 1m`
plus a few seconds of pull, verify and apply. Push plus cosign sign on the host
takes 0.5 to 1.6 s.

Tamper test: an artifact pushed to `:local` **without** a signature was
refused, and the node stayed on the last signed revision:
`SourceVerified=False VerificationError: failed to verify the signature using
provider 'cosign': no matching signatures were found for
'10.0.2.101:5000/homelab-flux-manifests@sha256:e507bf61…'`. A signed one
reports `verified signature of revision local@sha256:…`.

Memory with everything up (`run.sh mem`): guest used about 1.10 GiB of 1.95,
available about 0.83 GiB. RSS: k3s-server 502 to 513 MiB, containerd 159,
traefik 82 to 91, the Flux controllers and cert-manager 40 to 86 each. QEMU's
host RSS is about 2.0 GiB.

What went wrong on the way (and is now handled):

* containerd pulled the digest-pinned GHCR images through QEMU user networking
  at **about 190 KiB/s with stalls** (`ctr images pull`: 13.6 of 35 MB in 72 s),
  while `curl -4` in the same guest fetched the same blob at 30 MB/s, and 4
  parallel ranged curls at about 3.3 MB/s each. The pods sat in
  ContainerCreating for more than 6 minutes. Fix: the ghcr.io registry mirror
  above. On real hardware slirp is not in the path, so this is a QEMU artifact,
  not a finding about the apu2.
* `NET=restricted`: DHCPv4 gives no default gateway while IPv6 RA does, and k3s
  then picks `::1`. `node.bu` adds an IPv4 default route via the link when none
  exists.
* Fully offline, cert-manager's `HelmRepository` (`https://charts.jetstack.io`)
  kept infra-controllers Unknown indefinitely (the OCIRepository itself was
  Ready). Fix in local mode: an OCI HelmRepository on the same registry. A real
  airgapped site needs the same, or a chart vendored into the artifact.
* The old timeline's `site-available` fired while the pod was still pulling
  (see above), so the stage is now `site-ready`.

## Verdict

**VALIDATED.** A stock Fedora CoreOS image and one Butane file become a k3s node
that Flux reconciles from an OCI artifact with no git anywhere: `flux push
artifact`, then an OCIRepository with cosign verification, then the
Kustomization chain. It reaches a Ready site in about 3 to 4 minutes from
power-on, and applies a new revision within about a minute of a push. This holds
with the production keyless-signed artifact, with a locally pushed artifact
signed by a plain cosign key, and with the guest cut off from the internet. The
node rejects an unsigned artifact.

Limits: QEMU user networking only (no bridged LAN, no real TLS or ACME: the
ClusterIssuer and Certificates stay not Ready with `.invalid` test values), one
node, and timings from one host under variable load (compare the rows with
each other, not with the apu2).

## Reusing this elsewhere

What carries over to another gitless Flux site (for example behind a Proxmox
host, or the MVC examples):

1. **Bootstrap without `flux bootstrap`:** `kustomize build` of the entry
   point (controllers, OCIRepository and Kustomization), dropped into k3s's
   `server/manifests/`. The deploy controller retries until the CRDs exist.
2. **Source:** `flux push artifact oci://REG/REPO:TAG --path=DIR
   --revision=BRANCH@sha1:SHA`, then `flux tag artifact … --tag ENV`. The
   OCIRepository follows the tag.
3. **Trust without GitHub OIDC:** `cosign generate-key-pair` and `cosign sign
   --key cosign.key --tlog-upload=false --use-signing-config=false REF@DIGEST`
   (cosign v3). The cluster then needs the Secret `cosign.pub` and
   `verify: {provider: cosign, secretRef: {name: …}}`. Flux verifies it offline.
4. **The artifact must point at itself:** the sync file inside the artifact
   names the same registry and key, or the first reconcile of the root
   Kustomization reverts the bootstrap source.
5. **Airgap:** every other remote the manifests name (Helm repos, image
   registries) needs a local counterpart: an OCI HelmRepository, and a
   containerd `registries.yaml` mirror with images copied digest-preserving
   (`skopeo copy --preserve-digests`).
