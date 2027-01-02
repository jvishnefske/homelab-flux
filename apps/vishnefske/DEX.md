# Dex: sign-in for everything on the site

Dex (`auth.<SITE_HOST>`, `dex.yaml`) is the site's one OIDC provider (it
replaced Keycloak, which is deleted: see the end of this file). Its only
connector is **GitHub OAuth**. There is no password database
(`enablePasswordDB: false`) and no password login anywhere: you sign in to
GitHub (passkey, security key, device prompt) and GitHub vouches for you.

Storage is SQLite on the 100Mi volume `dex-data`. It runs on the edge node
(apu2) next to the admin console, and the edge build includes both
(`overlays/edge/allowed-objects.txt`).

## Who may sign in

Dex lets any GitHub account authenticate; it has no allow-list and, with no org
configured, sends no `groups` claim. So each app authorizes **the owner's
verified e-mail** itself (`POMODORO_OWNER_EMAIL` in cluster-vars). Your GitHub
account's **primary, verified** e-mail must equal it.

| Client | Where the owner-only rule lives |
| --- | --- |
| admin, pomodoro, fbot-stream | the app: `OWNER_EMAIL` and `email_verified` |
| grafana | `ROLE_ATTRIBUTE_PATH` + `ROLE_ATTRIBUTE_STRICT`: anyone else is refused |
| pond | oauth2-proxy's e-mail file (`pond-owner`) |
| express | policy grant `email:<owner>` (was group `express-admins`); others get `public/**` subscribe only |
| gerrit | the oauth plugin's `dex` provider (`DEX_URL`); first account to log in is administrator. Wyse only. The plugin asks for `/dex/auth` and `/dex/token`, which `gerrit.yaml`'s IngressRoute `gerrit-dex` maps onto Dex's `/auth` and `/token` |

## Your steps (once)

1. GitHub: Settings, Developer settings, OAuth Apps, New OAuth App.
   Homepage `https://auth.vishnefske.com`, callback
   `https://auth.vishnefske.com/callback`. Note the client id; generate a
   client secret.
2. Create the Secret on the cluster (never put the values in git; read the
   secret with `read -rs` so it stays out of your shell history):

   ```sh
   read -rs GH_SECRET   # paste the client secret, Enter
   kubectl -n vishnefske create secret generic dex-github \
     --from-literal=client-id=<the client id> \
     --from-literal=client-secret="$GH_SECRET"
   unset GH_SECRET
   ```
3. Until it exists the `dex` pod waits in `CreateContainerConfigError` (no
   crash loop, no memory). Once it exists the pod starts by itself within a
   minute or so; if not, `kubectl -n vishnefske rollout restart deploy/dex`.
4. cert-manager issues `dex-tls` and `admin-tls` over HTTP-01 like site and
   aluda. Open `https://admin.vishnefske.com`: it redirects to Dex, then GitHub.

The client secrets (`dex-clients`) are made in the cluster by the `dex-secrets`
Job; `pomodoro`, `grafana`, and `gerrit` read their key directly from
`dex-clients`, and `admin-secrets`, `express-secrets`, `fbot-stream-secrets`,
and `pond-secrets` copy and sync their client secret from `dex-clients` without
touching their other keys (PINs, session/cookie/signer/metrics secrets).

### Full cluster (Wyse) cutover

When the full cluster reconciles after migrating from Keycloak to Dex:

1. Create `Secret/dex-github` as above (if not already present on that cluster).
2. `pomodoro` and `gerrit` need nothing: their manifests pin the published,
   Dex-only GHCR images by digest and the node pulls them. For the rest, run
   `scripts/deploy-site.sh` in the NixOS repo to build/preload Dex-capable
   `vishnefske/{admin,postgres}` images on the Wyse and bump
   `apps/vishnefske/kustomization.yaml` (`images:`). That script must not be
   handed `vishnefske/pomodoro` or `vishnefske/gerrit` any more (it stops on
   a name `images:` does not list): the NixOS config's `services.k3s.images`
   for the Wyse leaves those two out.
3. Once `dex-secrets` and the app secret Jobs (`admin-secrets`,
   `express-secrets`, `fbot-stream-secrets`, `pond-secrets`) finish patching
   existing Secrets with the new `dex-clients` values, restart those
   Deployments (`kubectl -n vishnefske rollout restart deploy/admin deploy/express deploy/fbot-stream deploy/pond`)
   so pods pick up the synced client secrets.


## Gitea

