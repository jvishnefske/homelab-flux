# Pomodoro timer — `timer.vishnefske.com`

A small Pomodoro timer that runs as part of the vishnefske.com edge stack.

- **Owner** (the `OWNER_EMAIL` account) signs in through **Keycloak** (the
  `vishnefske` realm on `auth.vishnefske.com`, OIDC) and controls the timer:
  start a focus or break block, pause/resume, reset, set a label ("what are you
  working on"), and adjust focus/break durations.
- **Anyone** can open `https://timer.vishnefske.com` and watch the live status
  — a ticking dial, the current phase, the label, and how many focus sessions
  have been completed today. No login required to watch.

It's a zero-dependency Node app (built-in `http` + `crypto` + global `fetch`),
runs straight off the stock `node:20-alpine` image with the source bind-mounted
(no image to build), and persists state to `pomodoro/data/state.json`.

```
pomodoro/
  app/server.js     the whole app (server + embedded HTML/CSS/JS)
  app/server.test.js  login/logout tests against a fake Keycloak and Dex
  data/             runtime state (state.json) — gitignored, persisted on the host
  README.md         this file
```

## One-time setup

There are three manual steps: create the Keycloak client, point a DNS record at
the server, and fill in `.env`. Then deploy.

### 1. Keycloak client

In the `vishnefske` realm (admin console at `https://auth.vishnefske.com`):

1. **Clients → Create client**
   - Client type: **OpenID Connect**; Client ID: `pomodoro`.
   - Client authentication: **On** (confidential client).
   - Standard flow: **On**. Direct access grants, implicit flow: **Off**.
2. **Valid redirect URIs** (must match exactly):
   ```
   https://timer.vishnefske.com/auth/callback
   ```
   Web origins: `https://timer.vishnefske.com`.
3. **Credentials** tab → copy the **Client secret**.
4. Make sure the owner user exists under **Users**, has the owner's email
   address set, and has **Email verified** on. The app only admits a login
   whose `email_verified` claim is true and whose email matches `OWNER_EMAIL`.

### 2. DNS

Add an `A` (and/or `AAAA`) record for the subdomain pointing at the **same
server IP** as `vishnefske.com`:

```
timer.vishnefske.com.   A   <your server's IPv4>
```

Traefik will obtain the TLS certificate automatically (Let's Encrypt TLS-ALPN)
on first request, the same way it does for the apex domain.

### 3. Fill in `.env`

On the server (or wherever you keep the real `.env`, which is gitignored), add:

```sh
POMODORO_OWNER_EMAIL=jvishnefske@gmail.com
POMODORO_OIDC_CLIENT_SECRET=<from step 1>
POMODORO_SESSION_SECRET=$(openssl rand -hex 32)
```

(See `../.env.example` for the full template.)

## Deploy

The service is part of the **edge profile**, so the normal push-to-deploy flow
brings it up:

```sh
git push prod main
```

The server's `post-receive` hook runs `docker compose up -d`, which creates the
`pomodoro` container alongside `traefik`/`apache`.

> **Updating the app code:** because the source is bind-mounted (not baked into
> an image), a plain `up -d` won't restart a running container when only
> `server.js` changed. After pushing a code change, recreate it once:
>
> ```sh
> docker compose up -d --force-recreate pomodoro
> # or simply: docker restart pomodoro
> ```

## Using it

- **Watch:** anyone opens <https://timer.vishnefske.com>.
- **Control:** open <https://timer.vishnefske.com/app> → "Owner sign in" →
  Keycloak login → you land on the control panel. Sessions last 30 days.
- Any other Keycloak user who signs in is shown a "not authorized" page and
  is not given control.
- **Sign out** is the "sign out" button on the control panel. It is a
  same-origin `POST /logout` (the app checks that `Origin` equals
  `PUBLIC_URL`); visiting `GET /logout` only redirects to `/` and does not sign
  out, so another site cannot log you out with a link or image.

### Login security

The login uses the authorization code flow with **PKCE (S256)**, a random
`state` and an OIDC `nonce`, all kept in a short-lived signed `oauth_state`
cookie that is cleared on every callback outcome. The ID token from the token
endpoint must have `iss` = the configured issuer (`OIDC_ISSUER`, or
`${KEYCLOAK_URL}/realms/${KEYCLOAK_REALM}`), `aud`
containing `OIDC_CLIENT_ID` (and `azp` equal to it when present; it may be
absent only when `aud` is exactly the client), an `exp` in
the future, the matching `nonce`, `email_verified: true` and the
`OWNER_EMAIL` address. Because `SameSite=Lax` still sends the session cookie from sibling
`*.vishnefske.com` subdomains (same site), `POST /api/timer` also requires
`Origin` = `PUBLIC_URL` and `Content-Type: application/json` (403 otherwise),
which a cross-origin form or `text/plain` request cannot satisfy. `/app` is
sent with `Content-Security-Policy: frame-ancestors 'none'` and
`X-Frame-Options: DENY`; the public status page stays embeddable.
Keycloak supports PKCE without extra client settings;
to require it, set the client's *Advanced → Proof Key for Code Exchange Code
Challenge Method* to `S256`.

## Dex or any OIDC provider

Set `OIDC_ISSUER` (trailing slash ignored) to sign in through any standard OIDC
provider instead of Keycloak, for example Dex:

```
OIDC_ISSUER=https://auth.vishnefske.com
```

The ID token's `iss` must equal this value exactly. The authorization and token
endpoints default to `${OIDC_ISSUER}/auth` and `${OIDC_ISSUER}/token` (Dex's
layout, no `/realms/...`); override them with `OIDC_AUTH_URL` / `OIDC_TOKEN_URL`
if your provider differs. Register the client with the redirect URI
`${PUBLIC_URL}/auth/callback`. Dex omits `azp` when there is a single audience;
that is accepted only when `aud` is exactly `OIDC_CLIENT_ID`. When `OIDC_ISSUER`
is unset, `KEYCLOAK_URL` / `KEYCLOAK_REALM` work exactly as before, and
`OIDC_ISSUER` wins if both are set.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `KEYCLOAK_URL` | `https://auth.vishnefske.com` | Public Keycloak base URL |
| `KEYCLOAK_REALM` | `vishnefske` | Realm to sign in against |
| `OIDC_ISSUER` | — | Generic OIDC issuer (e.g. Dex); when set it replaces the Keycloak URL/realm |
| `OIDC_AUTH_URL` | `${OIDC_ISSUER}/auth` | Authorization endpoint override |
| `OIDC_TOKEN_URL` | `${OIDC_ISSUER}/token` | Token endpoint override |
| `OIDC_CLIENT_ID` | `pomodoro` | OIDC client ID |
| `OIDC_CLIENT_SECRET` | — (required) | OIDC client secret |
| `OWNER_EMAIL` | `jvishnefske@gmail.com` | The only account allowed to control the timer |
| `PUBLIC_URL` | `http://localhost:8080` | Public origin; the callback is `${PUBLIC_URL}/auth/callback` |
| `SESSION_SECRET` | random per start | Signs session and state cookies |

## Local development

```sh
cd pomodoro/app
SESSION_SECRET=dev PUBLIC_URL=http://localhost:8080 PORT=8080 DATA_DIR=./_data \
  node server.js
# open http://localhost:8080  (status) and http://localhost:8080/app
```

Login needs a Keycloak client that allows the local callback. Add
`http://localhost:8080/auth/callback` as a valid redirect URI on a test client
(or on `pomodoro` temporarily), and pass its secret as `OIDC_CLIENT_SECRET`.
The public status page and the timer logic work without any credentials.

### Tests

From the repo root (Node 22, no dependencies; uses ports 19201 and 19210):

```sh
node --test pomodoro/app/*.test.js
```

The tests start the app in-process with a fake Keycloak and cover the PKCE and
nonce happy path, ID-token claim refusals, state-cookie clearing, logout,
the `/api/timer` Origin/Content-Type checks and the `/app` framing headers.

## Endpoints

| Method | Path             | Auth   | Purpose                              |
| ------ | ---------------- | ------ | ------------------------------------ |
| GET    | `/`              | public | Live status page                     |
| GET    | `/api/status`    | public | Current timer state (JSON)           |
| GET    | `/app`           | owner  | Control panel                        |
| POST   | `/api/timer`     | owner, same-origin JSON | `start`/`pause`/`resume`/`reset`/`label`/`durations` |
| GET    | `/login`         | —      | Start Keycloak login (OIDC)          |
| GET    | `/auth/callback` | —      | OIDC redirect target                 |
| POST   | `/logout`        | same origin | Clear session (`Origin` must equal `PUBLIC_URL`) |
| GET    | `/logout`        | —      | Redirects to `/`; does not sign out  |
| GET    | `/healthz`       | public | Liveness check                       |
