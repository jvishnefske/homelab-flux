# Secrets (SOPS-encrypted in secrets/, or out of band)

Secrets can live in this repository encrypted with [SOPS](https://getsops.io/)
and [age](https://age-encryption.org/) under `secrets/`, or continue to be
applied out of band by `ansible/cluster.yml`. Switching a cluster to SOPS is
opt-in: until the age private key Secret `flux-system/sops-age` exists on the
cluster, Ansible keeps working unchanged.

## How it works

- `secrets/recipients.txt` lists the age public keys (`<label> <age public key>`).
  `just secrets-recipients` (`scripts/secrets.py sops-config`) generates
  `.sops.yaml` at the repository root from it.
- Encrypted Secrets live at `secrets/<namespace>/<name>.sops.yaml`, one `v1`
  `Secret` per file, with `data` and `stringData` encrypted under `.sops.yaml`'s
  creation rule. `secrets/flux-system/kustomization.yaml` and
  `secrets/vishnefske/kustomization.yaml` list the `*.sops.yaml` files in their
  directory (rewritten automatically by `scripts/secrets.py`).
- Two Flux Kustomizations in `clusters/homelab/secrets.yaml` apply them using
  `decryption.provider: sops` and the cluster private key in
  `flux-system/sops-age` (key `age.agekey`):
  - `secrets-flux-system` (`./secrets/flux-system`, holding `cluster-vars`)
  - `secrets` (`./secrets/vishnefske`, holding application Secrets)
  `clusters/homelab-edge/secrets.yaml` includes only `secrets-flux-system`
  because the single-node edge only needs `cluster-vars`.
- The cosign-signed OCI artifact published by `.github/workflows/publish.yml`
  carries only ciphertext; `scripts/secrets.py lint` runs in CI to reject any
  plaintext Secret outside `secrets/` or unencrypted values inside `secrets/`.
- Neither Kustomization has `dependsOn`, and nothing depends on them:
  - `cluster-vars` is a plain Secret in `flux-system`; the other Kustomizations'
    `postBuild.substituteFrom` simply retries every `retryInterval` until it
    exists, and a `dependsOn` on `secrets-*` would freeze `apps`/`infra` on a
    cluster that has not placed `sops-age` yet (keeping migration opt-in).
  - `secrets` (`vishnefske`) is separate from `secrets-flux-system` because the
    `vishnefske` namespace is created by `apps`, and kustomize-controller applies
    a Kustomization atomically: one combined Kustomization would deadlock
    (`cluster-vars` never applied -> `apps` cannot substitute -> `vishnefske`
    namespace never created).
  - Until `flux-system/sops-age` is placed, both Kustomizations show `Not Ready`
    (`sops-age not found`) while the rest of Flux reconciles normally.

## Bootstrap a new cluster

1. On a trusted machine, generate a cluster key and a recovery key:
   ```
   age-keygen -o cluster.agekey
   age-keygen -o recovery.agekey
   ```
   Print each public key with `age-keygen -y <keyfile>`, replace the
   placeholders in `secrets/recipients.txt`, and regenerate `.sops.yaml`:
   ```
   just secrets-recipients
   ```
2. Encrypt the Secrets from `SECRETS_DIR` (same source directory as Ansible,
   default `~/backup/vishnefske-server/k8s-secrets`):
   ```
   just secrets-encrypt
   ```
3. Optionally export the cluster-generated and hand-made Secrets from an
   existing cluster (`admin`, `prometheus-scrape`, `express`, `fbot-stream`,
   `pond`, `mesh-router-pin`, `google-oauth`, `pubsub-tls`, `pubsub-users`,
   `zenohd-tls`):
   ```
   just secrets-export-generated
   ```
   Job-generated Secrets keep "create only if missing", so a Flux-applied
   Secret wins (and overwrites via server-side apply if the Job ran first).
4. Verify everything decrypts cleanly, then open a PR:
   ```
   SOPS_AGE_KEY_FILE=cluster.agekey just secrets-check --decrypt
   ```
5. On the cluster node, place the cluster private key at `/persist/sops/age.key`
   (`root:root`, mode `0400`). The NixOS image creates `flux-system/sops-age`
   from that file before Flux reconciles (see the `nixos-x86-squashfs` PR).
   Manual fallback if bootstrapping without the NixOS unit:
   ```
   kubectl -n flux-system create secret generic sops-age \
     --from-file=age.agekey=/dev/stdin < cluster.agekey
   ```
   Sealing `/persist/sops/age.key` to the host TPM with `systemd-creds` is a
   planned follow-up and is not yet implemented.

## Rotate a value

- Either edit the encrypted file in place (with `SOPS_AGE_KEY_FILE` set):
  ```
  sops secrets/vishnefske/<name>.sops.yaml
  ```
- Or update the source in `SECRETS_DIR` and re-run `SOPS_AGE_KEY_FILE=cluster.agekey just secrets-encrypt`
  (setting `SOPS_AGE_KEY_FILE` leaves unchanged files byte-identical).
- After Flux reconciles the updated Secret, restart the Deployment(s) that read
  it (`kubectl -n vishnefske rollout restart deploy/<name>`) — Flux updates the
  Secret in place and does not restart pods.

## Add or remove a recipient

1. Edit `secrets/recipients.txt` and run `just secrets-recipients` to update
   `.sops.yaml`.
2. Re-wrap every file's data key for the new recipient list (requires a key
   that can already decrypt them, via `SOPS_AGE_KEY_FILE`):
   ```
   sops updatekeys -y secrets/*/*.sops.yaml
   ```
3. Removing a recipient prevents it from decrypting *future* edits, but does not
   revoke anything it could already decrypt from git/OCI history — rotate any
   secret values that the removed key had access to.

## Recovery copies

Keep the recovery key offline — either on a YubiKey via `age-plugin-yubikey`
(put its `age1yubikey1...` recipient in `secrets/recipients.txt`) or printed on
paper and stored securely offline. The cluster private key should live only on
the node's `/persist/sops/age.key` and on the trusted machine used for
maintenance.

## What Ansible still does

Until you place `flux-system/sops-age` and switch a cluster to SOPS,
`ansible/cluster.yml` continues to work unchanged:

```
cd ansible
ansible-playbook cluster.yml --check --diff   # report what differs, change nothing
ansible-playbook cluster.yml                  # converge
```

It targets `~/.kube/homelab.yaml` unless `KUBECONFIG` is set, rolls the
Deployments that use a Secret it changed (`-e restart=false` to skip), checks
that the edge-ca Secrets (`pubsub-tls`, `pubsub-users`) exist, and registers
Gitea's Keycloak login source if it is missing. Values never reach the log
unless `-e show_secrets=true`. Needs `kubernetes.core` (ships with the
`ansible` package) and the `kubernetes` Python library
(`sudo apt install python3-kubernetes`).

After switching to SOPS, the only remaining Ansible step is the one-time Gitea
Keycloak login source (`ansible-playbook cluster.yml -e restart=false`); its
Secret tasks become redundant, and Flux would revert any drift between Ansible
and `secrets/`.

**Caveat on Keycloak client secrets**: exported Secrets that hold Keycloak
client secrets (`admin`, `express`, `fbot-stream`, `pond`) only match a fresh
cluster if Keycloak's realm and clients are restored too (`keycloak-realm`). If
Keycloak starts from a fresh realm without those clients, delete those Secrets
(and remove their `*.sops.yaml` files or update them) and rerun the
corresponding `*-secrets` Jobs so they create matching clients and Secrets.

## Secret reference

| Secret | Namespace | Keys | Used by |
|---|---|---|---|
| `cluster-vars` | flux-system | `SITE_HOST`, `LETSENCRYPT_EMAIL`, `POMODORO_OWNER_EMAIL` | Flux `postBuild.substituteFrom` |
| `db-credentials` | vishnefske | `POSTGRES_USER/PASSWORD`, `{KEYCLOAK,GITEA,GERRIT,POND}_DB_{NAME,USER,PASSWORD}` | postgres, keycloak, gitea, pond (its database and role are made by the `pond-db` Job, not by postgres's `DATABASES`) |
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
| `fbot-stream` | vishnefske | `SESSION_SECRET` (random), `OIDC_CLIENT_SECRET` (Keycloak client `fbot-stream`); made in the cluster by the `fbot-stream-secrets` Job, which also makes the client. Not from `secrets.env` | fbot-stream |
| `pond` | vishnefske | `OIDC_CLIENT_SECRET` (Keycloak client `pond`), `COOKIE_SECRET` (random, oauth2-proxy's cookie key); made in the cluster by the `pond-secrets` Job, which also makes the client and its role `pond:owner` on the owner. Not from `secrets.env` | pond (its oauth2-proxy) |
| `pond-connections` | vishnefske | `pond-connections.json` (file in the secrets directory: each desktop's name, LAN address, port, VNC password; optional) | the `pond-db` Job ([POND.md](POND.md)) |
| `cloudflared` | vishnefske | `TUNNEL_TOKEN` (the Cloudflare Tunnel `pond`'s token, from `scripts/cloudflare-tunnel.sh --print-token`; secrets.env `CLOUDFLARE_TUNNEL_TOKEN`, made only when that key is there). Only with the opt-in `cloudflare-tunnel` component; after a rotation, `kubectl -n vishnefske rollout restart deploy/cloudflared` (the playbook doesn't restart it: the Deployment may not exist) | cloudflared ([CLOUDFLARE.md](CLOUDFLARE.md)) |
| `zenohd-tls` | vishnefske | `ca` (the mesh CA), `cert`, `key` (the router's); issued from the SoftHSM mesh CA (`scripts/zenoh-pki.sh server` in middleware), created with `kubectl create secret generic zenohd-tls --from-file=...` (or exported and SOPS-encrypted via `just secrets-export-generated`) | mesh-zenohd ([MESH.md](MESH.md)) |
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
- **Pond** (Apache Guacamole, [POND.md](POND.md)): add `POND_DB_NAME`,
  `POND_DB_USER` and `POND_DB_PASSWORD` (`openssl rand -hex 32`) to
  `secrets.env`, and put `pond-connections.json` (from
  `pond/connections.example.json`) in the secrets directory; the
  playbook then reruns the `pond-db` Job (`just pond-db` shows its
  log). The Keycloak client `pond` (confidential, code flow with PKCE
  S256, redirect `https://pond.<SITE_HOST>/oauth2/callback`, password grant
  off), its client role `pond:owner` on the owner and nobody else, and
  Secret `pond` come from the `pond-secrets` Job: nothing to create
  by hand, and `just pond-secrets` reruns it.
- **Pond through Cloudflare (optional)**: [CLOUDFLARE.md](CLOUDFLARE.md).
  The Cloudflare side is made by `scripts/cloudflare-access.sh` and
  `scripts/cloudflare-tunnel.sh` from an API token in the shell, never from a
  file in git. The tunnel token goes in `secrets.env` as
  `CLOUDFLARE_TUNNEL_TOKEN` (the playbook makes Secret `cloudflared`), or
  straight into the cluster with `--print-token | kubectl create secret`.
- **Grafana → Keycloak login**: create a confidential client `grafana` in the
  `vishnefske` realm with redirect `https://grafana.<SITE_HOST>/login/generic_oauth`;
  its secret goes in `secrets.env` as `OIDC_GRAFANA_SECRET`, with
  `GRAFANA_ADMIN_PASSWORD` (`openssl rand -hex 32`).
- **Pomodoro → Keycloak login**: create a confidential client `pomodoro` in the
  `vishnefske` realm with redirect URI `https://timer.<SITE_HOST>/auth/callback`.
  Put its secret in `secrets.env` as `OIDC_POMODORO_SECRET`. The owner user
  (`POMODORO_OWNER_EMAIL`) needs a verified email address in Keycloak.
- **Keycloak realm settings and Google sign-in**: the `keycloak-config` Job
  (`apps/vishnefske/keycloak-config.yaml`) makes the realm passwordless (see
  **Signing in** below) and, when Secret `google-oauth` exists, makes the
  identity provider `google`: every app behind Keycloak gets a Google button,
  for users that already exist. A Google account with no matching local user
  is refused, not created. Make the Secret with
  `just google-oauth`: it pipes the client id and secret out of `~/.env`
  (or the file you name) into the cluster, writes no file and prints no
  value. In Google Cloud Console the OAuth client needs the authorized
  redirect URI `https://auth.<SITE_HOST>/realms/vishnefske/broker/google/endpoint`.
  A rotated secret is applied by running `just google-oauth` again.
  The same Job also gives every client in the realm the `email` and `profile`
  scopes (the realm import left them out, so each app's
  `scope=openid email profile` came back as `invalid_scope`), requires PKCE
  S256 on client `admin`, turns the OAuth password grant off on every client,
  keeps the owner in the group `express-admins`, and prints whether the
  owner's account is ready to sign in. Its log is the place to look when a
  login fails: `just keycloak-config` reruns it.
- **Signing in (passwordless)**: the `vishnefske` realm has no password form
  anywhere. A **passkey** (WebAuthn passwordless: Face ID, Touch ID, or a
  security key) is the login, and **Google** is the backup and the way in for
  the first sign-in. The login page asks for an identifier and offers the
  passkey and a Google button; there is no password field, no "forgot
  password" link and no registration link, and the OAuth password grant is
  off on every client.
  - **Bootstrapping an account** (how the owner gets in the first time, and
    how any new user does): the user must already exist in the realm with a
    **verified email** that matches their Google address, and no password.
    They open an app, choose **Sign in with Google**, and Keycloak links the
    Google account to the existing local user by email. The owner is then
    asked to **register a passkey** straight away, because the Job sets the
    `webauthn-register-passwordless` required action on the owner while the
    owner has no passkey. After that, the passkey is the login and Google
    stays as the backup.
  - A user who has no passkey yet and types their identifier gets a dead end
    — Keycloak's plain **"Access denied"** — never a password prompt. That is
    deliberate twice over: offering passkey *registration* from the login page
    would let anyone who knows a username enrol their own passkey on that
    account, and a message explaining the refusal would tell an
    unauthenticated visitor that the identifier is a real account and how it
    signs in. So the page says nothing useful. **If you hit this, you have no
    passkey yet: use Sign in with Google.**
  - **Brute-force detection is on**, with temporary lockouts only. Ten
    failures, or two in quick succession, lock the account for a minute,
    growing a minute at a time to a fifteen-minute cap, and it always expires
    by itself. A locked account can still sign in with Google and register a
    passkey — the lockout guards this realm's own authentication, not the
    broker path — so being locked out never closes the way back in.
  - Any user who has a passkey or a Google identity has their `password`
    credential deleted by the Job. A user with neither keeps what they have,
    because removing it would leave them no way in; the Job logs that instead.
  - **Break glass**: the **master** realm is untouched and still has its
    bootstrap admin and password (Secret `keycloak`,
    `KC_BOOTSTRAP_ADMIN_USERNAME/PASSWORD`). Sign in to
    `https://auth.<SITE_HOST>/admin/` as that admin to reset a user in the
    `vishnefske` realm: delete a stale passkey credential, re-add the
    `webauthn-register-passwordless` required action, or re-link Google. That
    is the way back in if every passkey is lost.
- **Keycloak users**: the realm is imported without users, and self-registration
  is off, so create them in the admin console: **Users > Add user**, with the
  email set and **Email verified** on, and **no password**. The admin console
  admits only the owner email (`POMODORO_OWNER_EMAIL`), and it must be
  verified. The first account to log in to Gerrit becomes its administrator.

  **Set the username to the same address as the email, or to something that
  is not an email address at all.** Keycloak's broker matches a Google login
  against local *usernames* as well as emails (the realm allows signing in
  with an email, so it tries the Google address as a username too), and on a
  username match it links without comparing the email. A user whose username
  is an address they do not own — say username `someone@gmail.com` with
  verified email `someone@example.com` — could therefore be signed into by
  whoever owns that Google address. Username equal to the verified email makes
  the two checks the same check.
  The `keycloak-config` Job's log says in one line whether that account is
  usable (`owner readiness: ...`): enabled, email verified, and whether it
  has a passkey or a federated identity to bootstrap one with.
