# Fuzzing

Coverage-guided fuzzing of the code that parses text from requests, from Keycloak and from
configuration: Jazzer.js for the admin console (`admin/app/server.js`) and atheris for the
edge-ca signer (`admin/signer/edge-ca-signer.py`).

## Targets

| Target | Code under test | Oracles |
| --- | --- | --- |
| `admin_session` | `parseCookies`, `sign`/`unsign`, `makeSession`/`readSession`, `readLoginState`, `bearerOk` | nothing verifies without the HMAC of its exact value under the session secret (forged secret, every one-character change to a good signature, arbitrary strings); `unsign(sign(v)) === v`; a session the server made reads back from inside any other cookies; `bearerOk` is true only for exactly `Bearer <token>` |
| `admin_claims` | `decodeJwt` + `idTokenRefusal`, `oidcErrorText`, `labelValue` | `decodeJwt` always yields a claims object; `idTokenRefusal` accepts exactly the claims an independent OIDC Core 3.1.3.7 check accepts; a refused login's page shows only a code of the specs' shape; label values round-trip through the exposition format's unescaping |
| `admin_net` | `parseProxies`, `clientAddress` | `TRUSTED_PROXY` accepts exactly addresses and in-range CIDRs, and refuses everything else with a `TRUSTED_PROXY:` error; a peer that is not a trusted proxy can never choose its address through `X-Forwarded-For`; a trusted proxy's request gets the peer or the rightmost forwarded entry, and only if it is an IP |
| `admin_enroll` | `enrollPlan`, `validDnsName` | node and tool CNs have exactly mw-pki's shape (hand-written references); a router certificate is issued only when asked for by name, CN first, every SAN a DNS name in `ROUTER_NAMES`; `validDnsName` agrees with an RFC 1123 reference |
| `signer` | `der_items`, `check_structure`, `check_csr` (before openssl), `check_admin_url` | only `Rejected` / `ValueError` escape; an accepted structure is re-derived with an independent BER reader as subject exactly `CN=<identity>` with no attributes; `check_csr` hands openssl exactly the DER it checked; an accepted `ADMIN_URL` makes urllib open https, or http to this host only |

The harness never runs openssl (it replaces the signer's `openssl` helper with a stub), never
listens on a port and never writes outside the temp directory. `admin/app/server.js` exports the
helpers the targets call; requiring it creates the server without listening.

Seeds are in `fuzz/corpus/<target>/` (for `signer`, CSRs made with the openssl CLI and a few
`ADMIN_URL` values; the rest are minimized corpora from local runs). Inputs that found bugs are
pinned as regression tests in `admin/app/server.test.js` and `admin/signer/test_edge_ca_signer.py`.

## Run locally

```sh
cd fuzz && npm ci                        # Jazzer.js, kept out of the root package
npx jazzer fuzz_admin_session.js work/admin_session corpus/admin_session \
  -i admin/app/server.js -i fuzz/fuzz_admin -- -max_total_time=120

python3 -m venv /tmp/fuzz-venv
/tmp/fuzz-venv/bin/pip install --require-hashes --only-binary=:all: -r fuzz/requirements.txt
/tmp/fuzz-venv/bin/python -I fuzz/fuzz_signer.py fuzz/work/signer fuzz/corpus/signer \
  -max_total_time=120
```

The first corpus directory receives new inputs (`fuzz/work/` is ignored by git). A crash writes
`crash-*`; replay it by passing the file instead of the directories.

## CI

`.github/workflows/fuzz.yml` runs every target for 60 s on pull requests and pushes to `main`,
600 s on the daily schedule, and any length through `workflow_dispatch`. The grown corpus is
cached per target; crashing inputs are uploaded as an artifact.

Request bodies are parsed with `JSON.parse` and then checked field by field (`readJson`,
`enrollPlan`); the field checks are what `admin_enroll` fuzzes.
