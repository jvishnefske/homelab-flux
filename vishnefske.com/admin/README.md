# Middleware admin — `admin.vishnefske.com`

The owner's console for the edge pub/sub. It runs in the `vishnefske`
Kubernetes namespace, and the Wyse signs certificates for it.

| Page / endpoint | What it does |
| --- | --- |
| `/` | Channels (live NATS connections, totals, per-identity), Grafana panels, certificate requests |
| `/api/channels` | Broker snapshot from NATS `/varz` and `/connz` |
| `POST /api/certs` | Queue a client-certificate request: `{identity, csr}` (JSON, same-origin only) |
| `GET /api/certs` | Every request with requester, time, status and serial |
| `GET /api/certs/<rid>/cert.pem` | Download an issued certificate |
| `POST /api/certs/<rid>/cancel` | The owner gives up on a `pending` or `signing` request (same-origin JSON); it becomes `failed` |
| `POST /logout` | Sign out (same-origin POST from the page's button; `GET /logout` answers 405) |
| `GET /metrics` | Prometheus text, bearer `METRICS_TOKEN` (Prometheus scrapes this) |
| `GET /api/signer/pending`, `POST /api/signer/claim`, `POST /api/signer/result` | Used only by the Wyse signer, bearer `SIGNER_TOKEN` (see below) |
| `POST /api/enroll` | Mesh enrolment from `just provision`: `{cn, csr, profile?, dns?, request_id?}` with the operator's bearer token; answers `{certificate, ca, serial}` at once. `profile` is `node` (a `kd240-<16 hex digits>` board), `tool` (a `tool-<id>` operator tool) or `router` (the router's TLS certificate, names from `ROUTER_NAMES`) |

## Enrolment (`just provision` → mesh certificate)

