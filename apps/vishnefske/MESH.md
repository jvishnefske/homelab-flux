# Mesh router (mTLS zenohd behind an HAProxy front end)

`mesh-zenohd` (in `mesh/`) is a Zenoh router for the lathes' KD240
boards, operator tools and, later, the browser. A default-deny ACL
maps each connection to a role.

| endpoint | who | auth |
|---|---|---|
| `tls/mesh.updates.<SITE_HOST>:443` | KD240 routers (`kd240-<id>`), tools (`tool-<id>`) | a client certificate chaining to the mesh **root**, checked by the HAProxy sidecar: a board needs only that, a tool also needs its CN in `mesh/operators.lst` |
| `wss://updates.<SITE_HOST>/mesh` | browser (web client, W4c) | none: the ACL's `browser` subject is the only gate. **Not enabled** (`mesh/ws.yaml`) |

On the tls endpoint, Traefik passes the TLS stream through by SNI
(`IngressRouteTCP`, no termination). The pod's **HAProxy sidecar** then
terminates mutual TLS and hands the session to zenohd. On the ws endpoint,
Traefik ends TLS and forwards plain ws to port 8000, straight to zenohd.
zenohd accepts any request path there, so no prefix stripping is needed.
`/zenoh` on the same host belongs to the release channel's router
(`updates.yaml`).

## The front end

zenohd does **no TLS at all** any more. The pod runs two containers:

| container | listens | what it does |
|---|---|---|
| `haproxy` | `:7447` | terminates the mesh's mutual TLS with the router's **RSA key inside the Wyse's TPM**, requires a client certificate that chains to the mesh **root** through the issuing CA, and routes by the certificate's CN |
| `zenohd` | `tcp/127.0.0.1:7448`, `unixsock-stream//run/mesh/zenohd.sock`, `ws/0.0.0.0:8000` | the router. Its ACL reads the **link protocol**, so the listener a session arrived on *is* its role |

HAProxy routes:

- CN starts `tool-` **and** is a line of `mesh/operators.lst` → the unix
  socket → zenohd's `tool` subject;
- CN starts `kd240-` → loopback tcp → zenohd's `kd240` subject;
- anything else (a `tool-` CN not on the allowlist, a CN of neither
  shape, no certificate, a certificate under another root) → dropped at
  the front end.

Two things follow, and both are improvements over the previous
arrangement:

- **The CN is no longer a zenohd concern.** `zenohd.json5` has no
  `cert_common_names` at all. It used to, and because a `tool-<id>`
  certificate also matched the CN-less `kd240` subject, operators silently
  inherited the board rules — including a put on `app/proc/*/state`. A tool
  now arrives on the unix socket, matches only the `tool` subject, and gets
  exactly `p-tool`.
- **A certificate in no list is refused, not demoted.** Under CA-trust
  admission a mesh-CA certificate whose CN was in no list became an
  ordinary board. Now HAProxy requires the CN to name a role, so it is
  refused at the handshake.

Both containers run as uid 65532, because `connect(2)` on a unix socket
needs write permission on it and zenohd creates the socket `0755`.

### Why the router key is RSA, and why 2048

The spike that cleared this design measured two things that fix the key:

- **OpenSSL 3's `pkcs11-provider` cannot sign with a token EC key.** It
  fails inside `EVP_DigestSignUpdate` and then **segfaults**: `CKM_ECDSA`
  has no multi-part form, and the provider uses the multi-part path. That
  is the same finding middleware's `docs/pki-three-layer.md` records, and
  it is why everything there signs through `cryptoki` instead. So the key
  HAProxy serves with has to be RSA, where `CKM_SHA256_RSA_PKCS` does have
  a multi-part form.
- **The Wyse's TPM only does RSA-2048.** It is a Nuvoton (`NTC`).
  `tpm2_testparms`, which is a read-only capability test, says:

      rsa2048               supported      rsa2048:rsassa-sha256  supported
      rsa3072               UNSUPPORTED    rsa4096                UNSUPPORTED
      ecc256                supported

  RSA-2048 is all the hardware offers, so that is what the key is
  (`ROUTER_KEY_BITS` in `mesh/provision.yaml` overrides it on a box with a
  better TPM). TPM 2.0 only mandates RSA-2048; larger moduli are optional
  and most discrete chips skip them.

