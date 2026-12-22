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
| gerrit | the oauth plugin's `dex` provider (`DEX_URL`); first account to log in is administrator. Needs the image from vishnefske.com PR #11. Wyse only |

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
(`express-admins`, `pond:owner`). The Keycloak and Gitea databases stay in PostgreSQL,
unused.

## Gitea

Disabled: `gitea.yaml` is still here but not in `kustomization.yaml`. Add it
back to re-enable. Its data volume is not deleted by Flux if it was pruned
earlier only on the Wyse; check `kubectl get pvc` before assuming. The Gitea
login source needs a Dex client and a connector setup that does not exist yet.

## Not verified

Rendering and schema validation only for the manifests. The enrolment path was
exercised against a local Dex 2.45.1 (mockCallback connector, no GitHub):

- Introspection is `POST /token/introspect` (no `/protocol/openid-connect`) and
  needs no client authentication.
- `email`, `email_verified` and `azp` come back under `ext`, not at the top.
  The admin app flattens them (vishnefske.com#9).
- The access token's `aud` is only `["mwctl"]` unless the client asks for
  `audience:server:client_id:admin` and `admin` lists `mwctl` in `trustedPeers`
  (set above). mwctl must send that scope (middleware change).

Still untested: the real GitHub login, the device grant, and the deployed
v2.46.1 image (the check ran on 2.45.1).
