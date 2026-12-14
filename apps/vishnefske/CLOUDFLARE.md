# Pond through Cloudflare (optional): Tunnel + Access

Pond (`pond.<SITE_HOST>`, [POND.md](POND.md)) is **Apache Guacamole**
under a plainer name. This option puts Cloudflare in front of it:

- **No inbound port for Pond.** An outbound tunnel (`cloudflared`, in the
  cluster) carries it. The router's 80/443 forward stays, for `auth.` and the
  other hosts, but Pond stops answering it from the internet.
- **A second login before Keycloak.** Cloudflare Access lets only the owner's
  e-mail through, with a one-time PIN mailed to it (or an identity provider
  the owner picks). It is not a password. Keycloak's passkey login, the
  `pond:owner` role and Guacamole's own checks all stay as they are.

It is **off by default.** Merging it changes nothing in the cluster. It
turns on when the owner adds the `cloudflare-tunnel` component, and turning
it off is the way back.

| File | What |
|---|---|
| `cloudflare-tunnel/kustomization.yaml` | the component: what it adds and patches |
| `cloudflare-tunnel/cloudflared.yaml` | Deployment `cloudflared`, NetworkPolicies `cloudflared` and `pond-from-cloudflared` |
| `cloudflare-tunnel/pond-lan-only.yaml` | Middleware `pond-lan-only`: Pond's Traefik routes become LAN-only |
| `scripts/cloudflare-access.sh` | Access: login method, policies, the Pond app and the ACME bypass app |
| `scripts/cloudflare-tunnel.sh` | the tunnel, its routes, the proxied DNS record; `--revert` |
| `scripts/cloudflare-test.sh` | offline tests of both scripts against a stub curl (run by `scripts/validate.sh`) |

## Design

```
phone (cell data)                                    LAN (hosts file, or home DNS)
   │ HTTPS pond.<SITE_HOST>                                │ HTTPS pond.<SITE_HOST> → 192.168.1.143
   ▼                                                       ▼
Cloudflare edge ── Access: owner's e-mail + one-time PIN   Traefik ── pond-lan-only (192.168.1.0/24)
   │  (TLS ends here)                                      │          + headers, rate limits
   │  tunnel, opened outbound by cloudflared (:7844)       │
   ▼                                                       │
cloudflared pod (Wyse) ── checks Cf-Access-Jwt-Assertion   │
   │  HTTP/1.1 (WebSocket upgrade)                         │
   ▼                                                       ▼
Service pond :80 ──▶ oauth2-proxy :4180 ── Keycloak login (auth.<SITE_HOST>, unchanged)
                          ▼
                     Guacamole 127.0.0.1:8080 ──▶ guacd ──VNC──▶ desktops

internet ──▶ router :443 ──▶ Traefik, Host pond.<SITE_HOST> ──▶ 403 (not the LAN)
```

### The tunnel's routes, and why the origin is the Service

A remotely-managed tunnel takes its routes from Cloudflare, not from a file
in the pod. `scripts/cloudflare-tunnel.sh` sets exactly these:

| # | Hostname, path | Service | Origin settings |
|---|---|---|---|
| 1 | `pond.<SITE_HOST>`, `^/\.well-known/acme-challenge/` | `http://traefik.kube-system.svc.cluster.local:80` | `httpHostHeader: pond.<SITE_HOST>` |
| 2 | `pond.<SITE_HOST>` | `http://pond.vishnefske.svc.cluster.local:80` | `access: {required: true, teamName: <team>, audTag: [<Pond app AUD>]}` |
| 3 | anything else | `http_status:404` | |

WARP routing stays off. The script compares and sets the whole tunnel
configuration, not just the routes, and stops if private-network routes are
attached to the tunnel: those would let enrolled WARP devices reach the
cluster through cloudflared without the Pond Access app.

Route 2 goes **straight to the `pond` Service** (oauth2-proxy), not through
Traefik with `originServerName` and a Host header. Why:

