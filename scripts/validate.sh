#!/usr/bin/env bash
# What the `validate` check runs: build every path a Flux Kustomization in
# clusters/homelab applies, substitute placeholder cluster-vars the way Flux
# does, and check the objects against the Kubernetes and CRD schemas. Then a
# syntax check of the Ansible playbook. Needs kustomize, kubeconform, python3
# with PyYAML and ansible-playbook (with ansible/requirements.yml) on PATH.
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
while IFS=$'\t' read -r name path sub; do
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
done < <($subst kustomizations "$repo/clusters/homelab")

echo "== ansible/cluster.yml"
(cd "$repo/ansible" && ansible-playbook --syntax-check cluster.yml) || status=1

exit $status