HAProxy is given the key as a **PKCS#11 provider URI**, not as a key file:
`chain.pem` holds only certificates and the companion `chain.pem.key` holds
the URI (`ssl-load-extra-files key` is what makes HAProxy look for it).
`C_WrapKey` on that key returns `CKR_KEY_UNEXTRACTABLE` and
`C_GetAttributeValue(CKA_PRIVATE_EXPONENT)` returns
`CKR_ATTRIBUTE_SENSITIVE`; the private half never exists outside the TPM.

Two measured details about that file, both of which cost a day if guessed:

- Its body is **DER**, not the URI in base64:
  `SEQUENCE { VisibleString "PKCS#11 Provider URI v1.0", UTF8String <uri> }`.
  The PEM label `PKCS#11 PROVIDER URI` is the pkcs11 provider's, not
  libcrypto's — with the provider inactive HAProxy says
  `'chain.pem.key' is present but cannot be read or parsed`, which is a
  useful way to tell the two failures apart.
- It is **not** produced by the provider's own encoder
  (`pkcs11-module-encode-provider-uri-to-pem`): that re-derives the URI from
  the token and drops `pin-source`, which leaves HAProxy waiting on a PIN
  prompt and never listening. `mesh/provision.yaml` builds the PEM from its
  own URI string with `openssl asn1parse -genconf`.

### Every refused connection still costs a signature

The spike measured the PKCS#11 call count per handshake, and the result
shapes `haproxy.cfg`: a full handshake is 1 token signature, a **resumed**
handshake is **0** PKCS#11 calls of any kind — and a connection that is
about to be refused (no certificate, wrong root, a CN on no list) is
**still 1**, because HAProxy signs CertificateVerify before it can look at
the client's certificate.

So an unauthenticated peer can saturate a 10–50 signature/second TPM just
by connecting. Traefik passes the stream through by SNI, so every
connection arrives from one pod IP and a per-source limit would throttle
all the boards together; the frontend therefore carries a frontend-wide
`rate-limit sessions 10`, which delays rather than drops. Real traffic is a
handful of links that stay open, so 10 new sessions a second is far above
normal and far below what hurts.

### Session resumption is load-bearing

This TPM signs 10–50 times a second. A **full** TLS 1.3 handshake costs one
of those signatures; a **resumed** one costs none. `mesh/haproxy.cfg`
therefore keeps sessions resumable for a day (`tune.ssl.lifetime 86400`,
`tune.ssl.cachesize 20000`) and deliberately does **not** set
`no-tls-tickets` — that absence is the setting. Timeouts are long
(`timeout client/server 1h`, `timeout tunnel 24h`) because zenoh links are
meant to stay up; zenoh's own keepalive is a few seconds, well inside them.
The readiness and liveness probes are plain `tcpSocket` connects, which
complete no handshake and so never touch the key.

## Status: enabled, waiting for the root ceremony

`mesh` is in `kustomization.yaml`, so Flux deploys the router. zenohd is the
public `eclipse/zenoh` 1.10.1 image (the version `check.sh` passed), pinned
by digest and started as `/zenohd` directly. `haproxy` and the PKI Job run
Nix-built images from the vishnefske.com repo (`vishnefske/mesh-haproxy`,
`vishnefske/mesh-pki`), preloaded on the Wyse by its NixOS config like every
other site image.

**The expected live state today is "waiting".** Nothing is enrolled on the
mesh, the router has never started, and the issuing CA on the Wyse is still
the self-signed `zenoh-ca`. Until John runs the root ceremony
(middleware `docs/pki-three-layer.md`, section 4):

- Job `mesh-pki` logs `waiting for the root ceremony
  (docs/pki-three-layer.md): the issuing CA in /etc/mesh/ca/ca.crt is still
  self-signed` and exits 0. It never issues under the old root.