A board makes its own key on its secure chip (the middleware `SecureChip`
trait: a key file, or a TPM through PKCS#11) and answers `sys/cert/csr`.
`just provision` sends that CSR here with the operator's Keycloak token, this
server signs it with the mesh CA key on the TPM, and the board installs the
chain (`sys/cert/install`). No private key passes through here.

This server never touches the TPM itself. It runs `mw-pki` (middleware repo),
whose CA key is a `SecureChip` (`mwctl::pkcs11::Pkcs11Chip`), so every TPM use
goes through that trait.

**Operator side** (middleware repo; no hostname is stored there):

```sh
export MW_AUTH_ISSUER=https://auth.<SITE_HOST>/realms/vishnefske
export MW_ADMIN_URL=https://admin.<SITE_HOST>
export MW_ZENOH_ROUTER=tls/mesh.updates.<SITE_HOST>:443
mwctl auth login        # once: prints a URL and a code to approve in a browser
just provision          # enrols each Linux board through /api/enroll
```

**Who may enrol.** The token is checked with Keycloak's introspection
endpoint (this server's client secret). It must be active, from this realm,
issued to client `mwctl` (`ENROLL_CLIENT_ID`), carry the audience `admin`
(`ENROLL_AUDIENCE`), and belong to `OWNER_EMAIL` with a verified email.
`mw-pki` sets every field of the certificate itself and keeps only the CSR's
public key.

**Profiles.** `profile` says which mesh certificate to issue. The checks here
are exactly `mw-pki`'s own, so a CN this endpoint accepts is never refused by
the CA with a puzzling 422:

| `profile` | CN | Issued with |
| --- | --- | --- |
| `node` | `kd240-<id>`, the id exactly 16 lowercase hex digits | `mw-pki client` (clientAuth) |
| `tool` | `tool-<id>`, the id 1 to 63 characters of `[a-z0-9-]` starting with `[a-z0-9]`, **no trailing dash and no doubled dash** (so `tool-laptop` and `tool-a-b` are accepted; `tool-a-`, `tool-a--b` and `tool-A` are not) | `mw-pki client` (clientAuth) |
| `router` | a DNS name in `ROUTER_NAMES` | `mw-pki server` (serverAuth) with the CN first in the SAN list |

`profile` is optional. Left out, it is inferred from the CN: `kd240-…` is
`node` and `tool-…` is `tool`, so callers that predate profiles keep working.
`router` is **never** inferred — the router's TLS certificate has to be asked
for by name — and any other `profile` value is a 400.

**Router certificates.** `ROUTER_NAMES` is a comma-separated allowlist of DNS
names, e.g. `ROUTER_NAMES=mesh.updates.vishnefske.com`. The CN and every
requested SAN must appear in it. The SANs come from `dns`, an array of 1 to 8
DNS names (left out, it is `[cn]`); each is checked as a DNS name (lowercase
letters, digits, dots and hyphens; 1 to 253 characters; labels of at most 63
that neither start nor end with a hyphen) **before** it is compared with the
allowlist. A malformed `dns` is a 400; a well-formed name that is not in
`ROUTER_NAMES` is a 403, as is the whole `router` profile while `ROUTER_NAMES`
is empty (the default). `dns` is refused for the other profiles. `mw-pki`
takes the certificate's CN from the first SAN, so the CN leads the list.

**Request body.** `{cn, csr, profile?, dns?, request_id?}`, a JSON object.
`request_id` is optional: a lowercase UUID the client makes once per board and
reuses when it retries. If an enrolment with that id already issued for the
same account, CN, CSR and profile, the stored `{certificate, ca, serial}` comes
back and nothing is signed again; the same id with a different CN, CSR or
profile answers 409. Without it a retry after a lost answer signs a second
certificate. (`just provision` in the middleware repo does not send it yet.)

**Limits and logs.** `/api/enroll` is reachable without a session, so each
client address gets a burst of `ENROLL_RATE_BURST` (default 10) attempts, then
`ENROLL_RATE_PER_MIN` (default 10) per minute; past that it answers 429 before
asking Keycloak. The address is the TCP peer, unless the peer is listed in
`TRUSTED_PROXY` (comma-separated addresses or CIDRs, e.g. the Traefik pods'
range): then it is the rightmost `X-Forwarded-For` entry, the one Traefik
added. Leave `TRUSTED_PROXY` empty unless every request reaches the pod through
that proxy, or clients can pick their own address. Refusals of inactive or
unknown tokens go to the console log only; a real token that is refused (wrong
client, audience or account) gets an `enroll_denied` audit line. `audit.log`
moves to `audit.log.1` at `AUDIT_MAX_BYTES` (default 10 MiB), so the log
cannot fill the volume that holds `requests.json`. The audit line for an
issued certificate (`cert_enrolled`) names the CN, the profile and the serial,
and is written as soon as `mw-pki` returns, before the request list is saved;
a refusal by the CA (`enroll_failed`) names the CN and the profile too.

**Keycloak setup** (realm `vishnefske`):

1. Client `mwctl`: public (client authentication off), standard flow off,
   **OAuth 2.0 Device Authorization Grant on**.
2. On `mwctl`, a mapper of type *Audience* that adds `admin` to the access
   token, so tokens for `mwctl` are accepted here and nowhere else by mistake.
3. The `admin` client (confidential, already used for the console login) needs
   nothing more: introspection uses its secret.

**Server side** (environment): `MW_PKI_BIN` (the `mw-pki` binary),
`MW_PKI_KEY` (the CA key's label on the token), `MW_PKI_CA` (the CA
certificate, PEM), and `mw-pki`'s token settings `PKCS11_MODULE`,
`PKCS11_TOKEN`, `MW_PKI_PIN` (plus `TPM2_PKCS11_STORE`, `TPM2_PKCS11_TCTI`,
`TPM2_PKCS11_BACKEND` and `TPM2_PKCS11_LOG_LEVEL` for tpm2-pkcs11 — edge-ca uses
`esysdb` and `0` — `TPM2TOOLS_TCTI` for tpm2-tools, `SOFTHSM2_CONF`, `TSS2_LOG`).
Only these, `PATH` and `HOME` are passed to `mw-pki`. Until all of `MW_PKI_BIN`,
`MW_PKI_KEY`, `MW_PKI_CA` are set, `/api/enroll` answers 503. `ROUTER_NAMES`
(comma-separated DNS names, empty by default) is what the `router` profile may
issue for; leave it empty on a server that should issue no router certificate.

**Not done yet:** the pod's access to the TPM. The admin image needs `mw-pki`
and the tpm2-pkcs11 module, and the pod needs the TPM device (`/dev/tpmrm0`
on the Wyse, through a device plugin) and the tpm2-pkcs11 store.

## How a certificate is provisioned (console)

1. The owner makes a key and CSR on their own machine. The key never leaves it:
   ```sh
   openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
     -keyout <id>.key -out <id>.csr -subj "/CN=<id>"
   ```
   The subject must be exactly `CN=<id>` and the CSR must request no
   extensions (no `-addext`); the signer refuses anything else.
2. They paste the CSR into the console. This records who asked, when, and for
   which identity. The request is `pending`.
3. `edge-ca-signer.py` on the Wyse sees it within about 15 s and **claims** it
   (`POST /api/signer/claim`): the request becomes `signing`, and only the
   claim hands out the CSR. It then checks the CSR and runs
   `edge-ca issue <id> <csr>` through the wrapper. The CA key stays in the TPM.
4. The signer writes the result to its journal, then posts it
   (`POST /api/signer/result`, accepted only for `signing` requests). The
   console marks the request `issued` (or `failed` with the reason), and the
   owner downloads the `.crt`.

Statuses: `pending` → `signing` → `issued` | `failed`.

**Each request is signed at most once.** If the result cannot be posted (the
console is down), the request stays `signing` and the signer retries the
journalled result on every pass; it never runs `edge-ca` for it again (each
run also restarts the broker). A repeat of a result the console already took
is acknowledged, so a lost answer is harmless.

**A request stuck in `signing`** means the signer claimed it and then lost it
(crashed before writing its journal, or the journal was removed), or the
signer could not tell whether edge-ca issued: the wrapper timed out, exited
with a code it does not document, or printed a certificate that failed the
checks. Those are journalled as `unknown` and deliberately not posted, so the
request keeps blocking a second request for the identity. It is
**not** put back to `pending` automatically, since that could issue a second
certificate. The page marks a request that has been `signing` for over ten
minutes as "stuck?". Check the Wyse (`sudo edge-ca list`, the signer's journal
and log), then use **cancel** on the page; the request becomes `failed`, a
late result for it is refused, and a new request for the identity can be
queued. `edge-ca issue` replaces an identity's certificate, but the NATS user
list maps by subject DN, so an earlier certificate for the same identity keeps
working until it expires or `edge-ca revoke <id>` delists the identity.

If edge-ca writes the certificate and then fails (its broker sync: kubectl or
the restart), the request is `issued` with a note asking you to check the
Wyse; run `sudo edge-ca sync` there.

`requests.json` that does not parse is never replaced: every request that
needs it answers 500 and the log names the file, until it is repaired by hand.

The admin pod never sees a CA key or a private key. Every request, claim,
cancel and signer result is appended to `audit.log` in the `admin-data`
volume.

## Wyse: the signer

What `edge-ca issue` does (`modules/edge-ca.nix` in the NixOS repo): the
device form is `edge-ca issue <id> <csr.pem>` (positional; `--csr`/`--out`
belong to the zenoh profile's `--ou` form only). It sets the subject itself
(`O=vishnefske-edge, OU=device, CN=<id>`), copies no extensions from the CSR,
writes the certificate to `/persist/edge-ca/bundles/<id>/<id>.crt` (and
`issued/<id>.crt`) inside the root-only `/persist/edge-ca`, prints only status
lines, and restarts the broker. So the signer cannot read the certificate
itself, and `--backend` would issue a certificate for all of `edge.>` and
`cmd.>`. Hence a root-owned wrapper that runs only the device form and prints
the certificate.

The wrapper's exit codes, and what the signer posts:

| Exit | Meaning | Console |
| --- | --- | --- |
| 0 | issued | `issued` |
| 3 | issued, then edge-ca failed (broker sync) | `issued`, with a note |
| 1 | edge-ca did not issue | `failed` |
| 2 | wrapper refused the arguments or the CSR | `failed` |
| 4, other, or the signer's own timeout | outcome unknown | not posted; stays `signing` |

The wrapper limits edge-ca with `timeout` (`ISSUE_TIMEOUT`, 240 s). The
signer's own limit (`SIGNER_ISSUE_TIMEOUT`, 600 s) is only a backstop: killing
`sudo` cannot stop the root wrapper, so it counts as unknown, never `failed`.

Run the signer as an unprivileged user, for example `signer`, never as root.
The signer refuses an `ADMIN_URL` that is not `https://` (except localhost) and
does not follow redirects, so its token goes only to the console.

**NixOS (the Wyse).** Copy `edge-ca-signer.py` and `edge-ca-issue-device` next
to the host config in the NixOS repo and import a module like this. Packaging
the wrapper puts it in the Nix store (owned by root, read-only) and replaces
its `TOOL_PATH` with store paths, since `openssl` is not in
`/run/current-system/sw/bin` there. A systemd unit's `PATH` on NixOS lacks
`/run/wrappers/bin`, so the signer is given the absolute `sudo` path.

```nix
{ lib, pkgs, ... }:
let
  issueDevice = pkgs.writeScript "edge-ca-issue-device" (builtins.replaceStrings
    [ "TOOL_PATH=/run/current-system/sw/bin:/usr/sbin:/usr/bin:/sbin:/bin" ]
    [ "TOOL_PATH=${lib.makeBinPath (with pkgs; [ openssl coreutils util-linux gnugrep ])}" ]
    (builtins.readFile ./edge-ca-issue-device));
in
{
  users.users.signer = { isSystemUser = true; group = "signer"; };
  users.groups.signer = { };

  # The one command the signer may run as root. Never edge-ca itself:
  # `edge-ca issue *` would allow --backend, and other subcommands.
  security.sudo.extraRules = [{
    users = [ "signer" ];
    commands = [{ command = "${issueDevice}"; options = [ "NOPASSWD" ]; }];
  }];

  systemd.services.edge-ca-signer = {
    description = "Sign the admin console's queued CSRs with the edge CA";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    path = [ pkgs.openssl ];
    environment = {
      SIGNER_SUDO = "/run/wrappers/bin/sudo";
      SIGNER_WRAPPER = "${issueDevice}";
    };
    serviceConfig = {
      User = "signer";
      Group = "signer";
      EnvironmentFile = "/etc/edge-ca-signer.env"; # ADMIN_URL, SIGNER_TOKEN; root:root 0600
      StateDirectory = "edge-ca-signer"; # /var/lib/edge-ca-signer, 0700: journal and CSRs
      StateDirectoryMode = "0700";
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./edge-ca-signer.py}";
      Restart = "always";
      RestartSec = 15;
    };
  };
}
```

After `nixos-rebuild`, `sudo -l -U signer` shows the wrapper's store path;
check that its `TOOL_PATH` line names `/nix/store/...` directories. If that
line in the file was edited, `replaceStrings` silently does nothing.

`/etc/edge-ca-signer.env` (root:root, mode 0600; systemd reads it as root):

```
ADMIN_URL=https://admin.<SITE_HOST>
SIGNER_TOKEN=your-signer-token
POLL_SECONDS=15
# defaults:
# SIGNER_JOURNAL=/var/lib/edge-ca-signer/journal.json   (written mode 0600)
# SIGNER_CSR_DIR=/var/lib/edge-ca-signer/csr            (must match CSR_DIR in the wrapper)
# SIGNER_SUDO=/run/wrappers/bin/sudo
# SIGNER_WRAPPER=/usr/local/bin/edge-ca-issue-device
# SIGNER_ISSUE_TIMEOUT=600
```

**Elsewhere** (plain sudoers): install both files root-owned in a root-owned
directory, allow only the wrapper, and set `SIGNER_SUDO=/usr/bin/sudo`:

```sh
install -o root -g root -m 0755 admin/signer/edge-ca-signer.py /usr/local/bin/edge-ca-signer
install -o root -g root -m 0755 admin/signer/edge-ca-issue-device /usr/local/bin/edge-ca-issue-device
echo 'signer ALL=(root) NOPASSWD: /usr/local/bin/edge-ca-issue-device' > /etc/sudoers.d/edge-ca-signer
```

`edge-ca-issue-device <id> <csr>` accepts exactly an identity matching
`^[a-z0-9][a-z0-9-]{0,62}$` and a CSR file directly in
`/var/lib/edge-ca-signer/csr/`. It reads the CSR with the caller's own rights
(so a symlink cannot make root read another file), checks its signature, runs
`edge-ca issue <id> <copy>` under `timeout`, and prints the certificate. Its
settings (`TOOL_PATH`, `EDGE_CA`, `CSR_DIR`, `BUNDLES`, `ISSUE_TIMEOUT`) are
constants at the top of the file.

Watch it work with `journalctl -fu edge-ca-signer` (or `--once` for a single
pass, run as the signer user with the same environment; do not put the token
on a command line, where `ps` shows it).

The signer refuses, and reports as `failed`, a CSR that is not one PEM block,
whose self-signature does not verify, whose subject is not exactly one RDN
`CN=<id>`, or that carries any attribute (requested extensions included).
After signing it checks that the certificate is `CN=<id>,OU=device` for the
CSR's public key.

## Dex or any OIDC provider

Set `OIDC_ISSUER` (for example `https://auth.vishnefske.com`, trailing slash dropped) to use Dex or
another provider instead of Keycloak. It is the `iss` the ID token and the introspection result must
carry, and it wins over `KEYCLOAK_URL` and `KEYCLOAK_REALM` when both are set. Without it nothing
changes: the Keycloak realm URL and its `protocol/openid-connect` paths are used.

The endpoints default to Dex's layout, with no `/realms` and no `protocol/openid-connect`:

| Endpoint | Default | Override |
| -------- | ------- | -------- |
| authorization | `${OIDC_ISSUER}/auth` | `OIDC_AUTH_URL` |
| token | `${OIDC_ISSUER}/token` | `OIDC_TOKEN_URL` |
| introspection | `${OIDC_ISSUER}/token/introspect` | `OIDC_INTROSPECT_URL` |

In Dex, register a static client `admin` (id `OIDC_CLIENT_ID`, secret `OIDC_CLIENT_SECRET`) with the
redirect URI `https://admin.<SITE_HOST>/auth/callback`. Dex puts the client id in `aud` and may omit
`azp`; that is accepted when `aud` is exactly the client. The owner check still needs `email` and
`email_verified: true` in the ID token, which Dex takes from its connector (GitHub, for one).

Enrolment (`POST /api/enroll`) needs the introspection endpoint, so Dex must have token
introspection enabled and the `admin` client must be allowed to call it.

## Keycloak and Grafana

- Keycloak client `admin` (confidential), redirect
  `https://admin.<SITE_HOST>/auth/callback`. Only `OWNER_EMAIL` with a verified
  email gets in. The login uses PKCE (S256) and a nonce; you can set the
  client's *Proof Key for Code Exchange Code Challenge Method* to `S256` so
  Keycloak requires it. The callback refuses an ID token whose `iss` is not the
  realm, whose `aud` lacks `admin` (or whose `azp` is another client), that has
  expired, or whose `nonce` is not this login's.
- When Keycloak refuses the authorization request itself it redirects to the
  callback with `error` and no code (RFC 6749 4.1.2.1). The page then names that
  error code — "Sign-in was refused by the identity provider (invalid_scope)" —
  and the server logs the code and whether the state matched. A scope the client
  does not allow shows up as `invalid_scope`: check the `admin` client's
  optional/default client scopes (`openid`, `email`, `profile`). Only the code is
  shown, never Keycloak's `error_description`, which comes through the browser.
- Keycloak client `grafana` (confidential), redirect
  `https://grafana.<SITE_HOST>/login/generic_oauth`. The owner gets the Admin
  role, and other Keycloak users get Viewer.
- Grafana runs in the cluster (`apps/vishnefske/monitoring.yaml`). Its dashboard
  is `apps/vishnefske/grafana/pubsub.json`, uid `pubsub`. Panels 1 to 4 are
  embedded in the console.

## Local smoke test

```sh
cd admin/app
PORT=8080 PUBLIC_URL=http://localhost:8080 OWNER_EMAIL=you@example.com \
  OIDC_CLIENT_SECRET=x SESSION_SECRET=dev SIGNER_TOKEN=s METRICS_TOKEN=m \
  NATS_MONITOR_URL=http://localhost:8222 DATA_DIR=./_data node server.js
```

Without a NATS monitor the channels page shows "unavailable" and the rest still
works. Login needs a Keycloak client that allows the local callback.

## Tests

No npm and no network: the tests bring their own fake Keycloak, NATS monitor,
mw-pki, console and edge-ca, and make keys and CSRs with the `openssl` CLI.

```sh
node --test admin/app/*.test.js                       # from the repo root (Node 22)
(cd admin/signer && python3 -I -m unittest -v)        # Python 3 stdlib
```

The server tests cover the PKCE/nonce login, the ID-token checks and a refused
authorization request (the error code is reported, a hostile one is not), POST
logout, the pending → claim → result queue, cancel, `/api/enroll` and its
refusals, every enrolment profile (the `tool-<id>` forms `mw-pki` would refuse,
inference from the CN, an unknown profile, the `ROUTER_NAMES` allowlist for the
CN and each SAN, a bad `dns`, and the argv `mw-pki server` is given), the enrol
rate limit and `X-Forwarded-For` trust, `request_id`
retries, audit rotation and which denials are audited, non-object JSON bodies,
a corrupt `requests.json`, and that no token or secret reaches the log. The
signer tests cover the CSR subject and extension checks, claim before sign, the
journal retry, every wrapper outcome (issued, sync failed, refused, timeout,
no or wrong certificate), redirects, the `ADMIN_URL` rule, and the wrapper's
argument checks (the real wrapper, its constants pointed at a temp dir).