- **The LAN-only rule stays honest.** With the tunnel on, Traefik must refuse
  Pond to the internet, or the port forward would be a way around Access.
  Traefik only knows where a request came from by its TCP peer. Tunnel
  traffic through Traefik would arrive from the cloudflared pod (10.42.x), so
  the allow-list would have to admit the pod network. Whether port-forwarded
  traffic arrives with the real client address also depends on
  `externalTrafficPolicy: Local` holding. If it ever didn't, that traffic
  would show up as a pod address too, and the internet would be let in.
  Going straight to the Service, the allow-list is the LAN alone, and that
  failure mode breaks the LAN path (403) instead of opening Pond.
- **TLS and WebSocket stay simple.** cloudflared → oauth2-proxy is plain
  HTTP/1.1 inside the cluster. A WebSocket is an ordinary `Upgrade`, which
  cloudflared, oauth2-proxy (`proxy-websockets`, on by default) and Tomcat
  all handle. The tunnel doesn't depend on the `pond-tls` certificate being
  valid, or on SNI matching between cloudflared and Traefik. The browser's
  TLS ends at Cloudflare's edge, and edge → cloudflared is Cloudflare's own
  encrypted tunnel.
- **The cost:** Traefik's middlewares don't apply on the tunnel path. That
  means no HSTS/nosniff/frame-deny headers from `pond-headers` and no
  per-address rate limits. Access in front means no unauthenticated request
  reaches the cluster at all, which does more than the rate limits did. The
  missing headers are a residual (see [Residual risks](#residual-risks)).

oauth2-proxy already trusts `X-Forwarded-*` from 10.42.0.0/16, so it trusts
cloudflared's too. Guacamole's RemoteIpValve finds the phone's real address
in `X-Forwarded-For` (Cloudflare → cloudflared → oauth2-proxy), so its ban
extension sees the client, not the pod.

### The JWT check: cloudflared's own

Every request that comes through the tunnel must carry a valid
`Cf-Access-Jwt-Assertion`, or nothing reaches Pond. That is route 2's
`access.required`. **cloudflared** checks the JWT itself, in the process that
receives the tunnel's traffic, before it opens a connection to the origin
(`ingress/middleware/jwtvalidator.go` and `proxy/proxy.go` at the pinned
2026.12.0). The check covers:

- the signature, against `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`;
- the issuer and the expiry;
- the `aud`, which must be the Pond app's.

A missing token gets 403. A bad one is an error and is not forwarded. That
covers WebSocket upgrades too. cloudflared also normalises the path before
matching (`..`, `%2F`, `;`) so that the unprotected ACME route (1) can't be
used to reach the protected one.

No second verifier was written for Traefik's forward-auth. It would need the
tunnel's traffic to pass through Traefik, which brings back the pod-network
allow-list problem above. And a home-made HTTP/WebSocket proxy in front of
the front door is more code to trust than it removes. What stands in for it:

- with the component on, **Pond has no other way in from the internet**.
  `pond-lan-only` answers 403 to anything that isn't from 192.168.1.0/24.
- NetworkPolicy `pond` (Traefik) plus `pond-from-cloudflared` are the only
  ways to oauth2-proxy. `cloudflared` admits no connections at all.

### Why a component, not `replicas: 0`

A Deployment at `replicas: 0` would still ship the LAN-only Middleware and
the patched Ingresses, or leave them out and make "on" a two-place edit. The
component holds all four changes in one directory, and turning it on is one
word in `apps/vishnefske/kustomization.yaml`. `scripts/validate.sh` builds
the apps (and the edge) with the component on and checks that:

- it adds exactly `Deployment/cloudflared`, the two NetworkPolicies and the
  Middleware;
- its Ingress patches are `pond.yaml`'s middleware lists with
  `pond-lan-only` in front;
- nothing else changes;
- the edge (APU2) build is unaffected.

### `auth.<SITE_HOST>` (Keycloak) stays as it is

Today `auth.` resolves DNS-only to the home address and is reached through
the router's 443 forward, like `pond.` was. Nothing in this change moves it.
The phone on cell data follows Pond's redirect to `auth.` over that public
path, signs in with its passkey, and comes back to `pond.` through Cloudflare.
oauth2-proxy's own calls to Keycloak stay inside the cluster (CoreDNS answers
`*.<SITE_HOST>` with the APU2).

It is not put behind the tunnel:

- **Access in front of Keycloak** would put a Cloudflare login in front of
  every app's login, and in front of Google's redirect back to the broker
  endpoint.
- **Behind the tunnel without Access** would add nothing but Cloudflare
  reading every sign-in.

Keycloak's protections are untouched: the passwordless flows, brute-force
detection, the realm settings.

### WebSocket and long-lived streams

Guacamole draws the desktop over one WebSocket
(`/websocket-tunnel`; the app is served at `/`), and falls back to an HTTP
long-poll tunnel if a WebSocket can't be opened.

- **Cloudflare:** WebSockets are on by default for every plan
  (dashboard: *Network → WebSockets*). Check it's on.
- **Idle timeouts don't come into it.** The browser sends a ping on the
  tunnel every 500 ms (`PING_FREQUENCY` in Guacamole 1.6.0's `Tunnel.js`) and
  a `nop` keep-alive every 5 s (`Client.js`). A tunnel that receives nothing
  for 15 s is closed by Guacamole itself (`receiveTimeout`).
- **Edge restarts:** Cloudflare occasionally drops long-lived connections
  when it restarts an edge server. Guacamole shows "connection lost" and
  reconnects. The desktop session on the VNC server is unaffected.
- **HTTP/2 to the origin: off** (`http2Origin`, cloudflared's default, not
  set). oauth2-proxy speaks plain HTTP/1.1, and a WebSocket to the origin
  needs HTTP/1.1's `Upgrade`. Browser ↔ edge is HTTP/2 or 3 regardless.
- **No buffering in the way.** cloudflared streams responses (chunked
  encoding stays on). oauth2-proxy flushes the upgraded connection as it
  goes. The long-poll fallback works too, just slower.
- **Zone features to leave off for `pond.`:** Rocket Loader (rewrites
  `<script>` tags), and Bot Fight Mode / "Under Attack" challenges, which
  can't be answered by a WebSocket or an XHR. Caching of Guacamole's static
  JS/CSS is harmless: Access runs before the cache.
- **Origin defaults kept:** connect timeout 30 s, TCP keep-alive 30 s, idle
  pooled connections 90 s. None limits an open WebSocket.

### Certificates

`pond-tls` (Let's Encrypt, HTTP-01) is still needed for the LAN path. Once
`pond.` points at Cloudflare, Let's Encrypt's check arrives there too. So:

- Access has a second app, `pond.<SITE_HOST>/.well-known/acme-challenge`,
  with a **bypass** policy. A more specific path wins over the Pond app.
- The tunnel's route 1 sends that path to Traefik's plain-HTTP entrypoint
  with Host `pond.<SITE_HOST>`. There, only cert-manager's solver answers.
  Everything else is the usual redirect to HTTPS, which comes back through
  Access.
- `pond-lan-only` is not on the solver's route. cert-manager's own
  self-check stays inside the cluster.

The zone's SSL/TLS mode (Flexible/Full/Strict) doesn't apply to tunnel
hostnames. The edge certificate for `pond.` is Cloudflare's Universal SSL.

## Privacy: Cloudflare sees Pond

The edge terminates TLS. **Cloudflare sees everything that passes through
Pond, in the clear:**

- the desktop images;
- every key typed on the phone, including passwords typed into a remote
  desktop;
- the clipboard, if a connection allows it;
- the oauth2-proxy and Guacamole session tokens;
- the owner's e-mail address.

Keycloak sign-ins are not in it: `auth.` isn't proxied.

| | Port forward (today) | Cloudflare Tunnel + Access |
|---|---|---|
| Who can read the traffic | the owner's devices and the cluster; TLS end to end | also Cloudflare (a US company: its staff, its logs, legal requests) |
| What the internet can reach | Pond's oauth2-proxy (Keycloak login, rate-limited) at the home address | only Cloudflare's Access login; nothing at home for `pond.` |
| Gates before Guacamole | Keycloak passkey + `pond:owner` + owner e-mail | Access (e-mail PIN) **then** all of those |
| Home address | in DNS for `pond.` | hidden for `pond.`, still in DNS for `auth.` and the apex, so not secret |
| Works from the home Wi-Fi | only with a LAN DNS override (no hairpin NAT) | `pond.` yes; `auth.` still needs the override, or cell data |
| Depends on | home internet, router | the same, plus Cloudflare, plus the e-mail account that receives the PIN |

For one owner reaching their own desktops, this is a reasonable trade: an
unauthenticated stranger never reaches anything at home, in exchange for
trusting Cloudflare with the stream. If the stream itself must stay private
from third parties, keep the port-forward path (or use a VPN such as
WireGuard, which no one in the middle can read).

## The owner's steps, in order

Needs `bash` (4.4 or newer), `curl` and `jq` on the laptop. Nothing below
reads a file from git for a secret.

1. **Zero Trust organization.** In the Cloudflare dashboard, open *Zero
   Trust* once and pick a team name (free plan). The scripts read it, and
   they stop if there is none.

2. **API token.** *My Profile → API Tokens → Create Token → Custom*.
   Least privilege, for both scripts:

   | Scope | Permission | Level | Used by |
   |---|---|---|---|
   | Account (only this one) | Access: Apps and Policies | Edit | access (Read is enough for tunnel) |
   | Account | Access: Organizations, Identity Providers, and Groups | Edit | access, to create the One-time PIN login; Read once it exists, and for tunnel |
   | Account | Cloudflare Tunnel | Edit | tunnel (if listing the tunnel's private-network routes is refused, add Cloudflare One Networks: Read) |
   | Zone (only `<SITE_HOST>`) | DNS | Edit | tunnel |

   Give it a short TTL (a day), and optionally restrict it to the home IP.
   Delete it when done. Nothing in the cluster uses it.

3. **Environment**, in the shell only:

   ```
   read -rs CF_API_TOKEN && export CF_API_TOKEN   # paste; not echoed, not in history
   export CF_ACCOUNT_ID=<account id> CF_ZONE_ID=<zone id of SITE_HOST>
   export SITE_HOST=<the apex> OWNER_EMAIL=<the owner's address>
   # optional: export ACCESS_IDP_ID=<an identity provider already in Zero Trust>
   ```

4. **Access**, first a dry run, then for real:

   ```
   scripts/cloudflare-access.sh --dry-run   # reads only; prints each change and its JSON
   scripts/cloudflare-access.sh             # prints the Pond app's AUD tag at the end
   ```

5. **Tunnel, routes, DNS.** The real run switches `pond.` to the tunnel:
   until step 8 is live, Pond is unreachable from outside (Cloudflare shows
   error 1033); the LAN path keeps working.

   ```
   scripts/cloudflare-tunnel.sh --dry-run   # shows the A record it would replace
   scripts/cloudflare-tunnel.sh
   ```

   The proxied CNAME **replaces `pond.`'s DNS-only A record, and only that
   one**. The script prints the old value. `--revert` puts back a copy of
   `auth.`'s record.

6. **HTTPS only, on Cloudflare's side.** `pond.` is now answered by
   Cloudflare's edge, so Traefik's HTTP→HTTPS redirect and HSTS header no
   longer apply to it. In the dashboard, under *SSL/TLS → Edge Certificates*,
   turn on **Always Use HTTPS** and **HSTS** (max-age 6 months or more,
   without includeSubDomains or preload). Both act only on proxied names,
   and `pond.` is the only one, so nothing else changes. Without them, a
   first visit typed as `http://` on a hostile network could be served a
   fake Access PIN page. Let's Encrypt still works: it follows the redirect,
   and the ACME path is bypassed.

7. **The token Secret**, either into `secrets.env` for the playbook:

   ```
   echo "CLOUDFLARE_TUNNEL_TOKEN=$(scripts/cloudflare-tunnel.sh --print-token)" >> "$SECRETS_DIR/secrets.env"
   cd ansible && ansible-playbook cluster.yml --check --diff && ansible-playbook cluster.yml
   ```

   or straight into the cluster, with no file on disk:

   ```
   scripts/cloudflare-tunnel.sh --print-token |
     kubectl -n vishnefske create secret generic cloudflared --from-file=TUNNEL_TOKEN=/dev/stdin
   ```

8. **Turn the component on.** In `apps/vishnefske/kustomization.yaml`:

   ```yaml
   components: [admin-tpm, cloudflare-tunnel]
   ```

   Then open a PR as usual. After the merge Flux applies it:
   `kubectl -n vishnefske rollout status deploy/cloudflared`, and
   `kubectl -n vishnefske logs deploy/cloudflared` should show
   `Registered tunnel connection` (four of them).

9. **Test from cell data** (Wi-Fi off):
   - `https://pond.<SITE_HOST>/`: Cloudflare's Access page asks for the
     e-mail and mails a PIN, then Keycloak asks for the passkey, then Pond.
     Open a desktop and leave it a few minutes to see the WebSocket hold.
   - `curl -sI https://pond.<SITE_HOST>/ | grep -i location`: a redirect to
     `https://<team>.cloudflareaccess.com/...`, never Pond or Keycloak.
   - `curl -sk -o /dev/null -w '%{http_code}\n' --resolve pond.<SITE_HOST>:443:<home address> https://pond.<SITE_HOST>/`:
     **403**. The port forward no longer leads to Pond. Get the home address
     from `dig +short auth.<SITE_HOST>`. **This check must pass**. If it
     answers 302 instead, the router hands Traefik a LAN source address
     (SNAT), and Pond is open to the internet without Access. Switch back
     until that is fixed.
   - `curl -sI http://pond.<SITE_HOST>/`: a 301 to `https://`, and
     `curl -sI https://pond.<SITE_HOST>/ | grep -i strict-transport`: the
     HSTS header (step 6).
   - The home-screen icon: on iOS a home-screen web app keeps its own
     cookies, so it asks for the PIN once itself.
   - `kubectl -n vishnefske get certificate pond-tls` stays Ready. Renewal
     happens within 30 days of expiry; check after the first one that it
     renewed through the tunnel.

10. **LAN test** (bypasses Cloudflare; the owner's own LAN only). On a laptop
   on the home network, in `/etc/hosts`:

   ```
   192.168.1.143  pond.<SITE_HOST> auth.<SITE_HOST>
   ```

   `auth.` is in it because the router has no hairpin NAT. Open
   `https://pond.<SITE_HOST>/`: Keycloak, then Pond, with no Access step. From
   a machine outside 192.168.1.0/24 the same thing answers 403. Remove the
   lines afterwards.

## Switching back (the plain port-forward path)

1. Take `cloudflare-tunnel` out of `components:` and merge. Flux removes
   cloudflared, the two NetworkPolicies and the LAN-only Middleware, and
   Traefik answers `pond.` from the internet again.
2. `scripts/cloudflare-tunnel.sh --revert --dry-run`, then without
   `--dry-run`. `pond.` becomes a DNS-only copy of `auth.`'s record again.
   Needs only the DNS permission.
3. Optional: delete the tunnel `pond`, the two Access apps and their policies
   in the dashboard, and `kubectl -n vishnefske delete secret cloudflared`.
   Leaving them is harmless: no DNS name points at the tunnel, and Access
   only acts on proxied names.

Between steps 1 and 2 Pond is unreachable from outside; the LAN path works
throughout. To switch on again later, rerun steps 3 to 7 (idempotent; the
scripts say "unchanged" for what still exists).

## Residual risks

- **Cloudflare reads the stream** ([Privacy](#privacy-cloudflare-sees-pond)).
- **The PIN goes to an e-mail account.** Whoever reads that mailbox passes
  Access. If `OWNER_EMAIL` is the Google account that is also Keycloak's
  backup login, **one account opens both gates**. Use an identity provider
  with a different factor (`ACCESS_IDP_ID`, e.g. GitHub with a security key),
  or make sure that Google account has a security key.
- **The tunnel token is a key to Pond's traffic.** Anyone holding it can run
  a connector for the tunnel. Cloudflare then spreads requests across both
  connectors, so the thief receives some of the owner's already-authenticated
  requests, with their cookies and JWTs, and could replay them. It lives in
  Secret `cloudflared` (etcd) and possibly in `secrets.env`. If it leaks,
  delete the tunnel in the dashboard and rerun `scripts/cloudflare-tunnel.sh`
  (a new tunnel, new token, the CNAME repointed), then replace the Secret.
- **The Cloudflare account becomes part of the perimeter.** Whoever controls
  it can loosen the Access policy, route `pond.` elsewhere (a convincing
  phishing page), or read the traffic. It can't get past Keycloak and
  oauth2-proxy. Protect it with a security key, and delete the API token
  after setup.
- **No hardening headers on the tunnel path** besides the zone's HSTS (step
  6). Traefik's `pond-headers` (nosniff, frame-deny, no-referrer) apply only
  on the LAN path.
  Framing attacks are blunted, because the Access and oauth2-proxy cookies are
  `SameSite=Lax` and so are not sent inside a cross-site frame. A Cloudflare
  *Response Header Transform Rule* for `pond.` could add the headers back; not
  done here.
- **The LAN skips Access.** Any device on 192.168.1.0/24 reaches the Keycloak
  login as before. The allow-list trusts the TCP peer address. A host off
  the LAN can't fake one, but every device on it is admitted.
- **The LAN-only rule depends on Traefik seeing real client addresses**
  (`externalTrafficPolicy: Local`, and the router not rewriting the source).
  If ServiceLB starts showing pod addresses, the rule fails closed: the LAN
  gets 403 too. If instead the **router** SNATs the forwarded traffic to its
  own LAN address (a firmware change, a setting), or a LAN-side proxy relays
  to Traefik, the internet arrives as a LAN address and **gets past the
  rule**: Pond is back to Keycloak only, without Access. The step 9
  `--resolve` check catches this. Rerun it after router changes.
- **The JWT check needs Cloudflare's key endpoint.** If cloudflared can't
  fetch `<team>.cloudflareaccess.com/cdn-cgi/access/certs`, requests fail.
  That is closed, but it is an outage.
- **The ACME path is unauthenticated** by design. It reaches only Traefik's
  plain-HTTP entrypoint for Host `pond.`: cert-manager's solver, or a redirect.
- **Cloudflare is a dependency.** An outage there, or in Access, takes Pond
  down from outside. The LAN path and switching back still work.

## Not verified

**Nothing here has run against a real Cloudflare account, and the cluster
was not touched.** In particular, not tested:

- the dashboard settings of step 6, and whether the Cloudflare Tunnel
  permission alone may list the tunnel's private-network routes;
- the API calls themselves: field names, the reusable-policy and app shapes,
  and `domain` with a path for the bypass app. They come from Cloudflare's
  API documentation and cloudflared's source, not from a live response;
- cloudflared in the cluster: the token file, the probes, the read-only
  root, the NetworkPolicy egress (QUIC on 7844, the Access keys on 443);
- the JWT check on real traffic, WebSockets through the edge, renewal of
  `pond-tls` through the tunnel;
- `pond-lan-only` against real client addresses through ServiceLB;
- the phone flow: the PIN, then Keycloak, then Pond.

What *was* run:

- `scripts/validate.sh`: kubeconform strict with the component on and off,
  the edge allow-list with it on, the opt-in check, shellcheck of all new
  scripts;
- `scripts/cloudflare-test.sh`, 93 checks against a stub curl. They cover
  dry runs sending only GETs, DNS changes confined to `pond.` even when the
  API ignores the name filter, the refusal of private-network routes, the exact objects and bodies on an empty
  account, no change on a converged one, drift corrected, the refusals, the
  token never in argv or output, `--print-token` and `--revert`.

The checks were also made to fail on purpose (a misspelled Middleware field,
drift in the middleware list, `access.required: false`), and validate caught
each one.
