# Mesh router (mTLS zenohd)

`mesh-zenohd` (in `mesh/`) is a Zenoh router for the lathes' KD240
boards, operator tools and, later, the browser. A default-deny ACL
maps each connection to a role.

| endpoint | who | auth |
|---|---|---|
| `tls/mesh.updates.<SITE_HOST>:443` | KD240 routers (`kd240-<id>`), tools (`tool-<id>`) | client cert from the **Zenoh CA**: a board needs only that, a tool also needs its CN in the ACL |
| `wss://updates.<SITE_HOST>/mesh` | browser (web client, W4c) | none: the ACL's `browser` subject is the only gate. **Not enabled** (`mesh/ws.yaml`) |

On the tls endpoint, Traefik passes the TLS stream through by SNI
(`IngressRouteTCP`, no termination). zenohd then verifies the client cert
against the Zenoh CA, TLS 1.3 only. On the ws endpoint, Traefik ends TLS
and forwards plain ws to port 8000. zenohd accepts any request path there,
so no prefix stripping is needed. `/zenoh` on the same host belongs to the
release channel's router (`updates.yaml`).

## Status: enabled

`mesh` is in `kustomization.yaml`, so Flux deploys the router. It runs
the public `eclipse/zenoh` 1.10.1 image (the version `check.sh` passed),
pinned by digest and started as `/zenohd` directly. It does not depend on
the updates channel or on a preloaded `localhost/mw/zenohd` image. Before
the pod can start, two things must be in place:

