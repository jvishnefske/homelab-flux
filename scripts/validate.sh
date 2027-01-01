#!/usr/bin/env bash
# What the `validate` check runs: build every path a Flux Kustomization in
# clusters/homelab applies, substitute placeholder cluster-vars the way Flux
# does, and check the objects against the Kubernetes and CRD schemas. Then
# build the opt-in cloudflare-tunnel component as if it were on, lint every
# shell script -- the ones carried in a ConfigMap and the repository's own --
# run the offline tests, check that the Flux ClusterRoles have no wildcard
# RBAC, and syntax-check the Ansible playbook. Needs kustomize,
# kubeconform, shellcheck, jq, python3 with PyYAML and ansible-playbook
# (with ansible/requirements.yml) on PATH.
#
#   scripts/validate.sh            # from anywhere in the checkout
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# A copy, because Flux-style kustomization.yaml generation writes into it.
cp -r "$repo/." "$work/src"
rm -rf "$work/src/.git"
subst="python3 $repo/scripts/flux-subst.py"

# CRD schemas: Flux, cert-manager, Traefik, k3s's HelmChartConfig, ...
catalog='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'

status=0
# Every Flux entry point: the full cluster and the single-node edge (apu2).
# The edge's built apps must be exactly overlays/edge/allowed-objects.txt, so
# an app added to apps/vishnefske cannot reach a 1.8 GB node unnoticed.
for cluster in homelab homelab-edge; do
while IFS=$'\t' read -r name path sub; do
  name="$cluster-$name"
  dir="$work/src/${path#./}"
  echo "== $name: $path$([[ "$sub" = 1 ]] && echo ' (substituted)')"
  if [[ ! -d "$dir" ]]; then
    echo "   missing path $path"; status=1; continue
  fi
  $subst generate "$dir"
  out="$work/$name.yaml"
  if ! kustomize build "$dir" > "$out.raw"; then status=1; continue; fi
  # Manifests tag our Nix-built images :set-in-kustomization; an images:
  # entry must replace it.
  if grep -n ':set-in-kustomization' "$out.raw"; then
    echo "   image without an images: entry in its kustomization.yaml"; status=1
  fi
  if [[ "$sub" = 1 ]]; then
    $subst subst "$repo/scripts/ci-cluster-vars.env" < "$out.raw" > "$out" || { status=1; continue; }
  else
    cp "$out.raw" "$out"
  fi
  kubeconform -strict -summary -ignore-missing-schemas \
    -schema-location default -schema-location "$catalog" "$out" || status=1
  if [[ "$path" = ./overlays/edge/apps ]]; then
    $subst objects < "$out" | sort > "$work/edge-apps.objects"
    grep -v '^#' "$repo/overlays/edge/allowed-objects.txt" | sort > "$work/edge-apps.allowed"
    if ! diff -u "$work/edge-apps.allowed" "$work/edge-apps.objects"; then
      echo "   the edge apps differ from overlays/edge/allowed-objects.txt"; status=1
    fi
    # imagePullPolicy: Never means the node must already hold the image:
    # nothing here pulls it. Name them every run; fail on one that
    # overlays/edge/preloaded-images.txt (names, not tags: deploy-site.sh
    # bumps those) has not acknowledged, i.e. that the NixOS config may not
    # preload on the edge node. Contract: README.md, "Images".
    echo "   images the edge apps need preloaded on the node (imagePullPolicy: Never):"
    $subst neverpull < "$out" | sort > "$work/edge-never.images"
    if [[ -s "$work/edge-never.images" ]]; then
      sed 's/^/     /' "$work/edge-never.images"
    else
      echo "     (none)"
    fi
    sed 's/:[^:/]*$//' "$work/edge-never.images" | sort -u > "$work/edge-never.names"
    { grep -vE '^(#|[[:space:]]*$)' "$repo/overlays/edge/preloaded-images.txt" || true; } | sort -u > "$work/edge-never.allowed"
    if ! diff -u "$work/edge-never.allowed" "$work/edge-never.names"; then
      echo "   the Never-pull images differ from overlays/edge/preloaded-images.txt;"
      echo "   the NixOS config must preload each one (README.md, \"Images\")"; status=1
    elif [[ -s "$work/edge-never.names" ]]; then
      echo "   all acknowledged by overlays/edge/preloaded-images.txt (NixOS services.k3s.images must carry them)"
    else
      echo "   none required (all edge app images pull from a registry)"
    fi
  fi
