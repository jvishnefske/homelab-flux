#!/usr/bin/env bash
# Gitless Flux on Fedora CoreOS in QEMU: one config (node.bu), a local cache.
#
#   ./run.sh fetch         fill the cache (FCOS image, k3s, container images); idempotent
#   ./run.sh build         render node.bu -> Ignition (butane --strict)
#   ./run.sh push          ARTIFACT=local: push + sign this checkout again
#   ./run.sh roll          ARTIFACT=local: push a marked revision, time until applied
#   ./run.sh up            fetch + build + boot the node and print stage timings
#   ./run.sh status        VM, nodes, Flux sources/kustomizations, key workloads
#   ./run.sh mem           guest + host memory numbers
#   ./run.sh events        when each Flux object became Ready (s after guest boot)
#   ./run.sh ssh [cmd...]  ssh to the node as core
#   ./run.sh down          power the node off, stop the cache server
#   ./run.sh clean [all]   down, delete the VM disk/state (all: and the cache)
#
# Knobs (environment): MEM=2048 (MiB) CPUS=2 NET=normal|restricted
# SOURCE=cache|live NOWAIT=1 COREOS_QEMU_CACHE=<dir> UPDATE_PINS=1
# ARTIFACT=published|local (local: push this checkout to a registry on the host,
# cosign-sign it with a throwaway key, and point the node's OCIRepository at it).
# Ports 38022 ssh, 38443 https, 38080 http, 38643 k8s api, 38090 cache server,
# 38050 local OCI registry: the ARTIFACT=local artifact and, with SOURCE=cache,
# the digest-pinned app images the node's registries.yaml mirrors ghcr.io to
# (all shifted by PORT_BASE).
set -euo pipefail

export PATH=/run/current-system/sw/bin:$HOME/.nix-profile/bin:$PATH
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../.." && pwd)

# Tools come from nix (NixOS host, no system C compiler). qemu_test is the
# KVM-capable x86 build without audio/GUI libraries; qemu_kvm is broken in this
# host's nixpkgs (alsa-lib vs glibc mismatch).
tools=(qemu-system-x86_64 qemu-img butane kustomize flux skopeo gpg xz jq curl ssh helm socat python3 sha256sum registry cosign git)
if [[ -z ${COREOS_QEMU_NIX:-} ]]; then
  for t in "${tools[@]}"; do
    if ! command -v "$t" >/dev/null 2>&1; then
      export COREOS_QEMU_NIX=1
      p=${NIXPKGS_REF:-nixpkgs}
      exec nix shell "$p#qemu_test" "$p#qemu-utils" "$p#butane" "$p#fluxcd" "$p#xz" "$p#gnupg" \
        "$p#skopeo" "$p#kustomize" "$p#jq" "$p#curl" "$p#openssh" "$p#kubernetes-helm" \
        "$p#socat" "$p#python3" "$p#coreutils" "$p#distribution" "$p#cosign" "$p#git" -c "${BASH_SOURCE[0]}" "$@"
    fi
  done
fi

# shellcheck source=pins.env
. "$here/pins.env"