Disabled: `gitea.yaml` (Deployment, Service and Ingress) stays in the tree but
is omitted from `kustomization.yaml`, so Flux prunes the workload and its
`git2.${SITE_HOST}` route on the full cluster (the edge never ran it).
`gitea-pvc.yaml` stays in `kustomization.yaml` with
`kustomize.toolkit.fluxcd.io/prune: disabled` so Flux does not delete the
`gitea-data` PVC and its `local-path` volume when reconciling; the `gitea`
database in PostgreSQL (`postgres-data`) is likewise preserved. Out-of-band
items left untouched until the owner removes them: the `git2.${SITE_HOST}` DNS
record (Traefik answers 404 without the Ingress) and any pre-existing `gitea`
or `gitea-tls` Secrets on the full cluster. To re-enable Gitea, add
`gitea.yaml` back to `kustomization.yaml`, add a Dex client and secret, and
configure its OAuth login source.

## mwctl

`mwctl auth login` uses the device grant of the public client `mwctl`. For
`mwctl enroll` the access token must be meant for admin, so set
`MW_AUTH_ISSUER=https://auth.vishnefske.com` and `MW_AUTH_AUDIENCE=admin`
(middleware main has `MW_AUTH_AUDIENCE`): mwctl then asks for the scope
`audience:server:client_id:admin`, which Dex grants because `admin` lists
`mwctl` in `trustedPeers`. Without it the token's `aud` is only `mwctl` and
admin refuses to enrol.

## Tested, and what is not

`apps/vishnefske/dex-test.py` (`just dex-test`, CI job `dex`) runs this
ConfigMap's config on the Dex binary from the pinned v2.46.1 image, with the
GitHub connector replaced by Dex's mockCallback connector. It checks:

- Dex starts; the Deployment's readiness and liveness probes answer 200. They
  use the telemetry listener (:5558): the web listener answers
  `/healthz/ready` and `/healthz/live` with 404.
- No password grant, no password database.
- Every confidential client completes the code flow with PKCE to its
  registered redirect URI, and a wrong client secret is refused.
- The device grant completes. It needs `/device/callback` among `mwctl`'s
  redirect URIs: without it Dex answers "Unregistered redirect_uri".
- With `audience:server:client_id:admin` the access token has
  `aud: [admin, mwctl]`, and Dex's introspection (`POST /token/introspect`,
  `email`, `email_verified`, `azp` under `ext`) passes admin's enrolment
  check; without the audience it is refused.
- The fbot-stream proxy (`fbot-stream/proxy.py`, the real script) finds Dex
  through its discovery document, logs the owner in through it, and refuses
  a login that is not the owner's.
- pomodoro, started from the image `pomodoro.yaml` pins with the
  Deployment's env, logs the owner in through Dex and opens `/app`; with
  another `OWNER_EMAIL` the same login is refused (403, no session).
- Gerrit, started from the image `gerrit.yaml` pins with the Deployment's
  env, completes a login through Dex and creates the account with Dex's
  e-mail. Dex answers 404 under `/dex`, so this goes through a stand-in for
  `gerrit.yaml`'s IngressRoute and Middleware that is built from those two
  objects (same paths, same prefix stripped), and the test fails if the
  plugin asks for a `/dex/...` path the route does not match.

Dex's introspection endpoint does not authenticate the caller (a wrong
client secret still gets an answer). Admin only reads it, so this exposes
nothing admin relies on, but any holder of a token can introspect it.

Not tested here: the real GitHub login, certificate issuance, Traefik itself
applying the `gerrit-dex` route (the test applies what the objects say), and
the apps against Dex on the cluster. Gerrit needs `name` and `email` in the
id_token; Dex's GitHub connector sends the profile name, or the login when
the profile has none.

## Keycloak: deleted (migration notes)

Keycloak was removed from this repository entirely (its manifests, the
`keycloak-config` Job, its image, the `keycloak` entry in postgres's
`DATABASES` and in `db-credentials`). Its realm, users, groups and passkeys
were not migrated: there was one owner user, and the GitHub account replaces
it. Also gone: its `mwctl` device flow client (now the public Dex client
`mwctl`) and its groups and roles (`express-admins`, `pond:owner`).

Merging that deletes, through Flux's prune, what Flux applied: the `keycloak`
Deployment, Service and Ingress, and the `keycloak-config` Job, ConfigMap,
ServiceAccount, Role and RoleBinding. Keycloak ran only on the Wyse (the full
cluster); the edge never had it. Flux does **not** delete what it never
applied. Left for the owner to delete by hand on the Wyse, once sure:

- Secrets `keycloak` (bootstrap admin) and `keycloak-realm` (the realm
  import), which the ansible playbook made, and `google-oauth` (Keycloak's
  Google login), which `just google-oauth` made;
- Secret `keycloak-tls` (cert-manager does not delete a certificate's Secret
  when the Ingress goes);
- the `keycloak` database and role in PostgreSQL (`postgres-data`); postgres's
  entrypoint creates databases but never drops one;
- `KEYCLOAK_DB_*`, `KC_BOOTSTRAP_ADMIN_*` in `ansible/secrets.env` and
  `vishnefske-realm.json` in the secrets dir: the playbook no longer reads
  them.

