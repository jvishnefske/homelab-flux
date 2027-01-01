# Secrets (created out of band, never committed)

`ansible/cluster.yml` creates all of them from a private directory
(`secrets.env`, `nats-server.conf`, optional
`pond-connections.json`; default
`~/backup/vishnefske-server/k8s-secrets`, or set `SECRETS_DIR`) and is
idempotent, so it doubles as a drift check:

```
cd ansible
ansible-playbook cluster.yml --check --diff   # report what differs, change nothing
ansible-playbook cluster.yml                  # converge
```

It targets `~/.kube/homelab.yaml` unless `KUBECONFIG` is set, rolls the
Deployments that use a Secret it changed (`-e restart=false` to skip), checks
that the edge-ca Secrets (`pubsub-tls`, `pubsub-users`) exist. Values never reach the log
unless `-e show_secrets=true`. Needs `kubernetes.core` (ships with the
`ansible` package) and the `kubernetes` Python library
(`sudo apt install python3-kubernetes`).

| Secret | Namespace | Keys | Used by |
|---|---|---|---|
| `cluster-vars` | flux-system | `SITE_HOST`, `LETSENCRYPT_EMAIL`, `POMODORO_OWNER_EMAIL` | Flux `postBuild.substituteFrom` |
| `db-credentials` | vishnefske | `POSTGRES_USER/PASSWORD`, `{GITEA,GERRIT,POND}_DB_{NAME,USER,PASSWORD}` | postgres, pond (its database and role are made by the `pond-db` Job, not by postgres's `DATABASES`) |
| `dex-github` | vishnefske | `client-id`, `client-secret` of the owner's GitHub OAuth app; made **by hand** (`kubectl create secret generic`, [DEX.md](DEX.md)), never committed. Until it exists the dex pod waits (`CreateContainerConfigError`) | dex |
| `dex-clients` | vishnefske | one random client secret per Dex client (`admin`, `express`, `grafana`, `gerrit`, `pond`, `fbot-stream`, `pomodoro`); made in the cluster by the `dex-secrets` Job, only what is missing. Not from `secrets.env` | dex, and the apps' own Secrets below |
| `nats-config` | vishnefske | `nats-server.conf` | nats |
| `pomodoro` | vishnefske | `SESSION_SECRET` (from `secrets.env`; `OIDC_CLIENT_SECRET` is read directly from `dex-clients` key `pomodoro`) | pomodoro |
| `admin` | vishnefske | `SESSION_SECRET`, `SIGNER_TOKEN`, `METRICS_TOKEN` (random), `OIDC_CLIENT_SECRET` (Dex client `admin`); made in the cluster by the `admin-secrets` Job (and `OIDC_CLIENT_SECRET` synced from `dex-clients` on drift), not from `secrets.env`. `MW_PKI_PIN` (only with `admin-tpm/`) is piped from the Wyse by `just admin-tpm-pin` | admin |
| `grafana` | vishnefske | `GF_SECURITY_ADMIN_PASSWORD` (DB bootstrap, from `secrets.env`; `GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET` is read directly from `dex-clients` key `grafana`) | grafana |
| `prometheus-scrape` | vishnefske | `token` (same value as admin's `METRICS_TOKEN`); made by the `admin-secrets` Job | prometheus |
| `express` | vishnefske | `EQUUS_PKCS11_PIN`, `EQUUS_PKCS11_SO_PIN` (the SoftHSM token's PINs, random), `EQUUS_OIDC_CLIENT_SECRET` (Dex client `express`); made in the cluster by the `express-secrets` Job, which copies and syncs the client secret from `dex-clients` without changing the PINs. Not from `secrets.env` | equus-express |
| `fbot-stream` | vishnefske | `SESSION_SECRET` (random), `OIDC_CLIENT_SECRET` (Dex client `fbot-stream`); made in the cluster by the `fbot-stream-secrets` Job, which copies the client secret from `dex-clients`. Not from `secrets.env` | fbot-stream |
| `pond` | vishnefske | `OIDC_CLIENT_SECRET` (Dex client `pond`), `COOKIE_SECRET` (random, oauth2-proxy's cookie key); made in the cluster by the `pond-secrets` Job, which copies the client secret from `dex-clients`. Not from `secrets.env` | pond (its oauth2-proxy) |
| `pond-connections` | vishnefske | `pond-connections.json` (file in the secrets directory: each desktop's name, LAN address, port, VNC password; optional) | the `pond-db` Job ([POND.md](POND.md)) |
| `cloudflared` | vishnefske | `TUNNEL_TOKEN` (the Cloudflare Tunnel `pond`'s token, from `scripts/cloudflare-tunnel.sh --print-token`; secrets.env `CLOUDFLARE_TUNNEL_TOKEN`, made only when that key is there). Only with the opt-in `cloudflare-tunnel` component; after a rotation, `kubectl -n vishnefske rollout restart deploy/cloudflared` (the playbook doesn't restart it: the Deployment may not exist) | cloudflared ([CLOUDFLARE.md](CLOUDFLARE.md)) |
| `zenohd-tls` | vishnefske | `ca` (the mesh CA), `cert`, `key` (the router's); issued from the SoftHSM mesh CA (`scripts/zenoh-pki.sh server` in middleware), created with `kubectl create secret generic zenohd-tls --from-file=...`, never committed | mesh-zenohd ([MESH.md](MESH.md)) |
| `updates-zenoh` | vishnefske | `config.json5`, `dictionary`, `credentials`, `ROOT_KEY` (secrets.env `MW_UPDATES_ROOT_KEY`) | updates-zenohd, mw-updates |

## The updates channel (`updates-zenoh`)

Files in the secrets directory (see `updates.yaml`):

```
# One password per Zenoh user: the server, each publisher, each updater host.
pw() { head -c 24 /dev/urandom | base64 | tr -d '/+='; }
{ echo "mw-updates:$(pw)"; echo "release:$(pw)"; echo "pi-a:$(pw)"; } > updates-dictionary
grep '^mw-updates:' updates-dictionary > updates-server.cred
mw-updates router-config --server mw-updates --publishers release \
  --updaters pi-a --dictionary /etc/zenoh/auth/dictionary > updates-zenohd.json5
```

and in `secrets.env`, `MW_UPDATES_ROOT_KEY=<hex>` from
`mwctl key pub --pkcs11 mw-release` (the root's public key; the private half
stays in the TPM). Give each updater host its own line of the dictionary as
its credentials file, and the publisher (`mw-release`) its own. Adding a
user means regenerating both `updates-dictionary` and
`updates-zenohd.json5` (each updater has its own status rule).

## One-time setup after the first start

- **Dex**: create the GitHub OAuth app and the Secret `dex-github` by hand
  ([DEX.md](DEX.md), with the exact command). The `dex-secrets` Job makes
  `dex-clients`. Gitea is disabled; there is no login source to register.
- **Admin console**: nothing to do. The `admin-secrets` Job
  (`apps/vishnefske/admin-secrets.yaml`) takes the Dex client `admin`'s secret
  (console login, redirect `https://admin.<SITE_HOST>/auth/callback`) from
  `dex-clients`, and makes the Secrets `admin` and `prometheus-scrape`, only where they
  are missing. No value passes through a file. Rerun with `just admin-secrets`.
  With `admin-tpm/` (ADMIN-TPM.md), `just admin-tpm-pin` pipes the Wyse's
  token PIN into `admin`. The Wyse signer needs `SIGNER_TOKEN`
  (`vishnefske.com/admin/README.md`).
- **Pond** (Apache Guacamole, [POND.md](POND.md)): add `POND_DB_NAME`,
  `POND_DB_USER` and `POND_DB_PASSWORD` (`openssl rand -hex 32`) to
  `secrets.env`, and put `pond-connections.json` (from
  `pond/connections.example.json`) in the secrets directory; the
  playbook then reruns the `pond-db` Job (`just pond-db` shows its
  log). The Dex client `pond` (confidential, code flow with PKCE
  S256, redirect `https://pond.<SITE_HOST>/oauth2/callback`, password grant
  off) is in `dex.yaml`, and Secret `pond` comes from the `pond-secrets`
  Job (syncing `OIDC_CLIENT_SECRET` from `dex-clients`): nothing to create
  by hand, and `just pond-secrets` reruns it.
- **Pond through Cloudflare (optional)**: [CLOUDFLARE.md](CLOUDFLARE.md).
  The Cloudflare side is made by `scripts/cloudflare-access.sh` and
  `scripts/cloudflare-tunnel.sh` from an API token in the shell, never from a
  file in git. The tunnel token goes in `secrets.env` as
  `CLOUDFLARE_TUNNEL_TOKEN` (the playbook makes Secret `cloudflared`), or
  straight into the cluster with `--print-token | kubectl create secret`.
- **Grafana and Pomodoro → Dex login**: the clients `grafana` and `pomodoro`
  are static clients of Dex (redirects
  `https://grafana.<SITE_HOST>/login/generic_oauth` and
  `https://timer.<SITE_HOST>/auth/callback`). Their secrets come from
  `dex-clients`; `GRAFANA_ADMIN_PASSWORD` (break-glass, `openssl rand -hex 32`)
  still goes in `secrets.env`. The owner (`POMODORO_OWNER_EMAIL`) must be the
  primary **verified** e-mail of the GitHub account.
- **Signing in (passwordless)**: Dex has `enablePasswordDB: false`; the only
  connector is GitHub OAuth. There is no password form anywhere. Dex sends no
  groups or roles, so every app authorizes by the owner's verified e-mail
  (admin, Pomodoro, fbot-stream, Grafana's role mapping, oauth2-proxy's
  e-mail list, equus-express's policy). Any other GitHub user can finish
  Dex's login but is refused by each app. There is no break-glass password:
  if GitHub is unreachable, `kubectl` on the node is the way in
  (Grafana keeps its local `admin` break-glass login).
- **Keycloak is gone**: its realm, users, passkeys and groups were not
  migrated (a single owner user, nothing to export). The owner now signs in
  with GitHub; a passkey, if wanted, is registered on GitHub itself.
