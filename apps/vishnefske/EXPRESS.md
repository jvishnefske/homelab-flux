# equus-express at `express.<SITE_HOST>`

[equus-express](https://github.com/jvishnefske/equusferusExpress) is one Rust
server on one TLS port. Edge devices log in with client certificates, people
through Keycloak (OIDC), and tools with bearer JWTs. It also terminates
`/zenoh` and `/ros` WebSockets and keeps its keys (RemoteSubtle, CSRs) in a
PKCS#11 token.

## Status: committed, not enabled

`express.yaml` is not listed in `kustomization.yaml`, so Flux deploys nothing
from it. The Ansible steps for it (the `express` Secret and the Keycloak
client) are skipped until `secrets.env` has `EXPRESS_OIDC_SECRET`.

**Why it waits:** equus-express won't start without a PKCS#11 token, and the
token is meant to be the Wyse's TPM. Giving a pod `/dev/tpmrm0` gives it the
whole TPM (see [ADMIN-TPM.md](ADMIN-TPM.md), "The device is the whole TPM").
equus-express is internet-facing, with TLS passthrough straight into it. If it
were compromised, it could clear the TPM or use up its resources and destroy
the edge CA's keys for good. Those keys are what pubsub and equus-express both
trust.

It is enabled once a TPM **signer broker** exists. ADMIN-TPM.md sketches one: a
small host service in `tss` that listens on a Unix socket and does one kind of
request, a signature by one named key. The pod then gets the socket but no
device node, no store and no PIN.

## What is ready

| Piece | Where |
|---|---|
| The image | `ghcr.io/jvishnefske/equusferusexpress:2026.11.29.060053`, pinned by digest (cosign-signed by the repo's `OCI image` workflow) |
| TLS passthrough | `IngressRouteTCP` on `HostSNI(express.<SITE_HOST>)`, entry point `websecure`, `passthrough: true`; Traefik never terminates the stream, so the device's mTLS handshake reaches equus-express |
| Server certificate | cert-manager `Certificate` `express` → Secret `express-tls` (Let's Encrypt). Browsers see this certificate, because equus-express terminates TLS itself. The HTTP-01 challenge arrives on :80, which the TCP route doesn't touch |
| Device CA | the edge CA: `ca.crt` of Secret `pubsub-tls` (`sudo edge-ca` on the Wyse), as `EQUUS_CLIENT_CA`. A device certificate from `sudo edge-ca issue <id>` is `device:<id>` in the policy |
| OIDC | Keycloak realm `vishnefske`, confidential client `express` with redirect `https://express.<SITE_HOST>/auth/callback` and a `groups` mapper; created by `ansible/cluster.yml` |
| Policy | ConfigMap `express-policy`: group `express-admins` gets everything; each `device:*` gets the device API and its own corner of Zenoh; everyone may subscribe to `public/**`; Zenoh's admin space is denied. In the manifest the device variable is written with a doubled dollar, Flux's escape for postBuild substitution |
| State | `/persist/express` on the Wyse (`hostPath`, must exist and be owned by 65532) |
| Network | NetworkPolicy: TCP 8443 only |

Validated: the manifests build, Flux's substitution leaves the policy's device
variable intact, and every object (Certificate, IngressRouteTCP, Deployment,
Service, ConfigMap, NetworkPolicy) passes `kubectl apply --dry-run=server`
against the cluster.

## Traffic

```
device (edge-CA cert) ──┐                     ┌─ equus-express :8443 (Wyse)
browser (OIDC)        ──┼─ router :443 ─ apu2 ─ Traefik ── SNI express.<SITE_HOST>, passthrough ─┘
tool (bearer JWT)     ──┘
```

- **One hostname.** Traefik routes TCP by SNI, so passthrough can't share a
  hostname with the HTTP routes (`/rust` stays on `<SITE_HOST>`).
- **Client address.** equus-express sees Traefik's pod address, not the
  device's. Passthrough has no `X-Forwarded-For`; PROXY protocol would carry
  the address, but equus-express doesn't read it.
- **Inside the cluster** `express.<SITE_HOST>` resolves to the APU2
  (`coredns-custom.yaml`), the same path as from the internet. The router has
  no hairpin NAT, so from the LAN only that override (or a phone on mobile
  data) reaches it.
- **The alternative** is the README's "Traefik terminates TLS and forwards the
  device certificate" (`passTLSClientCert`, `EQUUS_PROXY_CA`/`EQUUS_PROXY_NAMES`).
  Traefik would then hold a Let's Encrypt certificate like the other sites,
  verify device certificates against the edge CA (`VerifyClientCertIfGiven`),
  and reach equus-express with a client certificate of its own from a separate
  CA. That keeps HTTP routing and middlewares, at the cost of Traefik
  becoming the party that checks the device's key.

## Enable (once the broker exists)

1. Set the key backend in `express.yaml` (the `KEY BACKEND` comment): the
   broker's PKCS#11 module, and its socket mounted in.
2. Make the state directory on the Wyse:
   `sudo install -d -o 65532 -g 65532 -m 0750 /persist/express`.
3. `secrets.env`: `EXPRESS_OIDC_SECRET` and `EXPRESS_PKCS11_PIN`
   (`openssl rand -hex 32` each), then `cd ansible && ansible-playbook cluster.yml`.
   That makes Secret `express` and the Keycloak client.
4. Create the Keycloak group `express-admins` and add yourself.
5. Add `express.yaml` to `kustomization.yaml` and push.
6. Check it: `curl -s https://express.<SITE_HOST>/health` from outside the
   LAN, then a device:
   `python -m equus_express.client https://express.<SITE_HOST> <id>` with its
   edge-CA bundle.