1. The Secret `zenohd-tls` (see [Certificates](#certificates)). The
   playbook (`ansible/cluster.yml` `external_secrets`) fails until it
   exists, and the pod waits on it.
2. The DNS records (see [DNS](#dns)), including a LAN answer for
   `mesh.updates.<SITE_HOST>`, because boards on the LAN dial that name.

`ws.yaml` (the browser listener) stays commented out in
`mesh/kustomization.yaml` until the web client is ready.

To move to another zenohd, run `check.sh --acl` with it first: the ACL's
semantics are zenohd's.

### When the Secret is missing, it looks like a TLS fault

Item 1 is not hypothetical, and the way it presents is misleading enough
to write down. With `zenohd-tls` absent the pod stays in
`ContainerCreating` indefinitely —

```
Warning  FailedMount  3m50s (x3410 over 4d19h)  kubelet
  MountVolume.SetUp failed for volume "tls" : secret "zenohd-tls" not found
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

Flux is no help here: a Deployment that references a missing Secret
*applies* cleanly, so the `apps` Kustomization reports
`ReconciliationSucceeded` while the router is down. The failure is at
kubelet mount time, which Flux never observes.

So before suspecting the certificates, check in this order:

```
kubectl -n vishnefske get pods -l app=mesh-zenohd       # Running, 1/1?
kubectl -n vishnefske get endpoints mesh-zenohd         # any address?
kubectl -n vishnefske describe pod -l app=mesh-zenohd   # FailedMount?
kubectl -n vishnefske logs deploy/mesh-zenohd           # a listening line?
```

An empty `endpoints` means the problem is below the router, not in its
TLS. Create the Secret as [Certificates](#certificates) describes and roll
the Deployment.

## Certificates

The mesh CA is a **SoftHSM** token for now, made with middleware's
`scripts/zenoh-pki.sh`. It is separate from the NATS CA; only zenohd
trusts it, so NATS certs cannot connect. Its key is generated on the
token and never leaves it: whoever holds the token directory and its PIN
can issue mesh certificates, so keep both off this repo and backed up
offline. On the operator's machine (in middleware, `MW_PKI_BIN` at its
`mw-pki`):

```
scripts/zenoh-pki.sh token  <pki>                    # once: the token and the CA key
scripts/zenoh-pki.sh ca     <pki>                    # <pki>/ca/ca.crt
scripts/zenoh-pki.sh server <pki> router mesh.updates.<SITE_HOST>   # <pki>/router/{ca,cert,key}
kubectl -n vishnefske create secret generic zenohd-tls \
  --from-file=ca=<pki>/router/ca --from-file=cert=<pki>/router/cert --from-file=key=<pki>/router/key
kubectl -n vishnefske rollout restart deploy/mesh-zenohd     # zenohd never reloads certs
```

Boards and tools:

- **A board** makes its own key and CSR. `just provision` in middleware,
  with `MW_ZENOH_ROUTER=tls/mesh.updates.<SITE_HOST>:443`, `MW_PKI_CA`,
  `MW_PKI_KEY=mw-zenoh-ca` and the token's `env`, signs it through the
  token as `kd240-<node id>` and installs it on the board over USB.
- **A tool** (an operator's machine): `zenoh-pki.sh csr <pki> <name>` then
  `zenoh-pki.sh client <pki> <name> tool-<id>`; its TLS dir is
  `<pki>/<name>`.
- Client certs carry the clientAuth EKU. The router's cert carries
  serverAuth and SAN `mesh.updates.<SITE_HOST>`, which must equal the host
  in the locator exactly.
- `zenoh-pki.sh` names the CA `mw-zenoh-test-ca`. The name is only a
  label; trust is in the key.
- `close_link_on_expiration` drops a link when its cert expires. Client
  and router certs last 365 days, the CA 730.
- A client's TLS dir holds `ca`, `cert` and `key`, with no file
  extensions. That is the layout `mwctl --zenoh-tls-dir` and the KD240's
  `MW_ZENOH_TLS_DIR` read.

The design's TPM CA on the Wyse (`edge-ca init-zenoh`) can replace this
later: issue a new router cert, re-enrol the boards and tools, then swap
the Secret.

## Enrolling and revoking

Zenoh sees only the cert's **CN**. It ignores the OU, so the role is in
the CN. Boards are admitted by the CA, operators by name:

- **A board: nothing to do here.** The `kd240` subject has no
  `cert_common_names`, so that property is a wildcard and the subject
  matches every mTLS link whatever its CN. Admission is trust in the mesh
  CA, and the gate is enrolment: `mwctl enroll` calls the admin server's
  `POST /api/enroll`, which only the owner's verified Keycloak account may
  call (ADMIN-TPM.md). So a new board needs no PR and no pod roll — which
  an ACL edit would force, because the ConfigMap generator hash-suffixes
  the name.
- **An operator: a PR.** Add the `tool-<id>` CN to the `tool` subject in
  `mesh/zenohd.json5`, one per line; the new ConfigMap hash rolls the pod.
  The list must not be empty: the field is a non-empty vec, so zenohd
  rejects `cert_common_names: []`, and dropping the field instead would
  admit every mesh-CA cert as a tool.
- **Revocation is by expiry only.** There is no CRL and no OCSP. Leaf
  certs last 365 days and `close_link_on_expiration` drops a link when its
  cert expires. To cut a cert off sooner, rotate the mesh CA and re-enrol,
  or put an explicit `cert_common_names` list back on the `kd240` subject.
- **Operators also hold the board rules.** A `tool-<id>` cert matches the
  `kd240` subject as well, and across subjects any allow wins (the other
  subject's deny does not veto it), so a tool gets `kd-announce`,
  `kd-queries-in`, `kd-replies`, `kd-publish` and `kd-subscribers` on top
  of `p-tool`'s rules. That is acceptable only because every cert this CA
  issues is the owner's. Notably a tool may now put `app/proc/*/state`.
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

| role | may | may not |
|---|---|---|
| `kd240` | declare queryables on `@mw/node/*/sys/**`, be queried there and reply; put `app/proc/*/state`, `app/telemetry/**`; receive tools' subscriptions to those keys (`kd-subscribers`) | query anything; `app/unit/**` writes; `sys/trust/claim`; subscribe |
| `tool` | query the per-node keys below; see queryables and replies; subscribe to and receive `app/proc/*/state`, `app/telemetry/**`; everything `kd240` may do, because a tool cert matches that subject too | bare `sys/*`; `sys/trust/claim`; `sys/log` or any unlisted key; puts on `app/proc/*/cmd`, `/program`, `app/unit/**` |
| `browser` | probe only: query `sys/info`, `sys/manifest`, `sys/manifest/cm`, `sys/trust/info` (per node) | everything else: `loader/*`, `payload/*`, `fw/*`, `trust/claim`, `app/**`; any put |

A `kd240` cert is any cert from the mesh CA (the subject has no CN list),
so the `kd240` row is the floor for every mTLS link, `tool` included.

The tool keys (all `@mw/node/*/…`) are `sys/info`, `sys/board`,
`sys/manifest`, `sys/manifest/cm`, `sys/peers`, `sys/trust/info`,
`sys/payload/{status,binding,start,stop,bind}`,
`sys/loader/{begin,chunk,commit}` and
`sys/fw/{begin,chunk,commit,reboot,confirm,abort}`.

The browser only probes and never signs; deploys go through mwctl with a
tool cert. `sys/trust/info` is there for the autoprobe (W4c), which shows
a device's trust state. It is read only and public: a public key and a
counter, and posix-node answers it in every trust state.

`sys/trust/claim` stays local to the board, and so do remote operator
commands (`app/proc/*/cmd`, `/program`). `app/telemetry/**` is a
placeholder: no such key exists yet.

## What clients must do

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
  `transport.link.tls` set to `root_ca_certificate`, `connect_certificate`,
  `connect_private_key` and `enable_mtls: true`. Its own listener stays on
  loopback.
- **Device errors arrive as errors.** A device's error reply (for example
  `Denied`) reaches the asker. It is not turned into a timeout.

## Checking the config (`mesh/check.sh`)

The check runs `mesh/zenohd.json5` in a real zenohd on loopback, with
throwaway certs. Those are two CAs: the "zenoh" CA signs the server cert
(SAN `localhost`), `kd240-t1`, `tool-t1` and `unlisted-t1` (a valid CA and
a CN in no list, so an ordinary board), and an unrelated CA signs
`other-t1`. The live file is never modified.

Prerequisites:

- `zenohd` of the deployed version: `ZENOHD=/path` or on PATH, for example
  `nix build github:jvishnefske/middleware/<rev>#zenohd`;
- `openssl`, `curl`, `bash`;
- for level 3, a Python with `eclipse-zenoh` of the **same** version:

```
python3 -m venv /tmp/zv && /tmp/zv/bin/pip install eclipse-zenoh==1.10.1
ZENOHD=./result/bin/zenohd apps/vishnefske/mesh/check.sh                     # level 2
ZENOHD=./result/bin/zenohd apps/vishnefske/mesh/check.sh --acl /tmp/zv/bin/python  # 2 and 3
```

The two levels:

- **Level 2:** the config loads (a bad ACL makes zenohd exit), and both
  ports listen. The handshakes are TLS 1.3 with `openssl s_client`, plus a
  ws upgrade with `curl`.
- **Level 3:** `mesh/acl_test.py`, run twice: once with the devices as
  clients of the router, and once behind a second zenohd that links to it
  router-to-router with `kd240-t1`, the KD240's way.

Only `tool-t1` is added to a subject's list, next to whatever is
enrolled, and level 3 also adds the `observer-t1` subject. That needs
`id: "tool", ... cert_common_names: [` on one line, and `rules: [`,
`subjects: [` and `policies: [` alone on their lines. `kd240-t1` and
`unlisted-t1` need no entry: the `kd240` subject matches any mesh-CA link.

Environment variables:
- `CONF=<file>` checks another copy of `zenohd.json5`.
- `WORK=<dir>` sets the work directory. It must be absent or empty, and
  only what the script made is removed.
- `KEEP=1` keeps the work directory, including `zenohd.log` with the
  ACL's decisions at trace level (`is unauthorized to`). That log also
  holds the per-key permission cache lines, so the count is not a count of
  dropped messages.

### Findings (zenohd 1.10.1, eclipse-zenoh 1.10.1, 2026-11-20)

All level 2 and 3 cases pass: 75 with the devices as clients, 74 behind a
router. The cases cover every key in `tool-query` and `ws-query`
positively, from a list written in the test, so a typo in a config key
fails.

**These numbers were measured before the `kd240` subject dropped its CN
list.** The case count is the same, but the expectations that changed with
CA trust (the "7 unlisted" cases, the tool's `app/proc/*/state` put, and
what the tool receives) have not been re-run against a real zenohd. Run
`check.sh --acl` before trusting this section again.

Each put is checked against `observer-t1`, a subject that check.sh adds
for the test alone and that may receive `app/**`. Without it, a denied put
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

1. **Handshakes.**
   - A cert from the mesh CA completes TLS 1.3.
   - With no client cert, the server sends `certificate required`. Under
     TLS 1.3 that alert comes after the handshake, on the first read.
   - A cert from the other CA gets `unknown ca`.
   - `unlisted-t1` (right CA, CN in no list) completes the handshake and is
     an ordinary board. Under the earlier CN-list config it matched no
     subject, the router logged "did not match any configured ACL subject.
     Default permission `Deny`", and it could do nothing: no reply to its
     queries, no publications received, its queryable invisible to tools.
     Now only the limits of the `kd240` role apply, so it still cannot
     query and cannot subscribe, but it may announce a queryable and put
     `app/proc/*/state`.
   - A server `cert` holding only the leaf, as `mw-pki` writes it, works.
     No chain is needed, because the Zenoh CA is the root.
2. **ws** upgrades on `/mesh` with no cert. Any path is accepted.
3. **Error replies (case 8): delivered.** A device's `reply_err` reaches
   the asker:
   - for a per-node query and for `@mw/node/*/…`;
   - for a tool. The browser was also checked while it could still query
     `payload/start`; it no longer can;
   - in both topologies.

   The reply rules (`kd-replies` ingress, `asker-see` egress) on the queried
   key cover error replies too. A device's `Denied` therefore surfaces as an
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
   - `app/proc/*/cmd` puts from a tool, an unlisted board or the browser
     never reach a device.
   - The browser receives no state, and its put on `state` never reaches a
     tool.
   - A session's own puts reach that session's own subscribers inside the
     session. The router never sees them, so the test counts only other
     sessions' payloads.

## Risks

- **The ws listener is unauthenticated, so what it can read is public.**
  Anyone who reaches it can read `sys/info`, the manifest, the manifest
  pages (`sys/manifest/cm`) and `sys/trust/info` of any node on the mesh.
  That reveals the node ids, the installed payloads, and each node's
  trust state and public key.

  Nothing else gets through: no loader, payload, firmware or claim key,
  and no put. A ws peer therefore can't take over an upload with
  `loader/begin`, and can't reach the devices' signed control path
  (`payload/start|stop|bind`) at all. Deploys go through mwctl with a
  tool cert.
- **Session exhaustion.** `max_sessions: 128` is shared by the tls and ws
  listeners, so browser sessions can lock out devices and tools. `ws.yaml`
  allows 4 open WebSockets per client IP (Traefik `inFlightReq`) plus a
  rateLimit. Many source IPs can still fill the table, and the per-IP
  limit only sees real client IPs if Traefik's Service keeps them
  (`externalTrafficPolicy: Local`).

  This is one reason ws ships disabled.
- **A CN cannot be bound to a zid16.** Any cert from the mesh CA can
  declare any node's keys, now that the `kd240` subject does not look at
  the CN at all. Closing that needs per-device rules.
- **Revocation is by expiry only: no CRL, no OCSP.** A 365-day leaf stays
  good for up to a year. Cutting one off sooner means rotating the mesh CA
  and re-enrolling, or putting an explicit `cert_common_names` list back on
  the `kd240` subject.
- **A compromised board cert is a board, and a tool cert is also a board.**
  Admission rests entirely on the mesh CA and on `/api/enroll` being
  reachable only by the owner's verified Keycloak account, so the admin
  pod's signing path (ADMIN-TPM.md) is now the whole gate.
- **The NetworkPolicy is untested.** If Traefik's connections don't come
  from the labelled pods, both routes stay closed. The post-deploy check
  would show that.
- **One replica, on the Wyse.**

## After the deploy

- `mwctl --zenoh tls/mesh.updates.<SITE_HOST>:443 --zenoh-tls-dir D info --node <zid16>`
  with a connected KD240 answers.
- `openssl s_client -tls1_3 -connect mesh.updates.<SITE_HOST>:443 -servername mesh.updates.<SITE_HOST>`
  with no cert ends in `certificate required`.
