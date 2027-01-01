# equus-express at `express.<SITE_HOST>`

[equus-express](https://github.com/jvishnefske/equusferusExpress) is one Rust
server on one TLS port. Edge devices log in with client certificates, people
through Dex (OIDC, GitHub login), and tools with bearer JWTs. It also terminates
`/zenoh` and `/ros` WebSockets and keeps its keys (RemoteSubtle, CSRs) in a
PKCS#11 token.

## Status: enabled (2026-12-01), keys in SoftHSM

The token is SoftHSM, not the Wyse's TPM. A pod with `/dev/tpmrm0` holds
the whole TPM (see [ADMIN-TPM.md](ADMIN-TPM.md)), and equus-express faces the
internet. The SoftHSM token `express` lives in its own volume (`express-hsm`).
equus-express initialised it on its first start, with the SO PIN from Secret
`express` (`EQUUS_PKCS11_SO_PIN_FILE`, equusferusExpress #21). The running
server no longer mounts the SO PIN, only the user PIN, so a compromise of
the pod can use the keys but can't re-initialise the token. The SO PIN stays
in the Secret: to make a new token (the volume lost), put
`EQUUS_PKCS11_SO_PIN_FILE` and the `EQUUS_PKCS11_SO_PIN` item back in
`express.yaml` for one start. Its keys are as safe as that volume. A TPM signer broker would
still be the stronger backend.

The Secret (including the Dex client `express`'s secret, copied from
`dex-clients`) comes from the in-cluster `express-secrets` Job. Dex sends no
groups (GitHub has none without an org), so the policy names the owner's
verified e-mail, not a group `express-admins`. No
`secrets.env` and no files are involved.

## What is ready

| Piece | Where |
|---|---|
| The image | `ghcr.io/jvishnefske/equusferusexpress:2026.12.01.230820`, pinned by digest, signature checked with cosign (cosign-signed by the repo's `OCI image` workflow) |
| TLS passthrough | `IngressRouteTCP` on `HostSNI(express.<SITE_HOST>)`, entry point `websecure`, `passthrough: true`; Traefik never terminates the stream, so the device's mTLS handshake reaches equus-express |
| Server certificate | cert-manager `Certificate` `express` → Secret `express-tls` (Let's Encrypt). Browsers see this certificate, because equus-express terminates TLS itself. The HTTP-01 challenge arrives on :80, which the TCP route doesn't touch |
| Device CA | the edge CA: `ca.crt` of Secret `pubsub-tls` (`sudo edge-ca` on the Wyse), as `EQUUS_CLIENT_CA`. A device certificate from `sudo edge-ca issue <id>` is `device:<id>` in the policy |
| OIDC | Dex (issuer `https://auth.<SITE_HOST>`), static client `express` with redirect `https://express.<SITE_HOST>/auth/callback`; its secret is made by the `dex-secrets` Job. No `groups` claim |
| Policy | ConfigMap `express-policy`: the owner's verified e-mail gets everything; each `device:*` gets the device API and its own corner of Zenoh; everyone may subscribe to `public/**`; Zenoh's admin space is denied. In the manifest the device variable is written with a doubled dollar, Flux's escape for postBuild substitution |
| State | volumes `express-data` (device registry) and `express-hsm` (SoftHSM tokens), local-path |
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

## Check it

- `curl -s https://express.<SITE_HOST>/health` from outside the LAN. Inside
  the LAN the router has no hairpin NAT.
- Sign in at `https://express.<SITE_HOST>/admin` with the owner's GitHub
  account (`POMODORO_OWNER_EMAIL`).
- A device:
  `EQUUS_SERVER_URL=https://express.<SITE_HOST> python -m equus_express.client <id>`
  with its edge-CA bundle (`EQUUS_CLIENT_CERT`, `EQUUS_CLIENT_KEY`,
  `EQUUS_CA`), or the same settings in `/etc/equus-express/client.env`.
