# vishnefske.com infrastructure

Single Docker Compose project that runs the public website and optional
self-hosted services behind a Traefik reverse proxy with automatic Let's
Encrypt TLS.

## Layout

```
compose.yaml            Unified project (name: vishnefske). Edge stack + include of optional stacks.
.env                    Edge config (SITE_HOST, TRAEFIK_DOMAIN, LETSENCRYPT_EMAIL). Not committed.
.env.example            Template for the above.
letsencrypt/acme.json   Let's Encrypt certificate store (chmod 600). Not committed.
dockerproxy/nginx.conf  Read-only Docker-socket proxy used by Traefik.
www/                    Static site content served by apache.
services/               Optional: postgres, keycloak, gitea, gerrit  (profile: services)
nats-standalone/        Optional: NATS                                (profile: nats)
```

## Profiles

| Command                                    | Brings up                                   |
| ------------------------------------------ | ------------------------------------------- |
| `docker compose up -d`                     | traefik + dockerproxy + apache (the website) |
| `docker compose --profile services up -d`  | the above + postgres/keycloak/gitea/gerrit  |
| `docker compose --profile nats up -d`      | the above + NATS                            |

The shared `web` Docker network is **external** and must exist first:

```sh
docker network create web   # safe to re-run; errors if it already exists
```

## First-time setup on a fresh host

```sh
git clone <this-repo> vishnefske.com && cd vishnefske.com
cp .env.example .env                      # then edit
cp services/.env.example services/.env    # only if using --profile services
cp nats-standalone/.env.example nats-standalone/.env   # only if using --profile nats
touch letsencrypt/acme.json && chmod 600 letsencrypt/acme.json
docker network create web
docker compose up -d
```

## Deploying (push-to-deploy)

A bare repo on the server auto-deploys the `main` branch:

```sh
# one-time, on your workstation:
git remote add prod j@vishnefske.com:vishnefske.git

# to deploy:
git push prod main
```

On push, the server's `post-receive` hook checks the code out into
`/home/j/vishnefske.com`, ensures the `web` network exists, and runs
`docker compose up -d` (edge profile only — the optional stacks are left
untouched). Secrets (`.env`, `letsencrypt/acme.json`) are gitignored and
preserved across deploys.

Work happens on `dev`; merge to `main` and push `main` to release.

## Notes

- **dockerproxy** exists because Traefik v3 pins Docker API version `1.24`,
  which Docker Engine >= 29 (min API 1.40) rejects. The nginx proxy rewrites
  the API version in the request path and keeps the docker socket out of the
  internet-facing Traefik container. The cleaner long-term fix is to set
  `DOCKER_MIN_API_VERSION=1.24` on the Docker daemon (needs root) and drop the
  proxy.
- Traefik dashboard: `https://traefik.<TRAEFIK_DOMAIN>` (via `api@internal`).

## Nix-built images (k3s)

`flake.nix` builds every service as a layered image from nixos-26.05
(`nix/images.nix`, entrypoints in `nix/*-entrypoint.sh`), tagged with this
repo's git rev:

```
nix build .#site-image      # also: pomodoro admin postgres keycloak gitea gerrit nats
```

The `admin` image also carries `mw-pki` (from the `middleware` flake input,
built from its cargo workspace until that flake packages it) and the
tpm2-pkcs11 module (ESAPI, no abrmd), with `MW_PKI_BIN`, `PKCS11_MODULE` and
`TPM2_PKCS11_TCTI=device:/dev/tpmrm0` preset; the pod still needs
`/dev/tpmrm0`, `TPM2_PKCS11_STORE`, `MW_PKI_KEY`, `MW_PKI_CA` and the PIN (plus
`ROUTER_NAMES` to let `/api/enroll` issue the router's TLS certificate; see
`admin/README.md`).

The homelab NixOS flake takes this repo as an input and preloads the images
on the k3s nodes (`services.k3s.images`); the manifests live in the public
`jvishnefske/homelab-flux` repo. The compose files above are the previous
(Docker on AlmaLinux) deployment.

## Checks

`.github/workflows/ci.yml` gates every pull request. Tool versions and action
commits are pinned in the workflow's `env:` block, so an upstream release
cannot change what the gates mean.

| check | what it runs |
|-------|--------------|
| Tests | `node --test` for the admin console and pomodoro, `python3 -I -m unittest` for the edge-ca signer |
| Coverage | line floors, measured and rounded down: admin 95% (95.50), pomodoro 90% (90.00), `edge-ca-signer.py` 84% (84.82). Floors only go up |
| Format | `prettier --check .` (JS, JSON and YAML; `.prettierignore` holds the scope, `.prettierrc.json` matches the code's existing single-quote, 110-column style) and `ruff format --check .` |
| Lint | `eslint . --max-warnings=0` (flat config, recommended), `ruff check .` (`ruff.toml` names the rules, so the gate does not drift with ruff's defaults), `shellcheck` over `services/*.sh`, `nix/*.sh` and `admin/signer/edge-ca-issue-device`, and `actionlint` |

Locally, the same thing:

```sh
npm ci                                  # eslint and prettier only; the services have no deps
npm test && npm run lint && npm run format:check
node --test admin/app/*.test.js         # not `admin/app/`: Node 24 resolves a directory as a module
(cd admin/signer && python3 -I -m unittest -v)
```

`.github/workflows/autofmt.yml` calls the shared autofix workflow
(`jvishnefske/.github@v1`) so a formatting-only failure fixes itself on the
pull request instead of costing a round trip.

Not yet gated, as follow-ups: `nix/images.nix` is neither formatted
(`nixpkgs-fmt`) nor evaluated in CI, and the `www/` demo bundles and the
`services/` compose stack have no tests, so neither has a coverage floor.