done < <($subst kustomizations "$repo/clusters/$cluster")
done

# The substitution check itself: a variable cluster-vars does not define must
# fail the build, not become an empty string on the node.
echo "== substitution fails on a missing variable"
# shellcheck disable=SC2016 # the single quotes are the point: a literal ${VAR}
if echo 'a: ${NOT_DEFINED_ANYWHERE}' | $subst subst "$repo/scripts/ci-cluster-vars.env" >/dev/null 2>&1; then
  echo "   flux-subst.py accepted an undefined variable"; status=1
fi
# Required edge variables must be supplied; ${VAR:-default} is optional.
for v in $( { grep -rhoE '\$\{[A-Z_]+\}' "$repo/apps/vishnefske/site.yaml" "$repo/apps/vishnefske/aluda.yaml" "$repo/infrastructure" || true; } | sort -u | tr -d "\${}"); do
  grep -q "^$v=" "$repo/scripts/ci-cluster-vars.env" || { echo "   edge uses \${$v}, not in ci-cluster-vars.env"; status=1; }
done

# The opt-in cloudflare-tunnel component (apps/vishnefske/CLOUDFLARE.md). No
# Flux path includes it until the owner turns it on, so the loop above never
# builds it: build the apps, and the edge, with it on, and check that turning
# it on adds what it should and only that.
echo "== apps with the cloudflare-tunnel component on"
k="$work/src/apps/vishnefske/kustomization.yaml"
if ! grep -qx 'components: \[admin-tpm\]' "$k"; then
  echo "   the components: line of apps/vishnefske/kustomization.yaml changed; update this check"; status=1
else
  sed -i 's/^components: \[admin-tpm\]$/components: [admin-tpm, cloudflare-tunnel]/' "$k"
  for path in apps/vishnefske overlays/edge/apps; do
    out="$work/cf-${path//\//-}.yaml"
    if kustomize build "$work/src/$path" > "$out.raw" &&
      $subst subst "$repo/scripts/ci-cluster-vars.env" < "$out.raw" > "$out"; then
      kubeconform -strict -summary -ignore-missing-schemas \
        -schema-location default -schema-location "$catalog" "$out" || status=1
    else
      status=1
    fi
  done
  # On the edge the component must change nothing at all.
  if [[ -s "$work/cf-overlays-edge-apps.yaml" ]]; then
    $subst objects < "$work/cf-overlays-edge-apps.yaml" | sort > "$work/cf-edge.objects"
    diff -u "$work/edge-apps.allowed" "$work/cf-edge.objects" ||
      { echo "   with the component on, the edge apps differ from overlays/edge/allowed-objects.txt"; status=1; }
  fi
  python3 - "$work/homelab-apps.yaml" "$work/cf-apps-vishnefske.yaml" <<'PY' || status=1
import sys, yaml
def objs(p):
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(open(p)) if d}
off, on = objs(sys.argv[1]), objs(sys.argv[2])
bad = []
want_new = {("Deployment", "cloudflared"), ("NetworkPolicy", "cloudflared"),
            ("NetworkPolicy", "pond-from-cloudflared"), ("Middleware", "pond-lan-only")}
if any(k in off for k in want_new):
    bad.append("the component's objects exist with it off: it is not opt-in any more")
if set(on) - set(off) != want_new:
    bad.append(f"it adds {sorted(set(on) - set(off))}, expected {sorted(want_new)}")
if set(off) - set(on):
    bad.append(f"it removes {sorted(set(off) - set(on))}")
mw = "traefik.ingress.kubernetes.io/router.middlewares"
for name in ("pond", "pond-login"):
    base = off[("Ingress", name)]["metadata"]["annotations"][mw]
    got = on[("Ingress", name)]["metadata"]["annotations"][mw]
    if got != "vishnefske-pond-lan-only@kubernetescrd," + base:
        bad.append(f"Ingress {name}: middlewares {got!r}, expected the LAN-only one, then pond.yaml's {base!r}")
for k in set(on) & set(off):
    if on[k] != off[k] and k not in {("Ingress", "pond"), ("Ingress", "pond-login")}:
        bad.append(f"it changes {k[0]}/{k[1]}")
