# Dex: sign-in for everything on the site

Dex (`auth.<SITE_HOST>`, `dex.yaml`) replaced Keycloak. It is the one OIDC
provider; its only connector is **GitHub OAuth**. There is no password
database (`enablePasswordDB: false`) and no password login anywhere: you sign
in to GitHub (passkey, security key, device prompt) and GitHub vouches for you.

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
| gerrit | **not migrated**: the Gerrit image only knows Keycloak's provider. Wyse only |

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
Job; each app's Secret Job copies its own.

## What you lose with Keycloak

Its realm, users, groups and passkeys. Nothing to export: there was one owner
user. Your GitHub account replaces it. Also gone: the Keycloak `mwctl` device
flow client (now a public Dex client `mwctl`), Keycloak groups and roles
(`express-admins`, `pond:owner`), and Gerrit's login until its image gains a
generic OIDC provider. The Keycloak and Gitea databases stay in PostgreSQL,
unused.

## Gitea

Disabled: `gitea.yaml` is still here but not in `kustomization.yaml`. Add it
back to re-enable. Its data volume is not deleted by Flux if it was pruned
earlier only on the Wyse; check `kubectl get pvc` before assuming. The Gitea
login source needs a Dex client and a connector setup that does not exist yet.

## Not verified

Everything here was checked by rendering and schema validation only. No Dex
instance was started, no GitHub login was tried, and enrolment
(`POST /api/enroll` through Dex token introspection) is untested.
