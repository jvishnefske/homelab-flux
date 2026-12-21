#!/usr/bin/env bash
# The mesh router's provisioning script (mesh/provision.yaml, ConfigMap
# mesh-pki, key mesh-pki.sh), run offline against SoftHSM2 instead of the
# Wyse's TPM.
#
# The script under test is extracted from the manifest, not copied, so the
# thing exercised here is exactly what the Job runs. SoftHSM stands in for
# the TPM (MESH_PKI_BACKEND=softhsm), and two stubs stand in for the
# cluster: a file-backed `kubectl` and an openssl-based `mw-pki`. What that
# leaves unproven is mw-pki itself -- that it accepts an RSA certification
# request for the router and signs it through a PKCS#11 token -- which is
# gated in the middleware repo (scripts/mesh-pki-rehearsal.sh, CI job
# `mesh-pki`). Everything that is this repo's logic is proven here: the
# refusal to issue before the ceremony, idempotence, renewal at two thirds
# of the lifetime, reissue when the root changes, the shape of ConfigMap
# zenohd-tls, and that no private key is ever published.
#
# Needs: openssl with OpenSSL 3's pkcs11-provider activatable, softhsm2-util,
# pkcs11-tool (OpenSC), bash, awk, sed. It never skips: a missing tool is a
# failure, because a check that quietly does nothing is worse than none.
#
#   apps/vishnefske/mesh/provision-test.sh
#   KEEP=1 apps/vishnefske/mesh/provision-test.sh      # keep the work dir
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
manifest=$here/provision.yaml

for t in openssl softhsm2-util pkcs11-tool awk sed; do
  command -v "$t" >/dev/null || { echo "$t not found" >&2; exit 2; }
done

# The SoftHSM2 module and the pkcs11 provider, wherever this host keeps them.
module=${SOFTHSM2_LIB:-}
if [[ -z $module ]]; then
  for m in /usr/lib/softhsm/libsofthsm2.so \
           /usr/lib/x86_64-linux-gnu/softhsm/libsofthsm2.so \
           /usr/lib64/pkcs11/libsofthsm2.so; do
    [[ -e $m ]] && module=$m && break
  done
fi
[[ -n $module && -e $module ]] || { echo "SoftHSM2 module not found: set SOFTHSM2_LIB" >&2; exit 2; }
provider=${PKCS11_PROVIDER_SO:-}
if [[ -z $provider ]]; then
  for p in /usr/lib/x86_64-linux-gnu/ossl-modules/pkcs11.so \
           /usr/lib64/ossl-modules/pkcs11.so \
           /usr/lib/ossl-modules/pkcs11.so; do
    [[ -e $p ]] && provider=$p && break
  done
fi
[[ -n $provider && -e $provider ]] || {
  echo "OpenSSL 3's pkcs11-provider not found: set PKCS11_PROVIDER_SO" >&2; exit 2; }

w=${WORK:-$(mktemp -d)}
mkdir -p "$w"; chmod 700 "$w"
cleanup() { if [[ ${KEEP:-} == 1 ]]; then echo "kept $w"; else rm -rf "$w"; fi; }
trap cleanup EXIT
echo "work dir $w"

fails=0
ok()   { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; fails=$((fails + 1)); }
# `must MSG cmd...` asserts the command succeeds and `mustnt` that it fails.
# As functions, so that a failing assertion is never confused with a failing
# report (shellcheck SC2015 on `a && ok || fail`).
must()   { local m=$1; shift; if "$@" >/dev/null 2>&1; then ok "$m"; else fail "$m"; fi; }
mustnt() { local m=$1; shift; if "$@" >/dev/null 2>&1; then fail "$m"; else ok "$m"; fi; }
said()   { local needle=$1; grep -qF -- "$needle" "$w/out"; }

# ---- the script under test, straight out of the manifest ---------------
awk '
  /^  mesh-pki\.sh: \|$/ { inside = 1; next }
  inside && /^    / { sub(/^    /, ""); print; next }
  inside && /^[^ ]/ { inside = 0 }
  inside && /^$/ { print "" }