cache=${COREOS_QEMU_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/coreos-qemu}
vm=$cache/vm
mem=${MEM:-2048}
cpus=${CPUS:-2}
net=${NET:-normal}
source_mode=${SOURCE:-cache}
artifact_mode=${ARTIFACT:-published}
[[ $artifact_mode == published || $artifact_mode == local ]] || { echo "ARTIFACT must be published or local" >&2; exit 2; }
pb=${PORT_BASE:-38000} # PORT_BASE shifts all five ports (parallel nodes)
p_ssh=$((pb+22)) p_https=$((pb+443)) p_http=$((pb+80)) p_api=$((pb+643)) p_cache=$((pb+90)) p_reg=$((pb+50))
guest_cache=10.0.2.100 # guestfwd address of the cache server inside the guest
guest_reg=10.0.2.101:5000 # guestfwd address of the local OCI registry (ARTIFACT=local)
oci_repo=homelab-flux-manifests
fcos_name=fedora-coreos-$FCOS_RELEASE-qemu.x86_64.qcow2
k3s_tag=${K3S_VERSION//+/%2B}

log() { printf '[run.sh] %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }
sha_of() { sha256sum "$1" | cut -d' ' -f1; }
check_sha() { [[ $(sha_of "$1") == "$2" ]] || die "sha256 mismatch for $1 (want $2)"; }

# ---------------------------------------------------------------- fetch ----

fetch_fcos() {
  local qcow=$cache/base/$fcos_name marker=$cache/base/$fcos_name.verified
  mkdir -p "$cache/stream" "$cache/dl" "$cache/base"
  # The stream JSON is advisory (the pin is the authority): conditional refetch.
  local sj=$cache/stream/$FCOS_STREAM.json
  curl -fsSL -R -z "$sj" -o "$sj" "https://builds.coreos.fedoraproject.org/streams/$FCOS_STREAM.json" \
    || log "could not refresh stream metadata (offline?), using the cached copy"
  if [[ -f $sj ]]; then
    local cur cursha
    cur=$(jq -r '.architectures.x86_64.artifacts.qemu.release' "$sj")
    cursha=$(jq -r '.architectures.x86_64.artifacts.qemu.formats["qcow2.xz"].disk.sha256' "$sj")
    if [[ $cur == "$FCOS_RELEASE" ]]; then
      [[ $cursha == "$FCOS_XZ_SHA256" ]] || die "pins.env xz sha256 disagrees with the $FCOS_STREAM stream for $cur"
    else
      log "note: $FCOS_STREAM stream is at $cur, pinned $FCOS_RELEASE (bump pins.env to move)"
    fi
  fi
  if [[ -f $marker && -f $qcow && $(cat "$marker") == "$FCOS_QCOW2_SHA256" ]]; then
    log "fcos $FCOS_RELEASE: cached"; return
  fi
  local url=https://builds.coreos.fedoraproject.org/prod/streams/$FCOS_STREAM/builds/$FCOS_RELEASE/x86_64
  local xz=$cache/dl/$fcos_name.xz
  log "fcos $FCOS_RELEASE: downloading"
  curl -fsSL -C - --retry 3 -o "$xz" "$url/$fcos_name.xz"
  curl -fsSL -o "$xz.sig" "$url/$fcos_name.xz.sig"
  curl -fsSL -o "$cache/dl/fedora.gpg" https://fedoraproject.org/fedora.gpg
  check_sha "$xz" "$FCOS_XZ_SHA256"
  # Signature: a throwaway keyring holding only fedora.gpg; the signer must be
  # the pinned primary key, and that key must be on fedoraproject.org/security.
  local gh status fpr
  gh=$(mktemp -d)
  chmod 700 "$gh"
  GNUPGHOME=$gh gpg -q --import "$cache/dl/fedora.gpg" 2>/dev/null
  status=$(GNUPGHOME=$gh gpg --status-fd 1 --verify "$xz.sig" "$xz" 2>/dev/null) || { rm -rf "$gh"; die "gpg verification failed"; }
  fpr=$(awk '$2=="VALIDSIG"{print $NF}' <<<"$status")
  GNUPGHOME=$gh gpg --fingerprint "$FEDORA_SIGNING_FPR" 2>/dev/null | sed 's/^/[gpg] /' >&2
  rm -rf "$gh"
  [[ $fpr == "$FEDORA_SIGNING_FPR" ]] || die "signed by $fpr, pinned $FEDORA_SIGNING_FPR"
  local spaced
  spaced=$(sed 's/.\{4\}/& /g; s/ $//' <<<"$FEDORA_SIGNING_FPR")
  curl -fsSL https://fedoraproject.org/security | grep -q "$spaced" \
    || die "fingerprint $spaced not listed on https://fedoraproject.org/security"
  log "gpg: good signature by $fpr (listed on fedoraproject.org/security)"
  xz -dc "$xz" >"$qcow.tmp"
  check_sha "$qcow.tmp" "$FCOS_QCOW2_SHA256"
  chmod 444 "$qcow.tmp"
  mv -f "$qcow.tmp" "$qcow"
  echo "$FCOS_QCOW2_SHA256" >"$marker"
}

fetch_k3s() {
  mkdir -p "$cache/k3s"
  local base=https://github.com/k3s-io/k3s/releases/download/$k3s_tag
  local f sha
  for f in k3s:"$K3S_SHA256" k3s-airgap-images-amd64.tar.zst:"$K3S_AIRGAP_SHA256"; do
    sha=${f#*:}
    f=${f%%:*}
    if [[ -f $cache/k3s/$f ]] && [[ $(sha_of "$cache/k3s/$f") == "$sha" ]]; then
      log "$f: cached"; continue
    fi
    log "$f: downloading"
    curl -fsSL --retry 3 -o "$cache/k3s/$f.tmp" "$base/$f"
    check_sha "$cache/k3s/$f.tmp" "$sha"
    chmod 444 "$cache/k3s/$f.tmp"
    mv -f "$cache/k3s/$f.tmp" "$cache/k3s/$f"
  done
}

# What the repo's edge entry point builds: the Flux install + sync, and the apps.
render() {
  mkdir -p "$cache/render"
  local src=$repo
  if [[ $artifact_mode == local ]]; then stage_artifact; src=$cache/local-oci/stage; fi
  kustomize build "$src/clusters/homelab-edge/flux-system" >"$cache/render/flux-system.yaml"
  # The guest pulls the *published* artifact, so edits to clusters/homelab-edge/*.yaml
  # are not seen until they are merged and published. KS_RETRY=10s previews them: it
  # patches retryInterval on infra-configs and apps through the flux-system
  # Kustomization's spec.patches (same resulting objects as editing the manifests).
  if [[ -n ${KS_RETRY:-} ]]; then
    local rq=""
    [[ -n ${KS_REQUEUE:-} ]] && rq="          - target: {kind: Deployment, name: kustomize-controller}
            patch: |-
              - op: add
                path: /spec/template/spec/containers/0/args/-
                value: --requeue-dependency=$KS_REQUEUE"
    local w=$cache/render/preview
    rm -rf "$w"; mkdir -p "$w"
    cp "$cache/render/flux-system.yaml" "$w/base.yaml"
    cat >"$w/kustomization.yaml" <<EOF
resources:
  - base.yaml
patches:
  - target: {kind: Kustomization, name: flux-system}
    patch: |-
      - op: add
        path: /spec/patches
        value:
          - target: {kind: Kustomization, name: "infra-configs|apps"}
            patch: |-
              - op: replace
                path: /spec/retryInterval
                value: $KS_RETRY
$rq
EOF
    kustomize build "$w" >"$cache/render/flux-system.preview.yaml"
    mv "$cache/render/flux-system.preview.yaml" "$cache/render/flux-system.yaml"
  fi
  kustomize build "$repo/overlays/edge/apps" >"$cache/render/edge-apps.yaml"
}

# Images the edge needs that k3s's airgap tarball does not carry, derived from
# the rendered manifests and the cert-manager chart (no cluster needed).
derive_images() {
  render
  local chart_version
  chart_version=$(awk '/^ +chart:/{c=1} c && /version:/{print $2; exit}' "$repo/infrastructure/controllers/cert-manager.yaml")
  {
    grep -hE '^\s+(- )?image:' "$cache/render/flux-system.yaml" "$cache/render/edge-apps.yaml" || true
    HELM_CACHE_HOME=$cache/helm/cache HELM_CONFIG_HOME=$cache/helm/config HELM_DATA_HOME=$cache/helm/data \
      helm template cm cert-manager --repo https://charts.jetstack.io --version "$chart_version" \
      --set crds.enabled=true | grep -hE 'image:|acme-http01-solver-image=' || true
  } | sed -E 's/.*(image:|solver-image=) *//; s/"//g' | sort -u | while read -r ref; do
    case $ref in
      localhost/*) ;; # Nix-built, imagePullPolicy Never, published nowhere
      vishnefske/*) echo "standin $ref" ;;
      # Digest-pinned: a docker-archive re-export cannot keep the manifest
      # digest the Pod names, so these go to the host's registry instead (with
      # their digests) and the node's registries.yaml mirrors ghcr.io to it.
      *@sha256:*) echo "mirror $ref" ;;
      *) echo "image $ref" ;;
    esac
  done
}

fetch_images() {
  mkdir -p "$cache/images" "$cache/serve" "$cache/render"
  local want=$cache/render/images.txt
  derive_images >"$want"
  if ! diff -u "$here/images.txt" "$want"; then
    if [[ ${UPDATE_PINS:-} == 1 ]]; then cp "$want" "$here/images.txt"; log "images.txt updated"
    else die "the manifests now need a different image set than images.txt (UPDATE_PINS=1 to accept)"; fi
  fi
  local kind ref f
  : >"$cache/images/MANIFEST.tsv"
  while read -r kind ref; do
    if [[ $kind == mirror ]]; then mirror_image "$ref"; continue; fi
    f=$(tr '/:@' '___' <<<"$ref").tar
    if [[ ! -f $cache/images/$f ]]; then
      log "image $ref: pulling"
      if [[ $kind == image ]]; then
        skopeo --policy "$here/policy.json" copy --quiet --override-os linux --override-arch amd64 "docker://$ref" "docker-archive:$cache/images/$f.tmp:$ref"
      else
        local bb
        bb=$(nix build nixpkgs#pkgsStatic.busybox --no-link --print-out-paths)/bin/busybox
        python3 -I "$here/mk-image.py" "$bb" "$cache/images/$f.tmp" "$ref"
      fi
      mv "$cache/images/$f.tmp" "$cache/images/$f"
    fi
    printf '%s\t%s\t%s\n' "$kind" "$ref" "$f" >>"$cache/images/MANIFEST.tsv"
  done <"$here/images.txt"
  # k3s's own system images (coredns, traefik, local-path, pause, klipper...).
  ln -sf ../k3s/k3s-airgap-images-amd64.tar.zst "$cache/images/k3s-airgap-images-amd64.tar.zst"
  # Only what images.txt names: a tar left over from an older images.txt stays out.
  (cd "$cache/images" && cut -f3 MANIFEST.tsv | xargs sha256sum -- k3s-airgap-images-amd64.tar.zst >SHA256SUMS)
  ln -sfn ../k3s "$cache/serve/k3s"
  ln -sfn ../images "$cache/serve/images"
  log "images: $(wc -l <"$cache/images/SHA256SUMS") files, $(du -shL "$cache/images" | cut -f1)"
}

# ghcr.io/o/n:tag@sha256:d -> the host registry's o/n:tag, same manifest digest.
mirror_image() {
  local ref=$1 name tag digest repo
  name=${ref%%@*}; digest=${ref#*@}; tag=${name##*:}; name=${name%:*}
  repo=${name#*/}
  start_registry
  if curl -fsS -o /dev/null -H 'Accept: application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "http://127.0.0.1:$p_reg/v2/$repo/manifests/$digest" 2>/dev/null; then
    log "image $ref: in the local registry"; return
  fi
  log "image $ref: mirroring"
  skopeo --policy "$here/policy.json" copy --quiet --preserve-digests --all --dest-tls-verify=false \
    "docker://$name@$digest" "docker://127.0.0.1:$p_reg/$repo:$tag"
}

fetch() { fetch_fcos; fetch_k3s; fetch_images; }

# --------------------------------------------------------- local artifact ----
# ARTIFACT=local: the same gitless path as production (OCIRepository, no git
# anywhere on the node), but the artifact is this checkout, pushed to a registry
# on the host and signed with a throwaway cosign key. Only the staged copy's
# gotk-sync.yaml differs from the repo: it names the local registry and key, so
# Flux's own reconcile of clusters/homelab-edge keeps pointing at it.
local_sync() {
  cat <<EOF
# Written by experiments/coreos-qemu/run.sh (ARTIFACT=local) into the staged
# artifact only; the repository's gotk-sync.yaml names ghcr.io.
---
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: flux-system
  namespace: flux-system
spec:
  interval: 1m
  url: oci://$guest_reg/$oci_repo
  insecure: true
  ref:
    tag: local
  verify:
    provider: cosign
    secretRef:
      name: cosign-pub
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: flux-system
  namespace: flux-system
spec:
  interval: 10m0s
  path: ./clusters/homelab-edge
  prune: true
  sourceRef:
    kind: OCIRepository
    name: flux-system
EOF
}

stage_artifact() {
  local lo=$cache/local-oci st=$cache/local-oci/stage
  mkdir -p "$lo"
  rm -rf "$st"; mkdir -p "$st"
  # What publish.yml pushes: the Flux-consumed directories, nothing else.
  cp -r "$repo/clusters" "$repo/apps" "$repo/infrastructure" "$repo/overlays" "$st/"
  local sync=$st/clusters/homelab-edge/flux-system/gotk-sync.yaml
  [[ -f $sync ]] || die "clusters/homelab-edge/flux-system/gotk-sync.yaml moved; update run.sh"
  local_sync >"$sync"
  # The cert-manager chart from the same registry (OCI HelmRepository), so a
  # node with no internet at all (NET=restricted) still converges.
  local cm=$st/infrastructure/controllers/cert-manager.yaml
  grep -qx '  url: https://charts.jetstack.io' "$cm" || die "cert-manager HelmRepository changed; update run.sh"
  sed -i "s|^  url: https://charts.jetstack.io\$|  type: oci\\n  insecure: true\\n  url: oci://$guest_reg/charts|" "$cm"
  # `run.sh roll` marks a revision with a ConfigMap Flux applies from the root.
  if [[ -n ${PROBE:-} ]]; then
    printf 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: coreos-qemu-probe\n  namespace: flux-system\ndata:\n  mark: "%s"\n' \
      "$PROBE" >"$st/clusters/homelab-edge/coreos-qemu-probe.yaml"
  fi
  if [[ ! -f $lo/cosign.key ]]; then
    # Throwaway test key, empty password: it signs a test artifact on loopback.
    (cd "$lo" && COSIGN_PASSWORD='' cosign generate-key-pair >/dev/null 2>&1) || die "cosign generate-key-pair failed"
  fi
}

# The cosign public key as the Secret verify.secretRef names.
cosign_secret() {
  local lo=$cache/local-oci
  printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: cosign-pub\n  namespace: flux-system\ntype: Opaque\nstringData:\n  cosign.pub: |\n'
  sed 's/^/    /' "$lo/cosign.pub"
}

start_registry() {
  local lo=$cache/local-oci
  mkdir -p "$lo/data" "$vm"
  pid_alive "$vm/registry.pid" && return
  cat >"$lo/config.yml" <<EOF
version: 0.1
log: {level: warn}
storage: {filesystem: {rootdirectory: $lo/data}, delete: {enabled: true}}
http: {addr: 127.0.0.1:$p_reg}
EOF
  nohup registry serve "$lo/config.yml" >"$vm/registry.log" 2>&1 &
  echo $! >"$vm/registry.pid"
  for _ in $(seq 50); do curl -fsS "http://127.0.0.1:$p_reg/v2/" >/dev/null 2>&1 && return; sleep 0.2; done
  die "registry did not start (port $p_reg busy? see $vm/registry.log)"
}

# The cert-manager chart version the HelmRelease pins, as an OCI chart.
push_chart() {
  local v lo=$cache/local-oci
  v=$(awk '/^ +chart:/{c=1} c && /version:/{print $2; exit}' "$repo/infrastructure/controllers/cert-manager.yaml")
  if curl -fsS -o /dev/null -H 'Accept: application/vnd.oci.image.manifest.v1+json' \
    "http://127.0.0.1:$p_reg/v2/charts/cert-manager/manifests/$v" 2>/dev/null; then return; fi
  mkdir -p "$lo/charts"
  HELM_CACHE_HOME=$cache/helm/cache HELM_CONFIG_HOME=$cache/helm/config HELM_DATA_HOME=$cache/helm/data \
    helm pull cert-manager --repo https://charts.jetstack.io --version "$v" -d "$lo/charts"
  HELM_CACHE_HOME=$cache/helm/cache HELM_CONFIG_HOME=$cache/helm/config HELM_DATA_HOME=$cache/helm/data \
    helm push "$lo/charts/cert-manager-$v.tgz" "oci://127.0.0.1:$p_reg/charts" --plain-http
}

# Push the staged tree as :<short sha> and :local, sign the digest. Rerun it
# (./run.sh push) while the node is up to see Flux pick up a new revision.
push_artifact() {
  local lo=$cache/local-oci ref sha rev digest t0
  start_registry
  stage_artifact
  sha=$(git -C "$repo" rev-parse HEAD 2>/dev/null || echo 0000000000000000000000000000000000000000)
  rev="local@sha1:$sha"
  ref=127.0.0.1:$p_reg/$oci_repo
  t0=$(now)
  digest=$(flux push artifact "oci://$ref:${sha::7}" --path="$lo/stage" --insecure-registry \
    --source="$(git -C "$repo" remote get-url origin 2>/dev/null || echo local)" --revision="$rev" \
    --output=json | jq -r .digest)
  [[ $digest == sha256:* ]] || die "flux push artifact returned no digest"
  push_chart
  flux tag artifact "oci://$ref:${sha::7}" --tag local >/dev/null
  COSIGN_PASSWORD='' cosign sign --yes --key "$lo/cosign.key" --tlog-upload=false --use-signing-config=false \
    --allow-insecure-registry "$ref@$digest" >"$vm/cosign.log" 2>&1 || { cat "$vm/cosign.log" >&2; die "cosign sign failed"; }
  echo "$digest" >"$lo/digest"
  log "artifact: $ref:local = $digest ($rev), pushed+signed in $(awk -v a="$(now)" -v b="$t0" 'BEGIN{printf "%.1f", a-b}') s"
}

# ---------------------------------------------------------------- build ----

build() {
  render
  mkdir -p "$vm/files"
  cp "$cache/render/flux-system.yaml" "$vm/files/flux-system.yaml"
  # cluster-vars: the key list of scripts/ci-cluster-vars.env, TEST values.
  {
    cat <<'HEAD'
apiVersion: v1
kind: Secret
metadata:
  name: cluster-vars
  namespace: flux-system
type: Opaque
stringData:
HEAD
    local k v
    while IFS='=' read -r k v; do
      [[ -z $k || $k == \#* ]] && continue
      case $k in
        SITE_HOST) v=${SITE_HOST:-lab.invalid} ;;
        *EMAIL) v=test@lab.invalid ;;
      esac
      printf '  %s: "%s"\n' "$k" "$v"
    done <"$repo/scripts/ci-cluster-vars.env"
  } >"$vm/files/cluster-vars.yaml"
  # ARTIFACT=local: the public key OCIRepository verify.secretRef names
  # (published mode verifies keyless against GitHub's OIDC identity instead).
  if [[ $artifact_mode == local ]]; then cosign_secret; else echo "# ARTIFACT=published: keyless verify, no key"; fi \
    >"$vm/files/cosign-pub.yaml"

  local keyfile=${SSH_PUBKEY_FILE:-} key
  if [[ -z $keyfile ]]; then
    local pubs=("$HOME"/.ssh/*.pub)
    keyfile=${pubs[0]}
  fi
  [[ -f $keyfile ]] || die "no ssh public key (set SSH_PUBKEY_FILE)"
  key=$(head -n1 "$keyfile")
  [[ $key == ssh-* || $key == ecdsa-* || $key == sk-* ]] || die "$keyfile is not an ssh public key"

  local url
  if [[ $source_mode == cache ]]; then url=http://$guest_cache/k3s/k3s
  else url=https://github.com/k3s-io/k3s/releases/download/$k3s_tag/k3s; fi
  sed -e "s|\${SSH_PUBKEY}|$key|" -e "s|\${K3S_URL}|$url|" -e "s|\${K3S_SHA256}|$K3S_SHA256|" \
    "$here/node.bu" >"$vm/node.rendered.bu"
  if grep -qF "\${" "$vm/node.rendered.bu"; then die "unfilled placeholder in node.bu"; fi
  butane --strict --files-dir "$vm/files" "$vm/node.rendered.bu" >"$vm/node.ign"
  log "ignition: $(wc -c <"$vm/node.ign") bytes (source=$source_mode artifact=$artifact_mode)"
}

# ------------------------------------------------------------------- vm ----

pid_alive() { [[ -f $1 ]] && kill -0 "$(cat "$1")" 2>/dev/null; }
vm_alive() { pid_alive "$vm/qemu.pid"; }
sshc() {
  ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    -o BatchMode=yes -o ConnectTimeout=3 -o ForwardX11=no -o ForwardAgent=no -p "$p_ssh" core@127.0.0.1 "$@"
}
k() { sshc sudo /usr/local/bin/k3s kubectl "$@"; }
now() { date +%s.%N; }

start_cache_server() {
  pid_alive "$vm/cache.pid" && return
  [[ -d $cache/serve/images ]] || die "cache is empty: run ./run.sh fetch"
  # cd away from the cache first: python -I must not import from the served tree.
  cd /
  nohup python3 -I -m http.server "$p_cache" --bind 127.0.0.1 --directory "$cache/serve" \
    >"$vm/cache-server.log" 2>&1 &
  echo $! >"$vm/cache.pid"
  cd - >/dev/null
  sleep 1
  pid_alive "$vm/cache.pid" || die "cache server did not start (port $p_cache busy?)"
}

up() {
  if vm_alive; then log "already running (pid $(cat "$vm/qemu.pid"))"; return; fi
  mkdir -p "$vm"
  fetch_fcos
  if [[ $source_mode == cache ]]; then fetch_k3s; fetch_images; fi
  build
  if [[ $source_mode == cache ]]; then start_cache_server; fi
  if [[ $artifact_mode == local ]]; then push_artifact; fi
  if [[ ! -f $vm/disk.qcow2 ]]; then
    qemu-img create -q -f qcow2 -b "$cache/base/$fcos_name" -F qcow2 "$vm/disk.qcow2" 20G
  fi
  local nd="user,id=n0,hostfwd=tcp:127.0.0.1:$p_ssh-:22,hostfwd=tcp:127.0.0.1:$p_https-:443"
  nd+=",hostfwd=tcp:127.0.0.1:$p_http-:80,hostfwd=tcp:127.0.0.1:$p_api-:6443"
  if [[ $source_mode == cache ]]; then nd+=",guestfwd=tcp:$guest_cache:80-cmd:socat - TCP:127.0.0.1:$p_cache"; fi
  if [[ $artifact_mode == local || $source_mode == cache ]]; then nd+=",guestfwd=tcp:$guest_reg-cmd:socat - TCP:127.0.0.1:$p_reg"; fi
  if [[ $net == restricted ]]; then nd+=",restrict=on"; fi
  : >"$vm/console.log"
  now >"$vm/t0"
  qemu-system-x86_64 -machine q35,accel=kvm -cpu host -smp "$cpus" -m "$mem" \
    -display none -serial "file:$vm/console.log" -daemonize -pidfile "$vm/qemu.pid" \
    -drive "if=virtio,file=$vm/disk.qcow2,format=qcow2" \
    -fw_cfg "name=opt/com.coreos/config,file=$vm/node.ign" \
    -netdev "$nd" -device virtio-net-pci,netdev=n0 -device virtio-rng-pci
  printf '%s MiB (net=%s source=%s artifact=%s)\n' "$mem" "$net" "$source_mode" "$artifact_mode" >"$vm/mode"
  log "qemu pid $(cat "$vm/qemu.pid"): ${mem} MiB, $cpus vCPU, net=$net, source=$source_mode, artifact=$artifact_mode"
  [[ ${NOWAIT:-} == 1 ]] || timeline
}

# Poll the guest once a second and print when each stage first became true.
timeline() {
  local t0 deadline=${TIMEOUT_S:-1500} stage ts=() names=(ssh node-ready flux-source-ready apps-ready site-ready)
  t0=$(<"$vm/t0")
  : >"$vm/timeline.tsv"
  local probe
  # site-ready is a Ready pod, not the Deployment's Available condition: the
  # edge runs one replica with maxUnavailable 1, so Available is True at once.
  read -r -d '' probe <<'PROBE' || true
k="sudo /usr/local/bin/k3s kubectl"
n=$($k get nodes --no-headers 2>/dev/null | awk '{print $2}' | head -n1)
s=$($k -n flux-system get ocirepository flux-system -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)
a=$($k -n flux-system get kustomization apps -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)
d=$($k -n vishnefske get deploy site -o jsonpath='{.status.readyReplicas}' 2>/dev/null)
echo "$n|$s|$a|$d"
PROBE
  local out n s a d t
  while :; do
    t=$(now)
    if awk -v a="$t" -v b="$t0" -v c="$deadline" 'BEGIN{exit !(a-b>c)}'; then log "timeline: gave up after ${deadline}s"; break; fi
    vm_alive || die "qemu exited"
    if [[ -z ${ts[0]:-} ]] && sshc true 2>/dev/null; then ts[0]=$t; fi
    if [[ -n ${ts[0]:-} ]]; then
      out=$(sshc "$probe" 2>/dev/null || true)
      IFS='|' read -r n s a d <<<"$out"
      if [[ -z ${ts[1]:-} && $n == Ready ]]; then ts[1]=$t; fi
      if [[ -z ${ts[2]:-} && $s == True ]]; then ts[2]=$t; fi
      if [[ -z ${ts[3]:-} && $a == True ]]; then ts[3]=$t; fi
      if [[ -z ${ts[4]:-} && ${d:-0} -ge 1 ]]; then ts[4]=$t; fi
      if [[ -n ${ts[3]:-} && -n ${ts[4]:-} ]]; then break; fi
      # live mode has no cached images: apps Ready is the end of the road
      if [[ $source_mode == live && -n ${ts[3]:-} ]]; then break; fi
    fi
    sleep 1
  done
  for stage in 0 1 2 3 4; do
    if [[ -n ${ts[$stage]:-} ]]; then
      printf '%-22s %7.1f s\n' "${names[$stage]}" "$(awk -v a="${ts[$stage]}" -v b="$t0" 'BEGIN{print a-b}')" | tee -a "$vm/timeline.tsv"
    else
      printf '%-22s %7s\n' "${names[$stage]}" "never" | tee -a "$vm/timeline.tsv"
    fi
  done
}

# When each Flux object became Ready, in seconds after the guest kernel started
# (qemu starts ~2 s before that): explains where the time between the stages goes.
events() {
  vm_alive || die "vm not running"
  local now_up objs
  now_up=$(sshc "echo \$(date +%s) \$(cut -d' ' -f1 /proc/uptime)")
  objs=$(k get ocirepository,kustomization,helmrelease -A -o json)
  jq -r --arg nu "$now_up" '
    ($nu | split(" ") | map(tonumber)) as [$now, $up]
    | ($now - $up) as $boot
    | .items[]
    | [(.kind + "/" + .metadata.name),
       (([.status.conditions[]? | select(.type=="Ready" and .status=="True") | .lastTransitionTime][0]
         // "-") | if . == "-" then "not ready" else ((fromdateiso8601 - $boot) | floor | tostring + " s") end)]
    | @tsv' <<<"$objs" | sort -t$'\t' -k2 -n
}

# Push a new revision to the running node and time how long until Flux has
# applied it (the probe ConfigMap carries the new mark). The OCIRepository
# polls every 1m, so this measures interval + pull + verify + apply.
roll() {
  [[ $artifact_mode == local ]] || die "roll needs ARTIFACT=local"
  vm_alive || die "vm not running"
  local mark t0 got
  mark=$(date +%s)
  PROBE=$mark push_artifact
  t0=$(now)
  while :; do
    got=$(k -n flux-system get configmap coreos-qemu-probe -o jsonpath='{.data.mark}' 2>/dev/null || true)
    [[ $got == "$mark" ]] && break
    awk -v a="$(now)" -v b="$t0" 'BEGIN{exit !(a-b>300)}' && die "revision not applied after 300 s"
    sleep 1
  done
  printf 'roll: new revision applied %.1f s after push\n' "$(awk -v a="$(now)" -v b="$t0" 'BEGIN{print a-b}')"
}

kubeconfig() {
  sshc sudo cat /etc/rancher/k3s/k3s.yaml | sed "s|https://127.0.0.1:6443|https://127.0.0.1:$p_api|" >"$vm/kubeconfig"
  chmod 600 "$vm/kubeconfig"
}

status() {
  if ! vm_alive; then echo "vm: not running"; return 1; fi
  local mode
  mode=$(cat "$vm/mode" 2>/dev/null || printf '%s MiB (net=%s source=%s artifact=%s)' "$mem" "$net" "$source_mode" "$artifact_mode")
  echo "vm: pid $(cat "$vm/qemu.pid"), $mode"
  k get nodes -o wide
  k get pods -A
  kubeconfig
  flux --kubeconfig "$vm/kubeconfig" get sources oci -A || true
  flux --kubeconfig "$vm/kubeconfig" get kustomizations -A || true
  k get helmreleases,certificates,clusterissuers -A || true
  k -n vishnefske get deploy || true
}

memory() {
  vm_alive || die "vm not running"
  echo "== guest: free -m"
  sshc free -m
  echo "== guest: RSS (MiB) of the big processes"
  sshc "ps -eo rss,comm --sort=-rss | head -n 8 | awk 'NR==1{print;next}{printf \"%8.0f %s\\n\", \$1/1024, \$2}'"
  echo "== host: qemu (VmRSS, MiB)"
  awk '/VmRSS/{printf "%.0f\n", $2/1024}' "/proc/$(cat "$vm/qemu.pid")/status"
}

down() {
  if vm_alive; then
    local pid
    pid=$(cat "$vm/qemu.pid")
    sshc sudo systemctl poweroff 2>/dev/null || true
    local waited=0
    while kill -0 "$pid" 2>/dev/null && (( waited++ < 120 )); do sleep 1; done
    if kill -0 "$pid" 2>/dev/null; then log "guest did not power off, killing qemu $pid"; kill "$pid"; fi
  fi
  if pid_alive "$vm/cache.pid"; then kill "$(cat "$vm/cache.pid")"; fi
  if pid_alive "$vm/registry.pid"; then kill "$(cat "$vm/registry.pid")"; fi
  rm -f "$vm/qemu.pid" "$vm/cache.pid" "$vm/registry.pid"
  log "down"
}

clean() {
  down
  : "${vm:?}"
  rm -rf "$vm"
  if [[ ${1:-} == all ]]; then : "${cache:?}"; rm -rf "$cache"; fi
  log "clean${1:+ $1}"
}

cmd=${1:-help}
shift || true
case $cmd in
  fetch) fetch ;;
  build) mkdir -p "$vm"; build ;;
  push) mkdir -p "$vm"; [[ $artifact_mode == local ]] || die "push needs ARTIFACT=local"; push_artifact ;;
  roll) roll ;;
  up) up ;;
  status) status ;;
  mem) memory ;;
  events) events ;;
  ssh) sshc "$@" ;;
  kubeconfig) kubeconfig ;;
  down) down ;;
  clean) clean "$@" ;;
  *) sed -n '2,/^set -euo/{/^set -euo/d;p}' "${BASH_SOURCE[0]}" ;;
esac
