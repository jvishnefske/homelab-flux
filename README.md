# homelab-flux

Flux GitOps for the two-node homelab k3s cluster (Wyse 5070 server + PC Engines
APU2 agent; NixOS hosts from `jvishnefske/nixos-x86-squashfs`).

```
clusters/homelab/         Flux entry point: flux-system and the Kustomizations
                          infra-controllers -> infra-configs -> apps, and zenoh-routes
infrastructure/
  controllers/            cert-manager (HelmRelease), k3s Traefik tuning (HelmChartConfig)
  configs/                Let's Encrypt ClusterIssuer, CoreDNS overrides
apps/vishnefske/          vishnefske.com and its services (namespace vishnefske)
  admin-tpm/              TPM signing for the admin console (committed, not enabled)
apps/zenoh-routes/        the zenoh-routes namespace, reconciled on its own
ansible/                  out-of-band Secrets and one-time setup (cluster.yml)
.github/workflows/        validate (the PR check), publish and rollback of the artifact
scripts/                  validate.sh (what CI runs), flux-subst.py (Flux's substitution, offline)
justfile                  operator shortcuts (validate, publish status, admin Secrets)
```

**This repo is public. Nothing secret or personal goes in it.** Hostnames, the
Let's Encrypt e-mail and the owner's e-mail are substituted by Flux from the
`cluster-vars` Secret (`postBuild.substituteFrom`); credentials live in
Secrets created out of band (see [Secrets](#secrets)).

### `LETSENCRYPT_SERVER` (optional cluster-vars key)

The ACME directory the `letsencrypt` ClusterIssuer registers with. Not set in
`cluster-vars` by default, so the manifest's default applies and production
Let's Encrypt (`https://acme-v02.api.letsencrypt.org/directory`) is used;
existing clusters need no change. Test or dev nodes set it in their
`cluster-vars` Secret (`ansible/cluster.yml` does not manage it, so add the key
with `kubectl -n flux-system patch secret cluster-vars --type merge -p
'{"stringData":{"LETSENCRYPT_SERVER":"..."}}'`, or in the node's own Secret):

| Use | Value |
|---|---|
| production (default) | `https://acme-v02.api.letsencrypt.org/directory` |
| staging | `https://acme-staging-v02.api.letsencrypt.org/directory` |
| offline test node | any non-resolvable URL, e.g. `https://acme.invalid/directory` |

The ClusterIssuer name (`letsencrypt`) and `privateKeySecretRef`
(`letsencrypt-account`) stay the same for every server: cert-manager registers
the account key once per server URL, a node targets one server at a time, and
Certificates reference the issuer by name, so renaming for staging would force
edits to every Ingress. A node moved from production to staging should delete
the `letsencrypt-account` Secret so it gets a fresh key. Note that
`LETSENCRYPT_EMAIL` must still be an address the server accepts (staging
rejects `.invalid` too).

## How changes reach the cluster

```
branch -> PR -> validate (required) -> automerge -> main
       -> publish: oci://ghcr.io/jvishnefske/homelab-flux-manifests:<sha7> and :main, cosign-signed
       -> Flux pulls :main and applies it if the signature verifies
```

- **`main` is gated.** A repository ruleset requires a pull request and a
  green `validate` check, and allows no force pushes, deletion or bypass.
  Open the PR with `gh pr create --fill && gh pr merge --auto --merge`; it
  merges by itself once `validate` passes.
- **`validate`** (`.github/workflows/validate.yml`) runs
  `scripts/validate.sh`; run it locally with `just validate`. It builds the
  path of every Flux Kustomization in `clusters/homelab` (a directory
  without a `kustomization.yaml` gets the one Flux would generate),
  substitutes placeholder `cluster-vars` (`scripts/ci-cluster-vars.env`) the
  way Flux does, including the doubled-dollar escape and
  `kustomize.toolkit.fluxcd.io/substitute: disabled`, and fails on a
  variable that isn't defined. Then `kubeconform -strict` against the
  Kubernetes schemas and the CRD catalog (Flux, cert-manager, Traefik), and
  `ansible-playbook --syntax-check ansible/cluster.yml`.
- **`publish`** (`.github/workflows/publish.yml`) runs on every push to
  `main`: validate again on the merge commit, `flux push artifact` of the
  whole tree as `:<sha7>` with revision `main@sha1:<sha>`, `cosign sign`
  (keyless, the workflow's GitHub OIDC identity) and `flux tag artifact
  … --tag main`. The package is public, so the cluster pulls it without
  credentials. `just publish-status` shows what Flux has.
- **Flux** follows `:main` through `OCIRepository/flux-system`
  (`clusters/homelab/flux-system/gotk-sync.yaml`, polled every minute) and only
  applies an artifact signed by
  `.github/workflows/publish.yml@refs/heads/main` of this repo. Anything
  signed by another branch, another workflow or not at all fails
  verification and is not applied.
- **Rollback:** run the `rollback` workflow with the commit to go back to
  (`gh workflow run rollback.yml -f sha=<sha>`). It points `:main` at that
  commit's artifact, whose signature still verifies. The next merge moves
  `:main` forward again, so follow up with a `git revert` PR.
- **Flux upgrades:** don't rerun `flux bootstrap`, which would bring back the
  GitRepository and its deploy key. Regenerate the components in a PR:
  `flux install --version=<v> --export > clusters/homelab/flux-system/gotk-components.yaml`,
  then `scripts/flux-rbac-explicit.py write` (it replaces the wildcard RBAC of
  the Flux ClusterRoles with explicit lists; update its `UPSTREAM_PLURALS` from
  the new release's CRDs first), and bump the Flux version pinned in
  `publish.yml` and `rollback.yml`.

## Single-node entry point (`clusters/homelab-edge`)

When the Wyse is down, the APU2 can run alone as a one-node k3s (server, SQLite)
with Flux from its NixOS image (`modules/k3s/standalone.nix`). It follows the
same signed artifact as the full cluster but reconciles `./clusters/homelab-edge`:

```
clusters/homelab-edge/   flux-system (slimmed controllers + sync), infrastructure.yaml, apps.yaml
overlays/edge/           kustomize overlays ON the existing manifests:
  flux/                  gotk-components without notification-controller, memory limits
  controllers/           cert-manager without the wyse pin, memory limits; Traefik tuning
  configs/               ClusterIssuer, CoreDNS override, TLS 1.3 (unchanged)
  apps/                  apps/vishnefske minus everything but site, admin, dex, aluda and /rust's Service
                         (aluda pulls from GHCR; README.md there covers preloading site off NixOS)
  allowed-objects.txt    what overlays/edge/apps may build; validate fails otherwise
  preloaded-images.txt   images overlays/edge/apps runs with imagePullPolicy: Never; validate fails otherwise
```

`clusters/homelab` is untouched and stays the entry point for the full cluster;
a node follows exactly one of them. The edge needs the `cluster-vars` Secret
(SITE_HOST, LETSENCRYPT_EMAIL, POMODORO_OWNER_EMAIL) and no other Secret.
Its Secret is made with `ansible-playbook cluster.yml -e single_node=true`
(see the playbook's header): only `cluster-vars`, nothing for pods that do not run.
Switching back to the full cluster means pointing the node's `flux-system`
Kustomization (or the image's pinned sync file) at `./clusters/homelab`.

## Services

Every host below is `<name>.${SITE_HOST}`; TLS comes from Let's Encrypt
through cert-manager, and Traefik routes by host. Manifests are in
`apps/vishnefske/`.

| Host | Service | Login | Manifest |
| --- | --- | --- | --- |
| (apex) | static site | none | `site.yaml` |
| (apex) `/rust` | EmitRust transpiler frontend, on a VM outside the cluster (hand-set endpoint) | none | `rust.yaml`, routed by `site.yaml` |
| `auth` | Dex (OIDC provider; runs on the APU2 edge too) | the identity provider for the rest; passwordless: GitHub OAuth only, no password database | `dex.yaml`, `dex-secrets.yaml`, [DEX.md](apps/vishnefske/DEX.md) |
| `git` | Gerrit | Dex (OIDC) | `gerrit.yaml` |
| `git2` | Gitea: **disabled** (not in `kustomization.yaml`; `gitea.yaml` is kept to re-enable it, `gitea-pvc.yaml` preserves `gitea-data`) | n/a | `gitea.yaml`, `gitea-pvc.yaml` |
| `aluda` | aluda model editor and simulator: a static egui/wasm bundle, everything runs in the browser | none | `aluda.yaml` |
| `timer` | Pomodoro timer | Dex (client `pomodoro`), owner only; anyone can watch | `pomodoro.yaml` |
| `fbot` | the factorio-bot's live run as an HLS stream, proxied from the bot host (192.168.1.148:8097, outside the cluster, hand-set endpoint) | Dex (client `fbot-stream`), owner only; nothing is public | `fbot-stream.yaml`, `fbot-stream-secrets.yaml`, `fbot-stream/` |
| `admin` | middleware admin console: NATS channels, mTLS certificate requests and board enrolment | Dex (client `admin`), owner only; also on the APU2 edge | `admin.yaml` |
| `pond` | Pond, which is Apache Guacamole: the owner's LAN desktops (VNC) in the browser, for the phone; guacd and Guacamole on the Wyse | Dex through oauth2-proxy (client `pond`, code flow + PKCE), owner only (the owner's verified e-mail); nothing of Pond is reachable before that. Optionally (off by default) behind Cloudflare Tunnel + Access instead of the port forward: a one-time PIN to the owner's e-mail first | `pond.yaml`, `pond-secrets.yaml`, `pond-db.yaml`, [POND.md](apps/vishnefske/POND.md); the option: `cloudflare-tunnel/`, [CLOUDFLARE.md](apps/vishnefske/CLOUDFLARE.md) |
| `grafana` | Grafana, with the pub/sub dashboard (`grafana/pubsub.json`) | Dex (client `grafana`), owner only | `monitoring.yaml` |
| `nats` | NATS over websocket, for browsers | NATS's own config (`nats-config` Secret) | `nats.yaml` |
| `pubsub` | edge pub/sub: NATS over mutual TLS (TLS passthrough, `:443`) | client certificate from the edge CA | `pubsub.yaml`, [PUBSUB.md](apps/vishnefske/PUBSUB.md) |

In-cluster only: PostgreSQL (`postgres.yaml`, one server for Pond and
Gerrit (Gitea's database is unused while Gitea is disabled),
it also creates a database for Gerrit, which keeps its data
in NoteDb instead) and Prometheus (`monitoring.yaml`, scrapes the admin
console's `/metrics` through its Service with a bearer token).

### Watching a run on a phone

`https://fbot.${SITE_HOST}` shows what the factorio-bot is doing right now, as
live video, to the owner and nobody else:

1. Open the address in the phone's browser (iOS Safari plays the stream
   itself; Android Chrome uses the hls.js the page loads). No app, no VNC.
2. Dex sends the owner to GitHub the first time; the session cookie
   then lasts a day.
3. The page is a `<video>` of the bot's screen, about 10 s behind real time.
   It is view-only: for control use `live/vncview.py` from the LAN.

The video comes from the factorio-bot host, `192.168.1.148:8097`
(`live/stream.py` in jvishnefske/factorio-bot, started with every run). Nothing in
the cluster starts it, so between runs the proxy answers 502, "the stream source is not
reachable". The Service `fbot-source` and its
hand-set EndpointSlice point at that address; change both if it moves.

`fbot-stream/proxy.py` is the proxy (stdlib Python in the stock python image,
pinned by digest): Dex login with PKCE, an owner-only check on the ID
token's e-mail (`POMODORO_OWNER_EMAIL`, verified), a signed cookie, and it
forwards only `GET`/`HEAD` of `/`, `/stream.m3u8` and `/<name>.ts`, only with a
session. `python3 -m unittest discover -s apps/vishnefske/fbot-stream` runs
its tests (`validate` does too). After a deploy, check: `kubectl -n vishnefske
get job fbot-stream-secrets` completed, `get certificate`/`ingress` has
`fbot-stream-tls` ready, and `curl -sI https://fbot.${SITE_HOST}/` answers a 302
to `/auth/login`, `curl -s -o /dev/null -w '%{http_code}'
https://fbot.${SITE_HOST}/stream.m3u8` a 401.

### Admin console

The console and its board enrolment are described in
`vishnefske.com/admin/README.md`. Its machine endpoints are kept off the
public Ingress by the IngressRoute `admin-internal` in `admin.yaml`:

- `/metrics` always answers 403 through Traefik (Prometheus doesn't use
  the Ingress).
- `/api/signer/` (the signer on the Wyse) is allowed only from the pod and
  service CIDRs and the LAN. The comment in `admin.yaml` explains why
  Traefik's view of the client address can be trusted here, when it can't,
  and the `curl` check to run from outside the LAN.
- `POST /api/enroll` stays public. Operators enrol boards from anywhere with
  a Dex bearer token.

Enrolment answers 503 until the admin pod can sign with the Zenoh CA key
in the Wyse's TPM. `apps/vishnefske/admin-tpm/` provides that: a device plugin
for `/dev/tpmrm0`, the tpm2-pkcs11 store, and the `mw-pki` settings. It is
committed but not enabled. [ADMIN-TPM.md](apps/vishnefske/ADMIN-TPM.md) has
the security trade-off, the NixOS changes it needs and the enable steps.

## Images

App images built by us come from Nix in the private `vishnefske.com` repo and
are preloaded on the nodes by NixOS (`services.k3s.images`), so their
manifests use `imagePullPolicy: Never` and there is no registry for them. The
tag is that repo's git revision, set in one place:
`apps/vishnefske/kustomization.yaml` (`images:`). `deploy-site.sh` in the
NixOS repo bumps it after the images are on the nodes, in an automerge PR
(branch `deploy-site/<tag>`) like any other change. The middleware images
(`localhost/mw/*`) and the aluda web app (`localhost/aluda/aluda-app`) are built
the same way in their own repos, carry those repos' revisions and reach the
nodes by the same route. A node that is not a NixOS slot image has to import
them by hand: [overlays/edge/apps/README.md](overlays/edge/apps/README.md).

`pomodoro` and `gerrit` are the exception on the full cluster: `pomodoro.yaml`
and `gerrit.yaml` name the published images
(`ghcr.io/jvishnefske/vishnefske-pomodoro`, `-gerrit`; built from
`vishnefske.com/` here by `publish-vishnefske-images.yml`, cosign-signed) by
tag and digest with `imagePullPolicy: IfNotPresent`, so the node pulls them
and they have no `images:` entry. `deploy-site.sh` stops on an image name
`images:` does not list, so the NixOS config must not preload those two.

The edge overlay (`overlays/edge/apps`) patches `site`
(`ghcr.io/jvishnefske/vishnefske-site`), `admin`
(`ghcr.io/jvishnefske/vishnefske-admin`) and `aluda`
(`ghcr.io/jvishnefske/aluda-app`) to pull their public, digest-pinned,
cosign-signed GHCR images (`imagePullPolicy: IfNotPresent`), so an edge node
needs no Nix-preloaded images to run them. `scripts/validate.sh` still checks
every `imagePullPolicy: Never` image the edge overlay builds against
`overlays/edge/preloaded-images.txt` (currently empty), failing if a new
unacknowledged `Never`-pull image is introduced.

Upstream images are pinned by tag (some also by digest) and pulled on first
use (`imagePullPolicy: IfNotPresent`): Prometheus and Grafana from Docker Hub;
Pond's Guacamole and guacd (Docker Hub) and oauth2-proxy (quay.io), by digest;
the `admin-secrets` Job's image pinned by digest; and, with `admin-tpm/`,
`squat/generic-device-plugin`; and, with `cloudflare-tunnel/`,
`cloudflare/cloudflared` (Docker Hub), by digest.

## Secrets

- `ansible/cluster.yml` writes every Secret that holds a credential from a
  private directory that is never committed (`secrets.env` and a few files),
  and does the one-time setup. It is
  idempotent; `--check --diff` shows drift without changing anything.
- `pubsub-tls` and `pubsub-users` belong to `edge-ca` on the Wyse; the
  playbook only checks that they exist.
- `ADMIN_TPM_PIN` (the TPM token PIN, Secret `admin` key `MW_PKI_PIN`) is
  optional and only used with `admin-tpm/` enabled.

Every Secret, its keys and the Dex clients (made in the cluster by the `dex-secrets` Job) are listed in
[`apps/vishnefske/SECRETS.md`](apps/vishnefske/SECRETS.md).

## Signing in

Dex (`https://auth.${SITE_HOST}`) has no password database
(`enablePasswordDB: false`): the only connector is GitHub OAuth, so the login
is whatever GitHub asks for (a passkey, if the owner has one there). Dex
passes no groups on: each app lets in only the owner's verified e-mail
(`POMODORO_OWNER_EMAIL`), which must be the primary verified address of the
GitHub account. Another GitHub user can authenticate to Dex but is refused by
every app. The owner's one-time steps are in
[`apps/vishnefske/DEX.md`](apps/vishnefske/DEX.md).

## Placement

The router forwards 80/443 to the APU2. Traefik runs on both nodes with
`externalTrafficPolicy: Local`, and the static site has a replica on each
node behind an `internalTrafficPolicy: Local` Service, so the site keeps
being served by the APU2 alone while the Wyse (control plane) is down.
PostgreSQL, Gerrit, NATS and the edge pub/sub are pinned to the Wyse (RAM). The APU2 edge (`overlays/edge/apps`) carries the
static site, aluda, the admin console and Dex.
Pond (Guacamole and guacd) is pinned to the Wyse too, so VNC reaches the desktops
from the Wyse's LAN address, the one their firewalls allow. The admin console, Pomodoro, aluda, Prometheus and
Grafana are not pinned. With `admin-tpm/` enabled, the admin console is
pinned to the Wyse too, because the TPM is there.