' "$manifest" >"$w/mesh-pki.sh"
[[ -s $w/mesh-pki.sh ]] || { echo "could not extract mesh-pki.sh from $manifest" >&2; exit 2; }
grep -q 'waiting for the root ceremony' "$w/mesh-pki.sh" \
  || { echo "the extracted script does not look like mesh-pki.sh" >&2; exit 2; }
echo "extracted $(wc -l <"$w/mesh-pki.sh") lines of mesh-pki.sh"

# ---- a throwaway three-layer hierarchy, in software --------------------
readonly ca_key_usage='keyUsage=critical,keyCertSign,cRLSign'
ca=$w/ca; mkdir -p "$ca"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 2 -sha384 \
  -subj "/O=test/CN=test mesh root CA" -keyout "$ca/root.key" -out "$ca/root.crt" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:1" \
  -addext "$ca_key_usage" 2>/dev/null
# A second root, to prove a chain under the wrong one is reissued.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 2 -sha384 \
  -subj "/O=test/CN=other root CA" -keyout "$ca/other-root.key" -out "$ca/other-root.crt" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:1" \
  -addext "$ca_key_usage" 2>/dev/null

# The issuing CA's key. On the Wyse it is in the TPM and mw-pki signs
# through it; here it is a file and the mw-pki stub signs with openssl.
openssl ecparam -name prime256v1 -genkey -noout -out "$ca/issuing.key" 2>/dev/null
openssl req -new -key "$ca/issuing.key" -subj "/O=test/CN=test zenoh CA" -out "$ca/issuing.csr" 2>/dev/null
issue_ca() { # issue_ca <root-name> <out>
  local root_name=$1 out_path=$2
  printf '%s\n' 'basicConstraints=critical,CA:TRUE,pathlen:0' \
    "$ca_key_usage" \
    'extendedKeyUsage=serverAuth,clientAuth' \
    'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid:always' >"$ca/ext"
  openssl x509 -req -in "$ca/issuing.csr" -CA "$ca/$root_name.crt" -CAkey "$ca/$root_name.key" \
    -CAcreateserial -days 2 -sha384 -extfile "$ca/ext" -out "$out_path" 2>/dev/null
}
issue_ca root "$ca/issuing.crt"
# A genuinely different issuing CA under the other root: a different key, so
# a chain issued under the first hierarchy cannot verify under the second.
# (Re-certifying the *same* issuing key under a new root legitimately leaves
# the old leaves valid, which is why that is not the case under test.)
openssl ecparam -name prime256v1 -genkey -noout -out "$ca/issuing2.key" 2>/dev/null
openssl req -new -key "$ca/issuing2.key" -subj "/O=test/CN=test zenoh CA 2" -out "$ca/issuing2.csr" 2>/dev/null
printf '%s\n' 'basicConstraints=critical,CA:TRUE,pathlen:0' \
  "$ca_key_usage" \
  'extendedKeyUsage=serverAuth,clientAuth' \
  'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid:always' >"$ca/ext"
openssl x509 -req -in "$ca/issuing2.csr" -CA "$ca/other-root.crt" -CAkey "$ca/other-root.key" \
  -CAcreateserial -days 2 -sha384 -extfile "$ca/ext" -out "$ca/issuing2.crt" 2>/dev/null
# And the self-signed form, which is what is on the Wyse before the ceremony.
openssl req -x509 -new -key "$ca/issuing.key" -days 2 -sha256 \
  -subj "/O=test/CN=test zenoh CA" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "$ca_key_usage" \
  -out "$ca/issuing-selfsigned.crt" 2>/dev/null

# The host's /persist/edge-ca/zenoh, as the pod mounts it.
hostca=$w/hostca; mkdir -p "$hostca"
# The router Deployment exists from the start, so the "roll the pod" path is
# the one under test rather than the "not deployed yet" one.
mkdir -p "$w/k8s/deployment/mesh-zenohd"; : >"$w/k8s/deployment/mesh-zenohd/spec"

# ---- stubs -------------------------------------------------------------
bin=$w/bin; mkdir -p "$bin"
store=$w/k8s; mkdir -p "$store"