- ConfigMap `zenohd-tls` does not exist, so the router pod stays in
  `ContainerCreating` (see [When the chain is missing, it looks like a TLS
  fault](#when-the-chain-is-missing-it-looks-like-a-tls-fault)).

After the ceremony installs the chain on the Wyse, the next CronJob run (or
`just mesh-pki`) issues the router certificate, writes `zenohd-tls`, rolls
the pod, and the router comes up. No step needs a human in the cluster.

Three other things must be in place, and the first two are a **Wyse
rebuild**, not a Flux change:

1. **The two new images must be preloaded.** `vishnefske/mesh-haproxy` and
   `vishnefske/mesh-pki` are Nix-built and run `imagePullPolicy: Never`,
   like every other site image, so they reach the node through
   `scripts/deploy-site.sh` in the nixos repo (which rebuilds both hosts and
   imports the tarballs) and that script's automerge PR sets the tags here.
   Until it has run, the router's `haproxy` container and the Job's pod sit
   in `ErrImageNeverPull`. They have to be built rather than pulled: no
   upstream haproxy image ships OpenSSL 3's pkcs11-provider and
   tpm2-pkcs11, and without both the router's key could not stay in the TPM.
2. The Wyse must have been rebuilt with the NixOS change that creates
   `/persist/mesh-router/tpm2-pkcs11` (`modules/edge-ca.nix`). The Job's
   `hostPath` is `type: Directory`, so without it the pod cannot start —
   deliberately, because a missing store is a misconfiguration and not a
   state to paper over.
3. The DNS records (see [DNS](#dns)), including a LAN answer for
   `mesh.updates.<SITE_HOST>`, because boards on the LAN dial that name.

The order is: middleware (`mw-pki` must accept the router's RSA request) →
vishnefske.com (the two images, with the middleware input bumped) → nixos
(`modules/edge-ca.nix`, then `scripts/deploy-site.sh`) → the root ceremony.
Nothing here breaks if the order slips: the router has never served, so
every intermediate state is the same inert one.

`ws.yaml` (the browser listener) stays commented out in
`mesh/kustomization.yaml` until the web client is ready.

To move to another zenohd, run `check.sh --acl` with it first: the ACL's
semantics are zenohd's.

### When the chain is missing, it looks like a TLS fault

Item 1 is not hypothetical, and the way it presents is misleading enough
to write down. With `zenohd-tls` absent the pod stays in
`ContainerCreating` indefinitely —

```
Warning  FailedMount  3m50s (x3410 over 4d19h)  kubelet
  MountVolume.SetUp failed for volume "tls" : configmap "zenohd-tls" not found
```

— so `endpoints/mesh-zenohd` is empty. But k3s runs Traefik with
`--providers.kubernetescrd.allowEmptyServices=true`, so the
`IngressRouteTCP` is still published: the SNI is accepted, there is no
backend to dial, and the connection closes right after the ClientHello.
From outside that is indistinguishable from a certificate problem:

```
$ openssl s_client -connect mesh.updates.<SITE_HOST>:443 \
    -servername mesh.updates.<SITE_HOST>
...no peer certificate available...
...unexpected eof while reading...
```

and `mwctl --zenoh tls/mesh.updates.<SITE_HOST>:443` just says "Unable to
connect". Nothing in the mesh CA, the router cert, the ACL or the route is
at fault, and there are no router logs to read because the process has
never run.

Flux is no help here: a Deployment that references a missing ConfigMap
*applies* cleanly, so the `apps` Kustomization reports
`ReconciliationSucceeded` while the router is down. The failure is at
kubelet mount time, which Flux never observes.

So before suspecting the certificates, check in this order:

```
kubectl -n vishnefske get pods -l app=mesh-zenohd       # Running, 2/2?
kubectl -n vishnefske get configmap zenohd-tls          # does it exist?
kubectl -n vishnefske logs job/mesh-pki                 # "waiting for the root ceremony"?
kubectl -n vishnefske get endpoints mesh-zenohd         # any address?
kubectl -n vishnefske describe pod -l app=mesh-zenohd   # FailedMount?
kubectl -n vishnefske logs deploy/mesh-zenohd -c haproxy
kubectl -n vishnefske logs deploy/mesh-zenohd -c zenohd
```

An empty `endpoints` means the problem is below the router, not in its
TLS. The usual cause is that the ceremony has not happened yet, and
`logs job/mesh-pki` says so in one line.

## Certificates

Three layers, and **clients trust the root alone**. The model, the tools
and the production ceremony are in middleware's
[`docs/pki-three-layer.md`](https://github.com/jvishnefske/middleware/blob/main/docs/pki-three-layer.md);
this is only what the cluster does with them.

| Layer | Key | Lives in |
|---|---|---|
| Root | EC P-384, non-extractable | an offline SoftHSM token on `equus`, used only from an air-gapped ceremony container |
| Issuing CA | EC P-256, label `zenoh-ca` | the Wyse's TPM, token `edge-ca`, store `/persist/edge-ca/tpm2-pkcs11`. Certified by the root, `CA:TRUE pathlen:0` |
| Router leaf | RSA-2048, label `router` | the Wyse's TPM, its **own** token `mesh-router`, store `/persist/mesh-router/tpm2-pkcs11` |
| Board / tool leaves | EC P-256 | boards: the SecureChip; operators: `mwctl key new --pkcs11` |

A holder's `cert` is therefore a **chain**: its own certificate, then the
issuing CA. Its `ca` is the **root**. That is the layout
`mwctl --zenoh-tls-dir D` and the KD240's `MW_ZENOH_TLS_DIR` read (`ca`,
`cert`, `key`, no file extensions).

### The router's certificate, issued in the cluster

`mesh/provision.yaml` is the whole of it: Job `mesh-pki` runs once per spec
change and CronJob `mesh-pki-renew` runs the same script at 04:17 daily.
What the script does, in order:

1. Refuses to go on unless `/persist/edge-ca/zenoh/ca.crt`'s first
   certificate is **not** self-signed and verifies under
   `/persist/edge-ca/zenoh/root.crt`. Otherwise: one `waiting for the root
   ceremony` line and exit 0.
2. Exits 0 if the published chain already verifies under the root as a
   server, carries SAN `mesh.updates.<SITE_HOST>`, and has more than a
   third of its 90 days left. So it is idempotent, and renewal happens at
   two thirds of the lifetime.
3. Generates the router token's PIN if Secret `mesh-router-pin` does not
   exist, and stores it there. The PIN is never printed and never leaves
   the cluster. Losing the Secret costs a new router key and one pod roll —
   not re-enrolment, because clients trust the root and not this key.
4. Creates token `mesh-router` and an RSA key `router` in it
   (`tpm2_ptool`), if absent.
5. Makes the certification request with `openssl req` through
   `pkcs11-provider`. It is self-signed by the token key, which is the
   proof the TPM holds the private half. The script ignores `openssl`'s
   exit status here and gates on `openssl req -verify` instead: measured,
   openssl writes a complete and valid CSR and *then* crashes in
   `OPENSSL_cleanup` tearing the PKCS#11 session down, inside the module
   rather than the provider. The verify is the property that matters.
6. Has `mw-pki server --key zenoh-ca` sign it through the TPM, with SANs
   `mesh.updates.<SITE_HOST>`, `mesh-zenohd.vishnefske.svc` and
   `mesh-zenohd.vishnefske.svc.cluster.local`. `mw-pki` writes the
   subject, SANs, EKU and `CA:FALSE` itself; nothing the request asks for
   but its public key is carried over.
7. Verifies the result under the root with `-x509_strict -purpose
   sslserver`, refuses to publish if any private key is in what it would
   write, then writes ConfigMap `zenohd-tls` (`ca`, `chain`, `key`) and
   rolls the Deployment.

`zenohd-tls` is a **ConfigMap, not a Secret**, because it holds no private
key: `ca` is the root certificate, `chain` is the router's certificate plus
the issuing CA, and `key` is a PKCS#11 URI naming the TPM key with
`pin-source` pointing at the mounted Secret. There is nothing in it to
leak. `ansible/cluster.yml` no longer carries or verifies it.

The Job's RBAC is the whole of its power: write `zenohd-tls`, read and
create `mesh-router-pin`, `get`/`patch` Deployment `mesh-zenohd`. It can
read no other Secret. The issuing CA's PIN reaches it as env from Secret
`admin`, the same value the admin pod uses.

### Boards and tools

- **A board** makes its own key and CSR. `mwctl enroll` calls the admin
  server's `POST /api/enroll`, which only the owner's verified Keycloak
  account may call (ADMIN-TPM.md) and which signs through the TPM's
  `zenoh-ca`. The board is then admitted by its chain to the root and a
  `kd240-<id>` CN. **Nothing to do in this repo**: no PR, no pod roll.
- **An operator** needs a PR: add the `tool-<id>` CN to
  `mesh/operators.lst`, one per line. The ConfigMap generator
  hash-suffixes the name, so merging it rolls the router pod and drops
  every open link; the boards reconnect. An empty allowlist locks every
  operator out, which is the safe direction.
- Client certs carry the clientAuth EKU; the router's carries serverAuth
  and SAN `mesh.updates.<SITE_HOST>`, which must equal the host in the
  locator exactly, the `HostSNI` in `mesh/zenohd.yaml`, and the admin
  server's `ROUTER_NAMES`.
- **Revocation is by expiry only.** There is no CRL and no OCSP. Leaves
  last 365 days (the router's 90). To cut one off sooner: drop the CN from
  `operators.lst` for an operator (a PR and a roll), or rotate the issuing
  CA and re-enrol for a board.
- Ids are not credentials, and this repo is public. Use opaque ids.

## DNS

- `mesh.updates.<SITE_HOST>`: an A record, plus `CAA 0 issue ";"` and
  `CAA 0 issuewild ";"` on that **same name**. zenoh-link-tls adds the
  public webpki roots to a client's trust store, with no way to turn that
  off. The CAA records forbid any public CA from issuing for the name.
  Without DNSSEC, CAA is a mitigation, not a guarantee.
- `updates.<SITE_HOST>` already exists for the release channel.
- The LAN has no hairpin NAT. A KD240 on the bench needs a split-horizon
  entry for `mesh.updates.<SITE_HOST>` that points to a Traefik node: the
  Wyse (192.168.1.143) or the APU2 (192.168.1.185); Traefik answers on both
  and routes to the router pod on the Wyse.

## ACL (`mesh/zenohd.json5`)

The default is deny. Keys under `@mw` are verbatim: `*` and `**` never
match the `@mw` chunk, so the rules name `@mw/node/*/sys/...` literally.
A rule covers a message only if the rule's key includes the message's
key. A wide query such as `@mw/node/**` is not covered by a narrow allow,
and gets nothing.

Subjects are now **link protocols**, not certificate names:

```
{ id: "kd240",   link_protocols: ["tcp"] }                # loopback, from haproxy
{ id: "tool",    link_protocols: ["unixsock-stream"] }    # the socket, from haproxy
{ id: "browser", link_protocols: ["ws"] }                 # plain ws, from Traefik
```

| role | may | may not |
|---|---|---|
| `kd240` | declare queryables on `@mw/node/*/sys/**`, be queried there and reply; put `app/proc/*/state`, `app/telemetry/**`; receive tools' subscriptions to those keys (`kd-subscribers`) | query anything; `app/unit/**` writes; `sys/trust/claim`; subscribe |
| `tool` | query the per-node keys below; see queryables and replies; subscribe to and receive `app/proc/*/state`, `app/telemetry/**` | bare `sys/*`; `sys/trust/claim`; `sys/log` or any unlisted key; **any put at all**, `app/proc/*/state` included |
| `browser` | probe only: query `sys/info`, `sys/manifest`, `sys/manifest/cm`, `sys/trust/info` (per node) | everything else: `loader/*`, `payload/*`, `fw/*`, `trust/claim`, `app/**`; any put |

The tool keys (all `@mw/node/*/…`) are `sys/info`, `sys/board`,
`sys/manifest`, `sys/manifest/cm`, `sys/peers`, `sys/trust/info`,
`sys/payload/{status,binding,start,stop,bind}`,
`sys/loader/{begin,chunk,commit}` and
`sys/fw/{begin,chunk,commit,reboot,confirm,abort}`.

`kd-subscribers` is not optional. A KD240 links router-to-router, and a
router forwards a put only to subscribers it has been told about, so a
tool's subscription has to be allowed *out* to the board's link or the
publishing side gets nothing. That was measured
([Findings](#findings-zenohd-1101-eclipse-zenoh-1101)) and it still holds.

The browser only probes and never signs; deploys go through mwctl with a
tool cert. `sys/trust/info` is there for the autoprobe (W4c), which shows
a device's trust state. It is read only and public: a public key and a
counter, and posix-node answers it in every trust state.

`sys/trust/claim` stays local to the board, and so do remote operator
commands (`app/proc/*/cmd`, `/program`). `app/telemetry/**` is a
placeholder: no such key exists yet.

## What clients must do

- **Present the chain.** `cert` must be the leaf **followed by the issuing
  CA**, and `ca` must be the **root**. A leaf on its own is refused: the
  front end has only the root and cannot build the path.
- **Per-node keys only.** Declare and query `@mw/node/<zid16>/sys/<key>`.
  middleware's responder already declares both the bare key and the
  per-node key. The bare declaration is dropped here, and so is a query on
  bare `sys/info`, so a `Target::Any` request without a node gets nothing
  remotely. Over the mesh:
  - mwctl: `mwctl --zenoh tls/mesh.updates.<SITE_HOST>:443 --zenoh-tls-dir D info --node <zid16>`
  - The node is required. `mwctl scout` is multicast-only and refuses
    `--zenoh`.
- **A prefix queryable works too.** One declaration of
  `@mw/node/<id>/sys/**`, as the RT1050 firmware makes, is visible and
  answers the listed keys. The unlisted keys still never reach it.
- **The KD240 links router-to-router.** Its zenohd gets a second
  endpoint, `connect: tls/mesh.updates.<SITE_HOST>:443`, with
  `transport.link.tls` set to `root_ca_certificate` (the root),
  `connect_certificate` (leaf + issuing CA), `connect_private_key` and
  `enable_mtls: true`. Its own listener stays on loopback.
- **Device errors arrive as errors.** A device's error reply (for example
  `Denied`) reaches the asker. It is not turned into a timeout.

## Checking the config (`mesh/check.sh`)

The check runs `mesh/zenohd.json5` and `mesh/haproxy.cfg` together in a
real zenohd and a real HAProxy on loopback, with a throwaway three-layer
hierarchy. The live files are never modified.

Prerequisites:

- `zenohd` of the deployed version: `ZENOHD=/path` or on PATH, for example
  `nix build github:jvishnefske/middleware/<rev>#zenohd`;
- `haproxy` >= 3.3: `HAPROXY=/path` or on PATH (`nix shell nixpkgs#haproxy`);
- `openssl`, `curl`, `socat`, `bash`;
- for level 3, a Python with `eclipse-zenoh` of the **same** version as
  zenohd.

```
python3 -m venv /tmp/zv && /tmp/zv/bin/pip install eclipse-zenoh==1.10.1
ZENOHD=./result/bin/zenohd apps/vishnefske/mesh/check.sh                     # level 2
ZENOHD=./result/bin/zenohd apps/vishnefske/mesh/check.sh --acl /tmp/zv/bin/python  # 2 and 3
```

The router key here is a **software** RSA key, not a token key: the config
is identical apart from where the key comes from, and the PKCS#11 path is
proven separately — by the image build in the vishnefske.com repo and by
middleware's `mesh-pki` CI job, both of which serve with a real
non-extractable SoftHSM key.

The two levels:

- **Level 2:** both configs load (a bad ACL makes zenohd exit; a bad
  haproxy config makes `haproxy -c` fail), and the front end behaves: a
  three-layer client chain completes TLS 1.3 and verifies to the root at
  depth 2; `tool-t1` reaches the **unix socket** and `kd240-t1` the **tcp**
  backend; a `tool-` CN not on the allowlist, a CN of neither shape, no
  certificate, a leaf without its intermediate, and a certificate under
  another root are all refused; a session resumes; the ws listener upgrades
  on any path with no cert.
- **Level 3:** `mesh/acl_test.py` through the front end, run twice: once
  with the devices as clients of the router, and once behind a second
  zenohd that links to it router-to-router with `kd240-t1`, the KD240's
  way.

Only `tool-t1` is added to a copy of `operators.lst`, and level 3 also adds
the `observer-t1` subject to a copy of the ACL. That needs `rules: [`,
`subjects: [` and `policies: [` alone on their lines in `zenohd.json5`.

Environment variables:
- `CONF=<file>` checks another copy of `zenohd.json5`;
  `HACONF=<file>` another copy of `haproxy.cfg`.
- `WORK=<dir>` sets the work directory. It must be absent or empty, and
  only what the script made is removed.
- `KEEP=1` keeps the work directory, including `zenohd.log` with the
  ACL's decisions at trace level (`is unauthorized to`) and
  `haproxy.log`. That zenohd log also holds the per-key permission cache
  lines, so the count is not a count of dropped messages.

### Findings (zenohd 1.10.1, eclipse-zenoh 1.10.1)

**Carried over from the CN-list arrangement, and still believed:** the ACL
semantics below were measured on 2026-11-20 against a real zenohd with
75/74 cases passing. What changed since is *which subject* a session
matches (a link protocol now, not a CN) and that the front end refuses
what it used to demote. The rule bodies are untouched, and `check.sh --acl`
re-runs every case against the new topology — run it before trusting this
section.

1. **Handshakes** (now HAProxy's, not zenohd's).
   - A leaf with its issuing CA, against the root, completes TLS 1.3 and
     verifies at depth 2.
   - A leaf **alone** is refused: the front end holds only the root.
   - No client certificate, a certificate under another root, a `tool-` CN
     not on the allowlist, and a CN of neither shape are all refused.
   - The spike that cleared this measured the same four refusals plus the
     CN routing against HAProxy 3.3.17 with a non-extractable PKCS#11 key.
2. **ws** upgrades on `/mesh` with no cert. Any path is accepted.
3. **Error replies: delivered.** A device's `reply_err` reaches the asker,
   for a per-node query and for `@mw/node/*/…`, in both topologies. The
   reply rules (`kd-replies` ingress, `asker-see` egress) on the queried
   key cover error replies too, so a device's `Denied` surfaces as an
   error, not a timeout.
4. **Bare against per-node keys: as the blueprint said.**
   - A query on bare `sys/info`, from a tool or from the browser, gets
     nothing. With the ACL off, it gets an answer.
   - `@mw/node/<id>/sys/info` gets an answer, and `@mw/node/*/sys/info`
     gets one from every device.
   - `@mw/node/**` gets nothing. With the ACL off, it gets every key,
     `trust/claim` included.
5. **Router-to-router lost publications (fixed): `kd-subscribers`.**
   - Under the blueprint's ACL, queries, replies and error replies worked
     with the devices behind a KD240 router, but a device's put on
     `app/proc/*/state` never reached a subscribed tool.
   - The cause: the router dropped the tool's `Declare Subscriber (egress)`
     to the KD240 link, and a router forwards a put only to subscribers it
     knows about. With the devices as direct clients it worked, because a
     client sends its puts to the router regardless.
   - The fix: allow egress `declare_subscriber` on the publishable keys
     toward `kd240`.
6. **Devices can't query each other through the mesh.** `kd240` has no
   query ingress. Sessions behind the same KD240 router talk locally, which
   is outside this ACL.
7. **Denies.**
   - `app/unit/**` puts, in both directions, are dropped.
   - `app/proc/*/cmd` puts from a tool or the browser never reach a device.
   - A tool's put on `app/proc/*/state` no longer reaches anything either:
     it used to be let in through the `kd240` subject, which a tool matched
     by accident. That accident is gone.
   - The browser receives no state, and its put on `state` never reaches a
     tool.
   - A session's own puts reach that session's own subscribers inside the
     session. The router never sees them, so the test counts only other
     sessions' payloads.

Each put is checked against `observer-t1`, a subject `check.sh` adds for
the test alone and that may receive `app/**`. Without it, a denied put
would have nobody permitted to receive it, and the case could never fail.

Mutations (`CONF=` copies) fail as they should:
- `deny-unit-writes` deleted and `kd-publish` widened to `app/**`: the
  device's `cmd`, `program` and `unit` puts reach the observer in client
  mode. Behind a router they still don't, because the cloud never lets
  those subscriptions out to the KD240 (`kd-subscribers`), so its router
  never forwards them. That is a second, real barrier.
- A typo in a `tool-query` or `ws-query` key fails that key's case.
- `loader/begin` and `payload/start` put back into `ws-query`, with
  `trust/info` taken out: the three matching ws cases fail in both modes.

## Risks

- **A link outlives its certificate.** `close_link_on_expiration` was a
  zenohd TLS setting, and zenohd no longer does TLS. HAProxy checks
  `notAfter` at the handshake, so an expired certificate cannot get *in* —
  but a link established before expiry stays up, and zenoh's keepalive
  will hold it up indefinitely. Cutting a holder off therefore means
  rolling the router pod (which drops every link), not waiting. This is a
  real regression against the previous arrangement and is worth a
  `hard-stop-after`-style bound if it starts to matter.
- **The ws listener is unauthenticated, so what it can read is public.**
  Anyone who reaches it can read `sys/info`, the manifest, the manifest
  pages (`sys/manifest/cm`) and `sys/trust/info` of any node on the mesh.
  That reveals the node ids, the installed payloads, and each node's
  trust state and public key.

  Nothing else gets through: no loader, payload, firmware or claim key,
  and no put. A ws peer therefore can't take over an upload with
  `loader/begin`, and can't reach the devices' signed control path
  (`payload/start|stop|bind`) at all. Deploys go through mwctl with a
  tool cert. This is one reason ws ships disabled.
- **Session exhaustion.** `max_sessions: 128` is shared by zenohd's
  listeners, and `haproxy.cfg` caps the front end at the same 128 so the
  two agree. `ws.yaml` allows 4 open WebSockets per client IP (Traefik
  `inFlightReq`) plus a rateLimit. Many source IPs can still fill the
  table, and the per-IP limit only sees real client IPs if Traefik's
  Service keeps them (`externalTrafficPolicy: Local`).
- **A CN cannot be bound to a zid16.** Any `kd240-*` certificate under the
  root can declare any node's keys. Closing that needs per-device rules,
  or a front end that maps the CN to a node id.
- **Revocation is by expiry only: no CRL, no OCSP.** A 365-day leaf stays
  good for up to a year.
- **A compromised board certificate is a board.** Admission rests on the
  mesh root and on `/api/enroll` being reachable only by the owner's
  verified Keycloak account, so the admin pod's signing path
  (ADMIN-TPM.md) is the gate for boards. An operator additionally has to
  be named in `operators.lst`, so a stolen tool certificate alone is not
  enough.
- **The NetworkPolicy is untested.** If Traefik's connections don't come
  from the labelled pods, both routes stay closed. The post-deploy check
  would show that.
- **One replica, on the Wyse.** It has to be: the key is in that box's TPM.
  A second router would need its own key and its own token.
- **The router token's PIN exists only in the cluster.** Secret
  `mesh-router-pin` is the only copy. Losing etcd means a new router key
  and one pod roll — cheap, because clients trust the root and not this
  key — but it is worth knowing before a disaster, not during one.

## After the deploy

```
kubectl -n vishnefske logs job/mesh-pki
kubectl -n vishnefske get pods -l app=mesh-zenohd
```

Before the ceremony, expect the Job to say `waiting for the root ceremony`
and the pod to be `ContainerCreating`. After it:

- `openssl s_client -tls1_3 -connect mesh.updates.<SITE_HOST>:443 -servername mesh.updates.<SITE_HOST>`
  with no cert ends in `certificate required`, and the chain it presents
  verifies against the root alone.
- the same with `-cert D/cert -key D/key -CAfile D/ca` for an enrolled
  `tool-<id>` gives `Verify return code: 0` at depth 2.
- `mwctl --zenoh tls/mesh.updates.<SITE_HOST>:443 --zenoh-tls-dir D info --node <zid16>`
  with a connected KD240 answers.