for b in bad:
    print("   " + b)
sys.exit(1 if bad else 0)
PY
fi

# Shell scripts that live in a ConfigMap and are run by a Job (dex-secrets,
# admin-secrets, express-secrets, ...). They are the part of this repo that
# actually executes, and nothing else here looks at them: a typo reaches the
# cluster as a failed Job, and in dex-secrets' case as clients nobody can
# sign in with. shellcheck at its default severity, warnings and all.
echo "== shellcheck: scripts carried in ConfigMaps"
mkdir -p "$work/sh"
python3 - "$repo" "$work/sh" <<'PY'
import pathlib, sys, yaml
repo, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
for src in sorted(list(repo.glob("apps/**/*.yaml")) + list(repo.glob("infrastructure/**/*.yaml"))):
    try:
        docs = list(yaml.safe_load_all(src.read_text()))
    except yaml.YAMLError as e:
        print(f"   {src.relative_to(repo)}: not valid YAML: {e}")
        raise SystemExit(1)
    for d in docs:
        if not isinstance(d, dict) or d.get("kind") != "ConfigMap":
            continue
        name = (d.get("metadata") or {}).get("name", "unnamed")
        for key, body in (d.get("data") or {}).items():
            if key.endswith(".sh") and isinstance(body, str):
                p = out / f"{src.stem}.{name}.{key}"
                p.write_text(body)
                print(f"   {src.relative_to(repo)} ConfigMap/{name} {key}")
PY
[[ ${PIPESTATUS[0]} -eq 0 ]] || status=1
shopt -s nullglob
scripts=("$work/sh"/*)
if [[ ${#scripts[@]} -eq 0 ]]; then
  echo "   no ConfigMap shell scripts found, which means this check stopped working"; status=1
else
  shellcheck --shell=bash --external-sources --source-path=/dev/null "${scripts[@]}" || status=1
fi

# The repository's own shell scripts. They are not carried in a ConfigMap,
# but they are the other part of this repo that executes -- the mesh checks
# and this script's siblings -- and nothing else looks at them either.
echo "== shellcheck: the repository's shell scripts"
shopt -s nullglob globstar
own=("$repo"/scripts/*.sh "$repo"/apps/**/*.sh "$repo"/infrastructure/**/*.sh)
if [[ ${#own[@]} -eq 0 ]]; then
  echo "   no shell scripts found, which means this check stopped working"; status=1
else
  printf '   %s\n' "${own[@]#"$repo"/}"
  shellcheck --shell=bash --external-sources --source-path=/dev/null "${own[@]}" || status=1
fi

# The Python that runs in the cluster (stdlib only, in a stock image): its
# own tests, against a fake Dex and a fake backend, over real sockets.
echo "== fbot-stream proxy tests"
python3 -B -m unittest discover -s "$repo/apps/vishnefske/fbot-stream" || status=1

# The Cloudflare scripts, offline, against a stub curl: no API is called.
echo "== cloudflare scripts against a stub curl"
"$repo/scripts/cloudflare-test.sh" || status=1

# The Flux ClusterRoles carry explicit resource and verb lists instead of
# flux install's wildcards (scripts/flux-rbac-explicit.py): none may be left,
# every Flux resource must still be granted, and gotk-components.yaml must be
# exactly what the script writes.
echo "== Flux ClusterRoles: explicit RBAC"
python3 "$repo/scripts/flux-rbac-explicit.py" check || status=1

# Keycloak is deleted (apps/vishnefske/DEX.md). Nothing may build, deploy or
# configure it again: the name may appear only in the migration notes listed
# here (and in this check).
echo "== no Keycloak outside the migration notes"
mentions=$(cd "$work/src" && grep -rIli --exclude-dir=node_modules keycloak . | sed 's|^\./||' | sort |
  grep -vxF -e apps/vishnefske/DEX.md -e apps/vishnefske/SECRETS.md \
    -e apps/vishnefske/postgres.yaml -e scripts/validate.sh || true)
if [[ -n $mentions ]]; then
  while read -r f; do echo "   mentions Keycloak: $f"; done <<<"$mentions"
  status=1
fi

echo "== ansible/cluster.yml"
(cd "$repo/ansible" && ansible-playbook --syntax-check cluster.yml) || status=1

exit $status