# A file-backed kubectl: objects under $K8S_STORE/<kind>/<name>/<key>.
cat >"$bin/kubectl" <<'STUB'
#!/usr/bin/env bash
# Only what mesh-pki.sh uses. Everything else is a loud failure, so the
# script cannot quietly depend on something this test does not model.
set -euo pipefail
s=${K8S_STORE:?}
log=$s/.calls
kind_dir() { case $1 in secret|secrets) echo "$s/secret";; configmap|configmaps|cm) echo "$s/configmap";;
                        deploy|deployment|deployments) echo "$s/deployment";;
                        *) echo "kubectl stub: unknown kind $1" >&2; exit 64;; esac; }
echo "$*" >>"$log"
case ${1:-} in
get)
  d=$(kind_dir "$2"); name=$3; shift 3
  [[ -d $d/$name ]] || { echo "Error from server (NotFound): $name not found" >&2; exit 1; }
  if [[ ${1:-} == -o ]]; then
    path=${2#jsonpath=}; path=${path#\{.data.}; path=${path%\}}
    [[ -s $d/$name/$path ]] || exit 0
    if [[ $d == */secret ]]; then base64 -w0 <"$d/$name/$path"; else cat "$d/$name/$path"; fi
  fi
  ;;
create)
  d=$(kind_dir "$2"); shift 2
  [[ ${1:-} == generic ]] && shift      # `create secret generic <name>`
  name=$1; shift
  dry=0 out=""
  args=()
  while [[ $# -gt 0 ]]; do
    case $1 in
      generic) ;;
      --dry-run=client) dry=1 ;;
      -o) out=$2; shift ;;
      --from-file=*) args+=("${1#--from-file=}") ;;
      *) echo "kubectl stub: unknown create flag $1" >&2; exit 64 ;;
    esac
    shift
  done
  tmp=$(mktemp -d)
  for a in "${args[@]}"; do cp "${a#*=}" "$tmp/${a%%=*}"; done
  if [[ $dry == 1 ]]; then
    # A stand-in manifest `apply -f -` can read back.
    { echo "#name:$name"; echo "#dir:$(basename "$d")"
      for f in "$tmp"/*; do echo "#file:$(basename "$f")"; base64 -w0 <"$f"; echo; done; }
    rm -rf "$tmp"; exit 0
  fi
  [[ ! -d $d/$name ]] || { echo "Error from server (AlreadyExists): $name" >&2; exit 1; }
  mkdir -p "$d/$name"; cp "$tmp"/* "$d/$name/"; rm -rf "$tmp"
  ;;
apply)
  # Reads the stand-in manifest `create --dry-run` wrote.
  name="" kinddir="" key=""
  while IFS= read -r line; do
    case $line in
      "#name:"*) name=${line#\#name:} ;;
      "#dir:"*)  kinddir=${line#\#dir:} ;;
      "#file:"*) key=${line#\#file:} ;;
      *) mkdir -p "$s/$kinddir/$name"; printf '%s' "$line" | base64 -d >"$s/$kinddir/$name/$key" ;;
    esac
  done
  ;;
rollout) [[ $2 == restart ]] || { echo "kubectl stub: $*" >&2; exit 64; }; echo rolled >>"$s/.rollouts" ;;
*) echo "kubectl stub: unsupported: $*" >&2; exit 64 ;;
esac
STUB

# mw-pki's `server` role, with openssl and the issuing CA's software key.
# The real one signs through the token and writes the same profile.
cat >"$bin/mw-pki" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == server ]] || { echo "mw-pki stub: only `server`: $*" >&2; exit 64; }
shift
[[ $1 == --key ]] || { echo "mw-pki stub: expected --key" >&2; exit 64; }
shift 2
cacert=$1 csr=$2 out=$3; shift 3
[[ -n ${MW_PKI_PIN:-} ]] || { echo "mw-pki stub: MW_PKI_PIN is unset" >&2; exit 1; }
san=""
for s in "$@"; do san="${san:+$san,}DNS:$s"; done
ext=$(mktemp)
printf '%s\n' 'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature' \
  'extendedKeyUsage=serverAuth' 'subjectKeyIdentifier=hash' \
  'authorityKeyIdentifier=keyid:always' "subjectAltName=$san" >"$ext"
# The CA certificate must be the one for the signing key, as mw-pki checks.
openssl x509 -in "$cacert" -noout -pubkey >"$ext.capub"
openssl pkey -in "${MW_PKI_STUB_KEY:?}" -pubout >"$ext.keypub"
cmp -s "$ext.capub" "$ext.keypub" || { echo "mw-pki stub: CA.crt is not for --key" >&2; exit 1; }
openssl x509 -req -in "$csr" -CA "$cacert" -CAkey "$MW_PKI_STUB_KEY" \
  -set_serial "0x$(openssl rand -hex 16)" -days "${MW_PKI_STUB_DAYS:-90}" -sha256 \
  -copy_extensions none -extfile "$ext" -out "$out" 2>/dev/null
rm -f "$ext" "$ext.capub" "$ext.keypub"
STUB
chmod 755 "$bin/kubectl" "$bin/mw-pki"

# openssl with the pkcs11 provider active, as both images configure it.
cat >"$w/openssl.cnf" <<EOF
openssl_conf = openssl_init
[openssl_init]
providers = provider_sect
[provider_sect]
default = default_sect
pkcs11 = pkcs11_sect
[default_sect]
activate = 1
[pkcs11_sect]
module = $provider
pkcs11-module-path = $module
activate = 1
EOF

export SOFTHSM2_CONF=$w/softhsm2.conf
mkdir -p "$w/tokens"; chmod 700 "$w/tokens"
printf 'directories.tokendir = %s\nobjectstore.backend = file\nlog.level = ERROR\nslots.removable = false\n' \
  "$w/tokens" >"$SOFTHSM2_CONF"

# ---- run the script ----------------------------------------------------
mkdir -p "$w/tmp"
run() { # run <label> [NAME=value...]
  local label=$1; shift
  : >"$w/out"
  if env PATH="$bin:$PATH" \
      K8S_STORE="$store" \
      OPENSSL_CONF="$w/openssl.cnf" \
      PKCS11_MODULE="$module" \
      MW_PKI_BIN="$bin/mw-pki" \
      MW_PKI_STUB_KEY="$ca/issuing.key" \
      MW_PKI_PIN=not-a-real-pin \
      MESH_PKI_BACKEND=softhsm \
      NAMESPACE=vishnefske SITE_HOST=example.org MESH_ORG=test \
      MESH_CA_CHAIN="$hostca/ca.crt" MESH_CA_ROOT="$hostca/root.crt" \
      EDGE_CA_STORE="$w/unused" ROUTER_STORE="$w/tokens" \
      ROUTER_KEY_BITS=2048 TMPDIR="$w/tmp" HOME="$w/tmp" \
      "$@" bash "$w/mesh-pki.sh" >"$w/out" 2>&1
  then echo "(exit 0)" >>"$w/out"
  else echo "(exit $?)" >>"$w/out"
  fi
  echo "--- $label"
  sed 's/^/    /' "$w/out"
}
published() { [[ -s $store/configmap/zenohd-tls/chain ]]; }
rollouts()  { if [[ -s $store/.rollouts ]]; then wc -l <"$store/.rollouts"; else echo 0; fi; }
cm()        { echo "$store/configmap/zenohd-tls/$1"; }

# 1. nothing installed at all.
run "no ca.crt on the host"
must   "no ca.crt: waits" said "waiting for the root ceremony"
mustnt "no ca.crt: publishes nothing" published
must   "no ca.crt: exits 0, so the CronJob is not an alert" said "(exit 0)"

# 2. the self-signed zenoh-ca, which is what is on the Wyse today.
cp "$ca/issuing-selfsigned.crt" "$hostca/ca.crt"
run "the self-signed issuing CA"
must   "self-signed CA: says so" said "still self-signed"
mustnt "self-signed CA: never issues under the old root" published

# 3. the chain installed but no root.crt beside it.
cat "$ca/issuing.crt" "$ca/root.crt" >"$hostca/ca.crt"
run "chain installed, root.crt missing"
must   "no root.crt: waits" said "no $hostca/root.crt yet"
mustnt "no root.crt: publishes nothing" published

# 4. the ceremony has happened: issue.
cp "$ca/root.crt" "$hostca/root.crt"
run "after the ceremony"
must "issued: ConfigMap zenohd-tls written" published
for k in ca chain key; do
  must "zenohd-tls has '$k'" test -s "$(cm "$k")"
done
must "zenohd-tls 'ca' is the root, not the issuing CA" cmp -s "$(cm ca)" "$ca/root.crt"
must "zenohd-tls 'chain' is leaf + issuing CA" \
  test "$(grep -c 'BEGIN CERTIFICATE' "$(cm chain)")" = 2
mustnt "no private key anywhere in zenohd-tls" \
  grep -qrE 'BEGIN (EC |RSA |ENCRYPTED )?PRIVATE KEY' "$store/configmap/zenohd-tls/"
must "zenohd-tls 'key' is a PKCS#11 URI, not a key" \
  grep -q 'BEGIN PKCS#11 PROVIDER URI' "$(cm key)"
grep -v 'PKCS#11 PROVIDER URI' "$(cm key)" | base64 -d >"$w/uri"
must "the URI names the mounted PIN, not this pod's copy" \
  grep -qF "pin-source=file:/etc/mesh/router-pin/pin" "$w/uri"
# The leaf really verifies to the root through the issuing CA, as a server.
awk '/BEGIN CERT/{n++} n==1{print} /END CERT/{if(n==1) exit}' "$(cm chain)" >"$w/leaf.pem"
must "the published leaf verifies as a server under the root" \
  openssl verify -x509_strict -purpose sslserver -CAfile "$ca/root.crt" \
  -untrusted "$ca/issuing.crt" "$w/leaf.pem"
openssl x509 -in "$w/leaf.pem" -noout -ext subjectAltName >"$w/san"
must "the leaf carries the router's SAN" grep -qF "DNS:mesh.updates.example.org" "$w/san"
openssl x509 -in "$w/leaf.pem" -noout -text >"$w/leaf.txt"
must "the leaf's key is the RSA token key" \
  grep -qF "Public Key Algorithm: rsaEncryption" "$w/leaf.txt"
must "Secret mesh-router-pin created" test -s "$store/secret/mesh-router-pin/pin"
mustnt "the PIN is never printed" grep -qF "$(cat "$store/secret/mesh-router-pin/pin")" "$w/out"
r1=$(rollouts)

# 5. idempotent: a second run changes nothing.
cp "$(cm chain)" "$w/chain-1"
run "rerun with a current certificate"
must "rerun: reports current" said "zenohd-tls is current"
must "rerun: the chain is untouched" cmp -s "$w/chain-1" "$(cm chain)"
must "rerun: no pod roll" test "$(rollouts)" = "$r1"

# 6. renewal: a certificate with less than a third of its life left is
# reissued. CERT_DAYS=3000 makes the renew threshold 1000 days, which the
# 90-day certificate above is well inside.
run "two thirds of the life gone" CERT_DAYS=3000
must   "renewal: reissues past two thirds of the lifetime" said "stale, under another root"
mustnt "renewal: a new chain was published" cmp -s "$w/chain-1" "$(cm chain)"
must   "renewal: rolled the pod" test "$(rollouts)" -gt "$r1"

# 7. a chain that does not verify under the installed root is replaced, not
# kept: a different hierarchy entirely, as a rotation of the issuing key
# would be.
cp "$(cm chain)" "$w/chain-2"
cp "$ca/other-root.crt" "$hostca/root.crt"
cat "$ca/issuing2.crt" "$ca/other-root.crt" >"$hostca/ca.crt"
run "a new hierarchy" MW_PKI_STUB_KEY="$ca/issuing2.key"
mustnt "a chain that no longer verifies is replaced" cmp -s "$w/chain-2" "$(cm chain)"
must   "zenohd-tls 'ca' follows the new root" cmp -s "$(cm ca)" "$ca/other-root.crt"
awk '/BEGIN CERT/{n++} n==1{print} /END CERT/{if(n==1) exit}' "$(cm chain)" >"$w/leaf2.pem"
must   "the new chain verifies under the new root" \
  openssl verify -x509_strict -purpose sslserver -CAfile "$ca/other-root.crt" \
  -untrusted "$ca/issuing2.crt" "$w/leaf2.pem"

# 8. the token and key are reused, not remade: one key for the whole run.
keys=$(pkcs11-tool --module "$module" --token-label mesh-router \
         --list-objects --type pubkey 2>/dev/null | grep -c 'Public Key Object' || true)
must "exactly one router key in the token after five runs" test "$keys" = 1

echo "$fails failure(s)"
[[ $fails == 0 ]]
