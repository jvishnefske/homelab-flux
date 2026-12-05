# Secrets (created out of band, never committed)

`ansible/cluster.yml` creates all of them from a private directory
(`secrets.env`, `nats-server.conf`, optional `vishnefske-realm.json`; default
`~/backup/vishnefske-server/k8s-secrets`, or set `SECRETS_DIR`) and is
idempotent, so it doubles as a drift check:

```
cd ansible
ansible-playbook cluster.yml --check --diff   # report what differs, change nothing
ansible-playbook cluster.yml                  # converge
```

It targets `~/.kube/homelab.yaml` unless `KUBECONFIG` is set, rolls the
Deployments that use a Secret it changed (`-e restart=false` to skip), checks
that the edge-ca Secrets (`pubsub-tls`, `pubsub-users`) exist, registers
Gitea's Keycloak login source if it's missing. Values never reach the log
unless `-e show_secrets=true`. Needs `kubernetes.core` (ships with the
`ansible` package) and the `kubernetes` Python library
(`sudo apt install python3-kubernetes`).

| Secret | Namespace | Keys | Used by |
|---|---|---|---|
| `cluster-vars` | flux-system | `SITE_HOST`, `LETSENCRYPT_EMAIL`, `POMODORO_OWNER_EMAIL` | Flux `postBuild.substituteFrom` |
| `db-credentials` | vishnefske | `POSTGRES_USER/PASSWORD`, `{KEYCLOAK,GITEA,GERRIT}_DB_{NAME,USER,PASSWORD}` | postgres, keycloak, gitea |
| `keycloak` | vishnefske | `KC_BOOTSTRAP_ADMIN_USERNAME/PASSWORD` | keycloak (temporary admin on first start) |
| `keycloak-realm` | vishnefske | `vishnefske-realm.json` | keycloak, imported if the realm is missing |
| `gitea` | vishnefske | `GITEA__security__SECRET_KEY`, `GITEA__security__INTERNAL_TOKEN`, `GITEA__oauth2__JWT_SECRET` | gitea |
| `gerrit` | vishnefske | `OAUTH_CLIENT_SECRET` (Keycloak client `gerrit`) | gerrit |
| `nats-config` | vishnefske | `nats-server.conf` | nats |
| `pomodoro` | vishnefske | `SESSION_SECRET`, `OIDC_CLIENT_SECRET` (Keycloak client `pomodoro`) | pomodoro |
| `admin` | vishnefske | `SESSION_SECRET`, `SIGNER_TOKEN`, `METRICS_TOKEN` (random), `OIDC_CLIENT_SECRET` (Keycloak client `admin`); made in the cluster by the `admin-secrets` Job, not from `secrets.env`. `MW_PKI_PIN` (only with `admin-tpm/`) is piped from the Wyse by `just admin-tpm-pin` | admin |
| `grafana` | vishnefske | `GF_SECURITY_ADMIN_PASSWORD` (break-glass), `GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET` (Keycloak client `grafana`) | grafana |
| `prometheus-scrape` | vishnefske | `token` (same value as admin's `METRICS_TOKEN`); made by the `admin-secrets` Job | prometheus |
| `express` | vishnefske | `EQUUS_PKCS11_PIN`, `EQUUS_PKCS11_SO_PIN` (the SoftHSM token's PINs, random), `EQUUS_OIDC_CLIENT_SECRET` (Keycloak client `express`); made in the cluster by the `express-secrets` Job, which also makes the client and the `express-admins` group. Not from `secrets.env` | equus-express |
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

- **Gitea → Keycloak login**: done by the playbook (source named `keycloak`
  to match the realm's redirect URI `/user/oauth2/keycloak/callback`).
- **Admin console**: nothing to do. The `admin-secrets` Job
  (`apps/vishnefske/admin-secrets.yaml`) creates the Keycloak clients `admin`
  (console login, redirect `https://admin.<SITE_HOST>/auth/callback`) and
  `mwctl` (device flow, audience `admin`, for `mwctl auth login` and board
  enrolment), and the Secrets `admin` and `prometheus-scrape`, only where they
  are missing. No value passes through a file. Rerun with `just admin-secrets`.
  With `admin-tpm/` (ADMIN-TPM.md), `just admin-tpm-pin` pipes the Wyse's
  token PIN into `admin`. The Wyse signer needs `SIGNER_TOKEN`
  (`vishnefske.com/admin/README.md`).
- **Grafana → Keycloak login**: create a confidential client `grafana` in the
  `vishnefske` realm with redirect `https://grafana.<SITE_HOST>/login/generic_oauth`;
  its secret goes in `secrets.env` as `OIDC_GRAFANA_SECRET`, with
  `GRAFANA_ADMIN_PASSWORD` (`openssl rand -hex 32`).
- **Pomodoro → Keycloak login**: create a confidential client `pomodoro` in the
  `vishnefske` realm with redirect URI `https://timer.<SITE_HOST>/auth/callback`.
  Put its secret in `secrets.env` as `OIDC_POMODORO_SECRET`. The owner user
  (`POMODORO_OWNER_EMAIL`) needs a verified email address in Keycloak.
- **Keycloak realm settings and Google sign-in**: the `keycloak-config` Job
  (`apps/vishnefske/keycloak-config.yaml`) turns self-registration off and,
  when Secret `google-oauth` exists, makes the identity provider `google`
  (every app behind Keycloak gets a Google button, for users that already
  exist: a Google account with no matching local user is refused, not
  created, and the first Google sign-in asks for that user's local password
  once, to link the two). Make the Secret with
  `just google-oauth`: it pipes the client id and secret out of `~/.env`
  (or the file you name) into the cluster, writes no file and prints no
  value. In Google Cloud Console the OAuth client needs the authorized
  redirect URI `https://auth.<SITE_HOST>/realms/vishnefske/broker/google/endpoint`.
  A rotated secret is applied by running `just google-oauth` again.
  The same Job also gives every client in the realm the `email` and `profile`
  scopes (the realm import left them out, so each app's
  `scope=openid email profile` came back as `invalid_scope`), requires PKCE
  S256 on client `admin`, keeps the owner in the group `express-admins`, and
  prints whether the owner's account is ready to sign in. Its log is the
  place to look when a login fails: `just keycloak-config` reruns it.
- **Keycloak users**: the realm is imported without users, and self-registration
  is off, so create them in the admin console. The admin console admits only
  the owner email (`POMODORO_OWNER_EMAIL`), and it must be verified. The first account to log in to Gerrit becomes its administrator.
  The `keycloak-config` Job's log says in one line whether that account is
  usable (`owner readiness: ...`): enabled, email verified, a password set,
  no required action pending. It only reports; it never changes the user.
