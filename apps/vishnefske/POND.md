# Pond at `pond.<SITE_HOST>`: the desktops from a phone

**Pond is [Apache Guacamole](https://guacamole.apache.org/) 1.6.0**, under a
plainer name. "Pond" is only what we call it: the host, the Keycloak client
and role, our Kubernetes objects and Secrets, the database, and the page
title. The images, the extensions, the paths inside the containers
(`/opt/guacamole`, `GUACAMOLE_HOME`), the database tables (`guacamole_*`) and
guacd are upstream's and keep their names, so where this file talks about
the software it says Guacamole.

Pond puts the owner's
Linux desktops (GNOME on X11, over VNC on the LAN) in a browser tab. It works
from a phone on cellular data, or on any Wi-Fi except the home one (see
[Phone](#phone)). The only sign-in is the owner's Keycloak account, and there
is no password anywhere.

Manifests: `pond.yaml` (the app), `pond-secrets.yaml` (Keycloak
client, role, Secret), `pond-db.yaml` (database, user, connections),
`pond/` (the example connections file, the DB test).

**Optional, off by default: Cloudflare in front.** The opt-in
`cloudflare-tunnel` component serves Pond through a Cloudflare Tunnel
instead of the router's port forward. It adds Cloudflare Access (a one-time
PIN to the owner's e-mail) as a gate before Keycloak, and makes Pond's
Traefik routes LAN-only. [CLOUDFLARE.md](CLOUDFLARE.md) has the design, the
privacy trade-off, the steps and the way back. Everything below describes
the default path.

## Design

```
phone ──HTTPS──▶ router :443 ──▶ Traefik (APU2 or Wyse) ──▶ Service pond :80
                                   rate limits, headers        │
                                                               ▼
                   pod pond (Wyse) ┌──────────────────────────────────────────┐
                                   │ oauth2-proxy :4180  ◀─ Keycloak login     │
                                   │   │ X-Forwarded-Email (owner's)           │
                                   │   ▼                                       │
                                   │ guacamole (Tomcat) 127.0.0.1:8080         │
                                   │   header auth + PostgreSQL (JDBC)         │
                                   └───┬───────────────────────┬──────────────┘
                                       │ guacd protocol :4822  │ :5432
                                       ▼                       ▼
                         pod pond-guacd (Wyse)            postgres (Wyse)
                                       │ VNC :5900, from the Wyse's LAN address
                                       ▼
                              desktops on the LAN
```

**Login: authorization code + PKCE, through oauth2-proxy.** Guacamole 1.6.0's
own OpenID extension does only the implicit flow
(`response_type=id_token`, hard-coded in its `AuthenticationProviderService`).
It has no authorization code, no PKCE and no client secret, and
[GUACAMOLE-1200](https://issues.apache.org/jira/browse/GUACAMOLE-1200) is
still open. The smallest honest way to get the code flow with PKCE S256 is to
let oauth2-proxy (v7.15.6) do the OpenID Connect side as a sidecar, and have
Guacamole trust the e-mail header oauth2-proxy sets. This also means
**nothing of Guacamole is reachable from the internet without the owner's
session**: no page, no REST API, no `POST /api/tokens`.

**Who may sign in:** three checks, and all three must pass:

1. **Keycloak** authenticates with the realm's passwordless browser flow, the
   same passkey (or Google) as every other app.
2. **oauth2-proxy** admits a session only if the access token carries the
   client role `pond:owner` **and** the e-mail is the owner's
   (`POMODORO_OWNER_EMAIL`) **and** that e-mail is verified. The role is
   re-checked on every request and refresh. The `pond-secrets` Job
   gives the role to the owner and takes it from anyone else who holds it
   directly. A grant through a group or composite role isn't undone, but the
   e-mail check still refuses that user.
3. **Guacamole** has `POSTGRESQL_USER_REQUIRED=true`, and its database has
   exactly one user, the owner. Any other name is refused.

A different realm user who signs in to Keycloak gets a 403 from oauth2-proxy.
That holds whether they used a passkey or Google, because the check runs
after Keycloak on the token it issued. A per-client "deny" step inside
Keycloak's browser flow would have been skipped on the Google path, which is
why it isn't used.

**No passwords, no guacadmin.** The schema is created without
`002-create-admin-user.sql`, so the well-known `guacadmin/guacadmin` never
exists. The `pond-db` Job also deletes every user except the owner on
every run.

The JDBC extension always accepts username/password at `POST /api/tokens`,
and no property turns that off. So the owner's password hash and salt are 32
random bytes each, re-randomised on every run, and no password exists that
anyone knows. The owner has no system permissions and cannot update itself,
so nobody can create a user or set a password from the UI. The local login
form is never shown, because every request that reaches Guacamole already
carries the owner's header.

**The header is safe to trust only because nothing else can send it:**

- Tomcat listens on **127.0.0.1** only. A mounted
  `entrypoint.d/800-listen-on-loopback.sh` binds it there, and the pod fails to
  start if that doesn't work.
- oauth2-proxy is in the same pod, so it is the only thing that can reach
  Tomcat.
- oauth2-proxy deletes any client-sent `X-Forwarded-Email` before setting
  its own. The match ignores case and treats `_` as `-`.
- NetworkPolicy `pond` admits only Traefik, and only to :4180.

**guacd** is reachable only from the pond pod (NetworkPolicy `pond-guacd`, on
:4822). Its only way out is DNS and TCP 5900–5999 on private addresses
outside the pod and service networks (and TCP 3389 for RDP). It can't be pointed at the internet,
Keycloak or the k3s API, and the sync rejects any protocol but VNC and RDP. k3s
enforces NetworkPolicy with its embedded kube-router controller, because the
NixOS k3s flags don't pass `--disable-network-policy`. Both pods are pinned
to the **Wyse**, so VNC reaches the desktops from the Wyse's LAN address (pod
traffic leaving the cluster is SNATed to the node address). That one address
is what the desktops' firewalls allow.

**Defaults on every connection.** Each connection is set to:

- clipboard off in both directions;
- no SFTP or other file transfer, and no upload or download;
- no audio, no drive and no printing;
- **no recording**: no `recording-path`, and `RECORDING_ENABLED=false`.

A connection may override any of these in its own `parameters` (see below).
QuickConnect, which would allow connecting to any host typed into the UI, is
not enabled.

**Sessions:**

- Guacamole's own session ends after 30 idle minutes
  (`API_SESSION_TIMEOUT`).
- oauth2-proxy's cookie (`__Host-pond`, Secure, HttpOnly, SameSite=Lax)
  follows the Keycloak access token. It is refreshed every 4 minutes while
  Keycloak's SSO session lives, and lasts at most 12 hours.
- Keycloak's brute-force detection is already on for the realm.

**Traefik:**

- Hardening headers on the whole host: HSTS, nosniff, frame deny,
  no-referrer, `X-Robots-Tag: noindex` and a Permissions-Policy.
- Per client address: 50 requests/s with a burst of 200, and at most 10 open
  requests. A WebSocket tunnel counts as one open request.
- `/oauth2/` is limited to 20 requests a minute.
- TLS 1.3 only (the cluster's default TLSOption).

**Page title.** `810-pond-title.sh`, mounted into the image's
`entrypoint.d/`, writes a translations-only extension at every start that
sets `APP.NAME` to "Pond", so the tab, the home-screen icon's name and the
UI say Pond instead of Apache Guacamole. Only English is overridden: a
browser set to another language Guacamole ships still shows "Apache
Guacamole". If the script fails (no `jar` in a future image), Guacamole
starts anyway and logs `810-pond-title: no Pond title extension`.

**Images**, upstream and pinned by tag and digest, pulled on first use
(`IfNotPresent`, like Grafana and Prometheus):

| Image | Runs as | Root filesystem |
|---|---|---|
| `docker.io/guacamole/guacamole:1.6.0@sha256:f344085e…` | 1001 | read-only, emptyDir `/tmp` (GUACAMOLE_HOME and CATALINA_BASE are made there at every start) |
| `docker.io/guacamole/guacd:1.6.0@sha256:8974eaa9…` | 1000 | read-only, emptyDir `/tmp` as a safeguard |
| `quay.io/oauth2-proxy/oauth2-proxy:v7.15.6@sha256:c3415e86…` | 65532 | read-only |

All three run non-root with `allowPrivilegeEscalation: false`, every
capability dropped and seccomp `RuntimeDefault`. None of the images needed a
compromise there; the read-only claims come from reading their entrypoints
and source, not from running them (see [Not verified](#not-verified)).

**Probes:** guacd uses a TCP check on 4822. oauth2-proxy uses `/ready` and
`/ping`. Guacamole is probed from inside the container with an
unauthenticated `GET /api/languages` on 127.0.0.1:8080; the kubelet can't
reach a loopback port.

## The owner's steps, in order

Run these from the laptop with the private secrets directory (`SECRETS_DIR`,
default `~/backup/vishnefske-server/k8s-secrets`) and `~/.kube/homelab.yaml`.

1. **DNS.** Create `pond.<SITE_HOST>` at the DNS provider, pointing where the
   other hosts point. This repo doesn't manage DNS. Copy what
   `auth.<SITE_HOST>` has: an A record to the public address, or a CNAME to
   the apex. Skip this if a wildcard record already covers it. Check with
   `dig +short pond.<SITE_HOST>` against `dig +short auth.<SITE_HOST>`. Do
   this **before** the PR is deployed: cert-manager's HTTP-01 challenge for
   the new certificate needs the name to resolve.
2. **Router.** Nothing new. Ports 80 and 443 already forward to the cluster.
   80 is needed for the certificate. This repo's Placement section says the
   forward goes to the APU2; Traefik runs on both nodes and either one routes
   to the Wyse's pods. If the router forwards to the Wyse instead, that works
   too. Don't open any other port: guacd and VNC are never exposed.
3. **Merge and wait for Flux.** Once merged, Flux applies everything; check
   `kubectl -n vishnefske get deploy pond pond-guacd`. Until step 4 is done:
   - `pond` and the `pond-db` Job wait in
     `CreateContainerConfigError`, because the `POND_DB_*` keys are not
     in `db-credentials` yet.
   - `pond-secrets` makes the Keycloak client, the role and Secret
     `pond` by itself. Read
     `kubectl -n vishnefske logs job/pond-secrets`: it must say
     `pond:owner: granted to the owner` or `the owner holds it`.
4. **Database credentials.** Add three lines to `secrets.env` and run the
   playbook:

   ```
   POND_DB_NAME=pond
   POND_DB_USER=pond
   POND_DB_PASSWORD=<openssl rand -hex 32>
   ```

   ```
   cd ansible && ansible-playbook cluster.yml --check --diff   # see what changes
   cd ansible && ansible-playbook cluster.yml
   ```

   The playbook:
   - updates `db-credentials`;
   - restarts postgres, keycloak, gitea and pond, because the Secret
     changed (a short Keycloak outage);
   - deletes Job `pond-db` so that Flux runs it again.

   `just pond-db` reruns the Job right away and shows its log. Expect:

   ```
   database pond, owner pond
   schema created for Guacamole 1.6.0 (no guacadmin)
   user: owner@… (no usable password, no system permissions); no other user
   no Secret pond-connections: connections left as they are
   ```

5. **Enable VNC on each desktop** ([below](#desktops-vnc-on-the-lan-only)).
6. **Connections.** Write `pond-connections.json` in the secrets
   directory. Copy `pond/connections.example.json` (its addresses are
   RFC 5737 placeholders) and fill in real names, LAN addresses, ports and
   VNC passwords. Run `ansible-playbook cluster.yml` again: it creates Secret
   `pond-connections` and deletes Job `pond-db`. Then run
   `just pond-db`; its log ends with `connections: <names>`. Repeat this
   step whenever the file changes.
7. **Check it**, from **cellular data** (not the home Wi-Fi), or from the Wyse
   with `--resolve` (see [Checks](#checks)).
8. **The phone** ([below](#phone)).

### The connections file

```json
{
  "connections": [
    { "name": "desk", "hostname": "192.0.2.10", "port": 5900, "password": "…" },
    { "name": "lab", "hostname": "192.0.2.11", "port": 5901, "password": "…",
      "parameters": { "read-only": "true", "disable-paste": "false" } }
  ]
}
```

- `name` and `hostname` are required. `port` defaults to 5900. The only
  allowed `protocol`s are `vnc` (the default; port 5900) and `rdp` (port 3389; `username` and
  `password` are passed on). RDP connections default to `security: any`, `ignore-cert: true` (GNOME's server
  certificate is self-signed), no wallpaper and `resize-method: display-update`; override them in `parameters`.
- `parameters` are Guacamole's
  [VNC parameters](https://guacamole.apache.org/doc/gug/configuring-guacamole.html#vnc).
  They override the safe defaults. For example, `"disable-paste": "false"`
  lets the phone paste into the desktop.
- **The file is the whole truth.** A connection it doesn't name is deleted,
  and parameters are replaced, not merged.
- An empty list removes every connection. A missing Secret leaves them as
  they are.
- A malformed file changes nothing: the sync is one transaction, and its
  errors never print a password.
- The VNC passwords exist in three places: this file, Secret
  `pond-connections`, and Guacamole's database
  (`guacamole_connection_parameter`, in plain text, as Guacamole stores them).
  They are never in git.

## Desktops: RDP remote login (GNOME Remote Desktop, system mode)

A second way in, for a Wayland desktop that has no VNC server (rainier): GNOME Remote Desktop's **remote login**
runs a headless session of its own on 3389, with the display manager's login behind it. It is not the
physical screen. It needs root on the desktop, and a credential only for this service:

```nix
# NixOS: the system service (the module ships gnome-remote-desktop and its unit)
services.gnome.gnome-remote-desktop.enable = true;
# Only the Wyse (where guacd runs) may reach RDP:
networking.firewall.extraCommands = ''
  iptables -A nixos-fw -p tcp -s WYSE_LAN_IP --dport 3389 -j nixos-fw-accept
'';
```

then, as root, once (the commands prompt for the password; nothing goes on a command line):

```sh
grdctl --system rdp set-tls-cert /var/lib/gnome-remote-desktop/rdp-tls.crt   # generate with openssl, root-only
grdctl --system rdp set-tls-key  /var/lib/gnome-remote-desktop/rdp-tls.key
grdctl --system rdp set-credentials          # prompts for user and password
grdctl --system rdp enable
```

Put the same user and password in `pond-connections.json` (`"protocol": "rdp"`). Like the VNC password it sits in
that file, in Guacamole's database and in the Secret, and only protects the LAN hop; the passkey login in front is
unchanged. Not tested against a live desktop yet: check `nc -vz <desktop> 3389` from the Wyse first.

## Desktops: VNC on the LAN only

Each desktop needs a VNC server that:

- is reachable **only from the Wyse's LAN address** (192.168.1.143, the
  address the justfile and MESH.md use; check `homelab.lanIP` in the NixOS
  repo if it changed);
- shows the **logged-in session**;
- has a password.

Classic VNC authentication uses at most **8 characters** and DES, and the
VNC stream itself is not encrypted. So the firewall rule is the real
boundary, and the password is the second line.

**Option A: GNOME's own (gnome-remote-desktop, VNC backend).** This shares
the running GNOME session, so **someone must be logged in**. Leave the screen
locked, not logged out. Some distributions build gnome-remote-desktop without
VNC, or only with RDP: if `grdctl vnc` doesn't exist, use option B.

```
grdctl vnc set-auth-method password
grdctl vnc set-password            # prompts; 8 characters at most
grdctl vnc disable-view-only
grdctl vnc enable
systemctl --user enable --now gnome-remote-desktop.service
grdctl status
```

It listens on 5900 on every interface; it has no bind option, so the
firewall below is what limits it.

**Option B: x11vnc on the X11 session** (the owner's desktops are X11),
bound to the desktop's LAN address:

```
x11vnc -storepasswd ~/.vnc/passwd    # 8 characters at most
```

`~/.config/systemd/user/x11vnc.service`:

```ini
[Unit]
Description=VNC of this X11 session, for Pond
PartOf=graphical-session.target
After=graphical-session.target

[Service]
# DESKTOP_LAN_IP: this machine's own LAN address, e.g. 192.0.2.10
ExecStart=/usr/bin/x11vnc -display ${DISPLAY} -auth guess -rfbauth %h/.vnc/passwd \
  -listen DESKTOP_LAN_IP -rfbport 5900 -forever -shared -noxdamage -repeat -nopw -quiet
Restart=on-failure

[Install]
WantedBy=graphical-session.target
```

```
systemctl --user daemon-reload && systemctl --user enable --now x11vnc
```

GNOME imports `DISPLAY` into the user manager at login, so the unit starts
with the session. It stops at logout and needs a logged-in session, just like
option A.

On NixOS, both the service and the firewall are configuration:

```nix
{ pkgs, ... }: {
  systemd.user.services.x11vnc = {
    description = "VNC of this X11 session, for Pond";
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${pkgs.x11vnc}/bin/x11vnc -display \${DISPLAY} -auth guess"
        + " -rfbauth %h/.vnc/passwd -listen DESKTOP_LAN_IP -rfbport 5900"
        + " -forever -shared -noxdamage -repeat -nopw -quiet";
      Restart = "on-failure";
    };
  };
  # Only the Wyse (where guacd runs) may reach VNC.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s 192.168.1.143 --dport 5900 -j nixos-fw-accept
  '';
  # with networking.nftables.enable = true, instead:
  # networking.firewall.extraInputRules = "ip saddr 192.168.1.143 tcp dport 5900 accept";
}
```

**Firewall on other distributions:**

- **ufw:** `sudo ufw allow from 192.168.1.143 to any port 5900 proto tcp`.
  The default incoming policy must be deny.
- **firewalld:**
  `sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=192.168.1.143 port port=5900 protocol=tcp accept' && sudo firewall-cmd --reload`.
  Don't add the `vnc-server` service to the zone, which would open the port
  to every address.

**A second display or user on one machine:** use another port (5901…5999)
and add it to the file. NetworkPolicy `pond-guacd` allows 5900–5999 only.

**Check from the Wyse:** `nc -vz <desktop> 5900` should succeed. From any
other LAN machine it should time out. On the desktop,
`ss -tnp sport = :5900` shows `192.168.1.143` as the peer while Pond is
connected.

## Phone

1. Open **`https://pond.<SITE_HOST>/`**. Keycloak asks for the owner's
   **passkey** (Face ID / fingerprint), or offers Google. You land on
   Pond's home screen, which lists the connections. Tap one.
2. **Add to Home Screen.** On iOS Safari: Share → *Add to Home Screen*. On
   Android Chrome: ⋮ → *Add to Home screen* / *Install*. It then opens full
   screen like an app.
3. **Cellular and other Wi-Fi networks behave the same**: it's HTTPS on the
   public name. **The home Wi-Fi is the exception.** The router has no
   hairpin NAT, so from inside the LAN the public address doesn't answer on
   :443. On the home Wi-Fi, either switch Wi-Fi off, or give the LAN a DNS
   override `pond.<SITE_HOST> → 192.168.1.185` (the APU2, the router's
   target) in the router's or Pi-hole's local DNS. That is the same answer
   the cluster's CoreDNS gives (`infrastructure/configs/coredns-custom.yaml`).
   With the Cloudflare option on, `pond.` works from the home Wi-Fi as
   well (it goes out to Cloudflare); `auth.` still needs the override.
4. **Inside a session (Guacamole's touch UI):**
   - **The menu**: swipe right from the left edge of the screen (on a
     keyboard, Ctrl+Alt+Shift). It has *Input method* and *Mouse
     emulation*, the zoom, the clipboard (empty while the clipboard is off)
     and *Disconnect*.
   - **Mouse emulation**: *Touchpad* moves a pointer like a laptop pad.
     *Touchscreen* clicks where you tap.
   - **Gestures**: one-finger tap = left click, two-finger tap = right
     click, pinch = zoom, drag with two fingers = scroll.
   - **Typing**: *Input method → Text input* brings up the phone's own
     keyboard, which works best. *On-screen keyboard* is Guacamole's own,
     with Ctrl, Alt, Esc, Tab and the arrow keys a phone keyboard lacks.
5. **Signing out:** Guacamole's own *Logout* signs straight back in, because
   the header is still there. `https://pond.<SITE_HOST>/oauth2/sign_out`
   clears only oauth2-proxy's cookie. Keycloak's SSO session stays, so the
   next visit signs in again without a passkey. To end both, use this
   address (bookmark it):

   ```
   https://pond.<SITE_HOST>/oauth2/sign_out?rd=https%3A%2F%2Fauth.<SITE_HOST>%2Frealms%2Fvishnefske%2Fprotocol%2Fopenid-connect%2Flogout%3Fclient_id%3Dpond%26post_logout_redirect_uri%3Dhttps%253A%252F%252Fpond.<SITE_HOST>%252F
   ```

   Keycloak may ask to confirm the logout. Without signing out, the
   oauth2-proxy session ends after 12 hours at most, and a Guacamole session
   after 30 idle minutes.

## Checks

From cellular data, or from the Wyse with
`--resolve pond.<SITE_HOST>:443:192.168.1.185` added to each `curl`:

```
curl -sI https://pond.<SITE_HOST>/ | head -3
#   302, Location: https://auth.<SITE_HOST>/realms/vishnefske/protocol/openid-connect/auth?...
#   with code_challenge_method=S256 and client_id=pond in it
curl -s -o /dev/null -w '%{http_code}\n' -H 'Accept: application/json' \
  https://pond.<SITE_HOST>/api/session/data/postgresql/connections
#   401 (no session: Guacamole is never reached)
curl -s -o /dev/null -w '%{http_code}\n' -H 'Accept: application/json' \
  -H 'X-Forwarded-Email: <owner e-mail>' https://pond.<SITE_HOST>/api/tokens -d x=y
#   401: a forged header gets nowhere
```

In the cluster:

```
kubectl -n vishnefske get pods -l 'app in (pond,pond-guacd)' -o wide       # both on wyse
kubectl -n vishnefske logs job/pond-secrets; kubectl -n vishnefske logs job/pond-db
kubectl -n vishnefske get certificate pond-tls                         # Ready
# The NetworkPolicies, from a throwaway pod that is neither pond nor Traefik:
kubectl -n vishnefske run np-check --rm -i --restart=Never --image=busybox:1.37 -- sh -c '
  nc -w 3 pond-guacd 4822 </dev/null && echo "pond-guacd: OPEN (bad)" || echo "pond-guacd: closed (good)"
  wget -T 3 -qO- http://pond/ping && echo "pond: OPEN (bad)" || echo "pond: closed (good)"'
```

## Troubleshooting

| Symptom | Cause, and what to do |
|---|---|
| Browser can't connect at all, at home | No hairpin NAT: use cellular, or add the LAN DNS override ([Phone](#phone), step 3). |
| Certificate error / `pond-tls` not Ready | DNS for `pond.<SITE_HOST>` missing, or port 80 not forwarded. `kubectl -n vishnefske describe certificate pond-tls`. |
| Keycloak shows "Access denied" | No passkey on this account yet: use *Sign in with Google* (SECRETS.md, Signing in). |
| oauth2-proxy **403** after signing in | Not the owner, the e-mail is unverified, or the owner lacks `pond:owner`. Read `kubectl -n vishnefske logs deploy/pond -c oauth2-proxy` and the `pond-secrets` Job's log, then `just pond-secrets` (an owner user created after that Job ran gets the role only on a rerun). |
| oauth2-proxy **500** after the Keycloak redirect | Client secret mismatch (oauth2-proxy logs `invalid_client`), e.g. the client was recreated. `just pond-secrets` (it rewrites Secret `pond` if it differs byte for byte), then `kubectl -n vishnefske rollout restart deploy/pond`. |
| Guacamole shows its own login form, or "Invalid login" | Its database doesn't hold the user: check that the `pond-db` Job ran and that its `user:` line is the owner's e-mail as Keycloak has it. Or the header is missing: check oauth2-proxy's log. |
| Signed out every ~5 minutes | Keycloak's access-token lifespan is shorter than `OAUTH2_PROXY_COOKIE_REFRESH` (4m). Lower it in `pond.yaml`. |
| The app says the session expired / requests answer 401 | oauth2-proxy's session ended (Keycloak SSO idle or 12 h). Reload the page and sign in again. |
| No connections on the home screen | Secret `pond-connections` missing, or the Job not rerun: run the playbook, then `just pond-db`. |
| "Connection error" / "The remote desktop server is not reachable" | VNC isn't listening or the firewall drops it. From the Wyse: `nc -vz <desktop> 5900`. From guacd: `kubectl -n vishnefske exec deploy/pond-guacd -- nc -zv -w 3 <desktop> 5900`. A port above 5999 is blocked by the NetworkPolicy. |
| RDP: black screen or a login screen | Remote login is a separate session: sign in at its greeter. `grdctl --system status` shows whether it is enabled. |
| "Authentication failed" from the desktop | Wrong VNC password in the file (8 characters at most), or the server wants another auth (GNOME: `grdctl vnc set-auth-method password`). |
| Black or grey screen | Nobody is logged in to the desktop (both options share the logged-in X11 session), or the session runs Wayland, which x11vnc can't capture: choose "GNOME on Xorg" at login. |
| `pond-db` fails "the schema is for Guacamole X, the image is Y" | The image was bumped: see [Upgrading](#upgrading). |
| pond pod won't start, log says `not on 127.0.0.1` | The image's Tomcat config changed shape. Don't remove the script; fix its XPath. |

## Upgrading

Bump the tag and digest of `guacamole/guacamole` and `guacamole/guacd` in
`pond.yaml` and `pond-db.yaml`, and `GUACAMOLE_VERSION` in
`pond-db.yaml`, all together. On the next run the `pond-db` Job
stops and says the schema is for the old version. Apply the new image's
upgrade SQL as the `pond` role, then record the version:

```
NEW=1.6.1   # for example; and its digest
kubectl -n vishnefske run pond-sql --rm -i --restart=Never --quiet \
  --image="docker.io/guacamole/guacamole:$NEW@sha256:<digest>" --command -- \
  cat "/opt/guacamole/extensions/guacamole-auth-jdbc/postgresql/schema/upgrade/upgrade-pre-$NEW.sql" > upgrade.sql
{ echo 'SET ROLE pond;'; cat upgrade.sql; echo "UPDATE homelab_schema SET version = '$NEW';"; } |
  kubectl -n vishnefske exec -i deploy/postgres -- psql -h /tmp -U <POSTGRES_USER> -d pond -v ON_ERROR_STOP=1 -1
just pond-db
```

`kubectl run` without `--overrides` doesn't set a non-root securityContext.
Run it only for this read-only `cat` of a file in the image.

## Residual risks

- **A remote-desktop gateway on the internet.** Whoever holds the owner's
  Keycloak login holds the desktops. That means the passkey, or the
  **Google account**, which is the realm's backup way in, so its security
  is part of this. A lost phone is protected by the passkey's device unlock;
  delete that passkey in Keycloak's admin console.
- **oauth2-proxy is the front door.** Guacamole trusts its header. A bug in
  oauth2-proxy that let a request through without a session would also carry
  a forged header past it. Guacamole's own check (owner-only database) would
  not catch that, because the header would name the owner. Mitigated by
  loopback, the NetworkPolicy and a pinned, current oauth2-proxy. Keep it
  updated.
- **An open session outlives revocation.** A WebSocket tunnel is
  authenticated once, at its start. Taking the role away, deleting the
  passkey or signing out in Keycloak doesn't close a tunnel that is already
  open. `kubectl -n vishnefske rollout restart deploy/pond` does. For
  new requests, a revoked role or a Keycloak sign-out takes effect at the
  next refresh, within about 4 minutes (`COOKIE_REFRESH`).
- **VNC itself is weak.** The stream between the Wyse and a desktop is
  unencrypted on the LAN. Passwords are at most 8 characters, with DES
  challenge/response. The firewall allows the Wyse's *address*, which
  another LAN device could spoof. The LAN is trusted here. A VeNCrypt/TLS
  VNC server (TigerVNC) or an SSH tunnel would close this, at the cost of
  setup on each desktop.
- **VNC passwords at rest:** plain text in Guacamole's database (the
  postgres PVC on the Wyse), in Secret `pond-connections` (etcd; k3s
  encrypts Secrets at rest only if that is configured), and in the private
  secrets directory.
- **Guacamole and guacd vulnerabilities.** They parse what the browser and
  the desktops send. The images are pinned, so security releases come only
  by bumping them. Watch the
  [Guacamole security page](https://guacamole.apache.org/security/).
- **NetworkPolicy is enforced by k3s's embedded controller and untested
  here.** Run the checks above after the deploy. If that controller doesn't
  honour `endPort`, guacd may be limited to port 5900 alone, or the rule may
  not apply as written.
- **No Content-Security-Policy.** Guacamole's AngularJS UI wasn't tested
  under one. An XSS in Guacamole would run with the owner's session.
- **Rate limits are per address.** Cellular carriers put many users behind
  one address (CGNAT). The limits are set so the owner can't hit them, which
  also means they slow an attacker rather than stop one. Keycloak's
  brute-force detection and the absence of any password are what actually
  stop guessing.
- **Clipboard off** means no pasting a password into the desktop from the
  phone. Allow it per connection (`"disable-paste": "false"`) if needed.

## Not verified

None of this has run against a real Keycloak or a real Guacamole. Not
tested:

- the oauth2-proxy ↔ Keycloak login: PKCE, the role claim, the refresh;
- Guacamole's header and JDBC extensions working together;
- the loopback and title scripts inside the real image (the title
  extension was built with `jar` and its JSON checked locally, but no
  Guacamole loaded it);
- the read-only root filesystems;
- the NetworkPolicies;
- the Traefik limits with a real tunnel;
- the phone UI.

What *was* run:

- `scripts/validate.sh`: kubeconform strict, shellcheck, the substitution
  check, the playbook syntax check;
- `pond/db-test.sh`: the database Job's script and SQL against a real
  PostgreSQL 17 and Guacamole 1.6.0's schema, 53 checks;
- the loopback script against Tomcat 9's `server.xml` with xmlstarlet,
  including the fail-closed case;
- the Guacamole probe command against a local HTTP server: 200, 404, nothing
  listening.

The facts about the images and oauth2-proxy (the flows, the environment
variables, the users, the header stripping) come from their source at the
pinned tags.
