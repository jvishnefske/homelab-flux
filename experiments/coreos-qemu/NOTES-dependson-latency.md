# dependsOn idle waits on edge first boot

Harness: `PORT_BASE=39000 [KS_RETRY=10s] [KS_REQUEUE=5s] run.sh up; run.sh events` (FCOS/QEMU, 2 GiB, 2 vCPU, warm cache).
The guest pulls the *published* artifact, so `KS_RETRY` / `KS_REQUEUE` preview the manifest changes through the
flux-system Kustomization's `spec.patches` (a controller arg set only in the bootstrap render is reverted by the first sync).

Root cause: a Kustomization whose `dependsOn` is not Ready is requeued by kustomize-controller's `--requeue-dependency`
(default 30 s), not by `spec.retryInterval`. Events show `DependencyNotReady ... retrying in 30s`.

Seconds since boot; "lag" = time after the dependency became Ready.

| config (runs) | controllers | configs (lag) | apps (lag) | site Available |
|---|---|---|---|---|
| baseline, retry 1m (3) | 167 / 172 / 219 | 222 (55) / 227 (55) / 274 (55) | 267 (45) / 272 (45) / 321 (47) | 255 / 260 / 309 |
| retryInterval 10s (3) | 214 / 173 / 158 | 234 (20) / 193 (20) / 213 (55) | 279 (45) / 238 (45) / 259 (46) | 268 / 226 / 247 |
| retry 10s + requeue-dependency 5s (3) | 200 / 187 / 185 | 225 (25) / 217 (30) / 209 (24) | 246 (21) / 237 (20) / 230 (21) | 233 / 226 / 217 |

Host load varies (OCIRepository Ready 62-127 s across runs), so compare lags, not absolutes.
Result: lag per link drops from ~55/45 s to ~25/21 s, site Available ~255 -> ~225 s (about 30 s, not 100 s).
The remaining ~20 s per link is the Kustomization's own work (build, apply, health checks of cert-manager CRDs/issuers, site rollout),
so folding infra-configs and apps into one Kustomization was not adopted: it would not remove that work and would weaken pruning/health isolation.
