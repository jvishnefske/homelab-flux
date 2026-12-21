#!/usr/bin/env bash
# Offline check of mesh/haproxy.cfg and mesh/zenohd.json5 against a real
# HAProxy and a real zenohd (MESH.md, "Checking the config"). A throwaway
# three-layer hierarchy, temp copies of both configs on 127.0.0.1, then:
#
#   level 2  the front end. Both configs load (`haproxy -c`, and a bad ACL
#            makes zenohd exit); a client chain of leaf + issuing CA against
#            the root completes TLS 1.3 and verifies at depth 2; tool-t1 is
#            routed to the UNIX SOCKET and kd240-t1 to the TCP backend; a
#            tool- CN not on the operator allowlist, a CN of neither shape,
#            no certificate, a leaf without its intermediate and a
#            certificate under another root are all refused; a session
#            resumes; and the ws listener upgrades on any path, no cert.
#   level 3  (--acl PYTHON) acl_test.py's behaviour cases through the front
#            end, with a Python that has eclipse-zenoh of zenohd's version;
#            once with the devices as clients of the router, once behind a
#            second zenohd that links to it router-to-router (the KD240's
#            way).
#
# The router key here is a SOFTWARE RSA key. The config is identical apart
# from where the key comes from; the PKCS#11 path (the real key lives in the
# Wyse's TPM and cannot leave it) is proven by the vishnefske.com image
# build and by middleware's `mesh-pki` CI job, both against a real
# non-extractable SoftHSM key. See MESH.md, "Why the router key is RSA".
#
# Needs: zenohd (ZENOHD=/path, or on PATH; e.g.
#   nix build github:jvishnefske/middleware/<rev>#zenohd), haproxy >= 3.3
#   (HAPROXY=/path or on PATH), openssl, curl, socat, bash.
#   For --acl: python3 -m venv V && V/bin/pip install eclipse-zenoh==<zenohd version>
#
#   ./check.sh                     level 2
#   ./check.sh --acl V/bin/python  levels 2 and 3
#
# The front end listens on 19447, zenohd's board listener on 19448, its ws
# listener on 19000 and level 3's edge router on 19450; CHECK_TLS_PORT,
# CHECK_TCP_PORT, CHECK_WS_PORT and CHECK_EDGE_PORT move them. The script
# refuses to start if any of the four is already in use -- otherwise the
# handshakes go to somebody else's listener and every case "passes".
#
# The live mesh/*.cfg, *.json5 and *.lst are never modified. KEEP=1 keeps the
# work dir (certs, configs, haproxy.log, zenohd.log); WORK=<dir> puts it
# there (absent or empty). CONF=<file> checks another copy of zenohd.json5,
# HACONF=<file> another copy of haproxy.cfg.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
conf=${CONF:-$here/zenohd.json5}
haconf=${HACONF:-$here/haproxy.cfg}
py=""
if [[ ${1:-} == --acl ]]; then py=${2:?--acl needs a python with eclipse-zenoh}; fi
zenohd=${ZENOHD:-$(command -v zenohd || true)}
[[ -x $zenohd ]] || { echo "zenohd not found: set ZENOHD or put it on PATH" >&2; exit 2; }
haproxy=${HAPROXY:-$(command -v haproxy || true)}
[[ -x $haproxy ]] || { echo "haproxy not found: set HAPROXY or put it on PATH" >&2; exit 2; }
for t in openssl curl socat; do command -v $t >/dev/null || { echo "$t not found" >&2; exit 2; }; done

# WORK must be absent or empty; on exit only what this script made goes.
created=0
if [[ -n ${WORK:-} ]]; then
  work=$WORK
  if [[ -e $work ]]; then
    [[ -d $work && -z $(ls -A "$work") ]] || { echo "WORK=$work exists and is not an empty directory" >&2; exit 2; }
  else
    mkdir -p "$work"; created=1
  fi
else
  work=$(mktemp -d); created=1
fi
chmod 700 "$work"
pids=()
# shellcheck disable=SC2329  # invoked by the EXIT trap below, which shellcheck 0.11 does not follow
cleanup() {
  # Every statement here ends in `|| true`. Without it `set -e` exits the
  # shell from inside the trap the moment a `kill` finds a process already
  # gone -- which both leaves the rest of the children running (holding the
  # loopback ports, so the next run finds them in use) and makes a clean run
  # report failure. TERM then KILL, because a leftover haproxy or zenohd is
  # worse than an abrupt one.
  local p
  for p in "${pids[@]:-}"; do [[ -n $p ]] && kill "$p" 2>/dev/null || true; done
  sleep 0.5
  for p in "${pids[@]:-}"; do [[ -n $p ]] && kill -9 "$p" 2>/dev/null || true; done
  # socat forks a child per connection and those are not in pids; so is any
  # process that outlived its parent's TERM.
  pkill -9 -P $$ 2>/dev/null || true
  wait 2>/dev/null || true
  if [[ ${KEEP:-} == 1 ]]; then echo "kept $work"
  elif [[ $created == 1 ]]; then rm -rf "$work"
  else find "$work" -mindepth 1 -delete; fi
}
trap cleanup EXIT

fails=0
ok()   { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; fails=$((fails + 1)); }

TLS=${CHECK_TLS_PORT:-19447} TCP=${CHECK_TCP_PORT:-19448} WS=${CHECK_WS_PORT:-19000}
EDGE=${CHECK_EDGE_PORT:-19450}
sock=$work/run/zenohd.sock
mkdir -p "$work/run" "$work/tls" "$work/operators"

listening() {
  local port=$1
  (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null
}

# A port already in use is the one failure that looks like a pass: the
# handshakes would go to somebody else's listener and the refusals would all
# "work". Refuse to start instead.
for p in "$TLS" "$TCP" "$WS" "$EDGE"; do
  if listening "$p"; then
    echo "port $p is already in use; set CHECK_TLS_PORT / CHECK_TCP_PORT / CHECK_WS_PORT / CHECK_EDGE_PORT" >&2
    exit 2
  fi
done

# ---- a throwaway three-layer hierarchy --------------------------------
# root (EC P-384, CA:TRUE pathlen:1) -> issuing CA (EC P-256, CA:TRUE
# pathlen:0) -> leaves. Clients are given `ca` = root and `cert` = leaf
# followed by the issuing CA, which is what the real holders get. A second,
# unrelated root signs other-t1.
c=$work/certs
mkdir -p "$c"
root() { # root <name> (self-signed, pathlen 1)
  local name=$1
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 2 \
    -sha384 -subj "/O=test/CN=$name" -keyout "$c/$name.key" -out "$c/$name.crt" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:1" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
}
issuing() { # issuing <name> <root> (CA:TRUE pathlen:0, signed by the root)
  local name=$1 root_ca=$2
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -subj "/O=test/CN=$name" -keyout "$c/$name.key" -out "$c/$name.csr" 2>/dev/null
  printf '%s\n' 'basicConstraints=critical,CA:TRUE,pathlen:0' \
    'keyUsage=critical,keyCertSign,cRLSign' \
    'extendedKeyUsage=serverAuth,clientAuth' \
    'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid:always' >"$c/$name.ext"
  openssl x509 -req -in "$c/$name.csr" -CA "$c/$root_ca.crt" -CAkey "$c/$root_ca.key" \
    -CAcreateserial -days 2 -sha384 -extfile "$c/$name.ext" -out "$c/$name.crt" 2>/dev/null
}
leaf() { # leaf <issuing-ca> <cn> <eku> <san-or-empty> [ec|rsa]
  local ca=$1 cn=$2 eku=$3 san=$4 alg=${5:-ec}
  local keyargs=(-newkey ec -pkeyopt ec_paramgen_curve:P-256)
  [[ $alg == rsa ]] && keyargs=(-newkey rsa:2048)
  {
    echo "basicConstraints=critical,CA:FALSE"
    echo "keyUsage=critical,digitalSignature"
    echo "extendedKeyUsage=$eku"
    echo "authorityKeyIdentifier=keyid:always"
    [[ -n $san ]] && echo "subjectAltName=$san"
  } >"$c/$cn.ext"
  openssl req "${keyargs[@]}" -nodes \
    -subj "/OU=test/CN=$cn" -keyout "$c/$cn.key" -out "$c/$cn.csr" 2>/dev/null
  openssl x509 -req -in "$c/$cn.csr" -CA "$c/$ca.crt" -CAkey "$c/$ca.key" \
    -CAcreateserial -days 2 -sha256 -extfile "$c/$cn.ext" -out "$c/$cn.crt" 2>/dev/null
  # The chain a holder presents: its own certificate, then the issuing CA.
  cat "$c/$cn.crt" "$c/$ca.crt" >"$c/$cn.chain"
}
root mesh-root
root other-root
issuing zenoh-ca mesh-root
issuing other-ca other-root
# The router: an RSA key, as the TPM's is (MESH.md, "Why the router key is
# RSA"), with the SAN clients dial.
leaf zenoh-ca router serverAuth DNS:localhost rsa
for cn in kd240-t1 tool-t1 kd240-observer tool-unlisted notarole-t1; do
  leaf zenoh-ca "$cn" clientAuth ""
done
leaf other-ca other-t1 clientAuth ""

# What the mesh-pki Job publishes as ConfigMap zenohd-tls, laid out the way
# haproxy.cfg expects: chain.pem (leaf + issuing CA), chain.pem.key (the
# key -- a software one here) and ca (the ROOT).
cp "$c/router.chain" "$work/tls/chain.pem"
cp "$c/router.key" "$work/tls/chain.pem.key"
cp "$c/mesh-root.crt" "$work/tls/ca"

# ---- configs: temp copies on loopback ---------------------------------
# The front end is bound on 127.0.0.1 *and* [::1]: a Zenoh client given
# `tls/localhost` tries only the first address getaddrinfo returns, which on
# many hosts is ::1, and level 3 would otherwise fail with "Unable to connect
# to any of [tls/localhost:...]".
# The operator allowlist with the test CN added. tool-unlisted is
# deliberately absent: that is the "refused, not demoted" case.
for cn in kd240-t1 tool-t1 kd240-observer tool-unlisted notarole-t1 other-t1; do
  ! grep -q "^$cn\$" "$here/operators.lst" || { echo "test CN $cn is in operators.lst" >&2; exit 2; }
done
{ cat "$here/operators.lst"; echo tool-t1; } >"$work/operators/operators.lst"

sed -e "s#/etc/mesh/tls#$work/tls#g" \
    -e "s#/etc/mesh/operators#$work/operators#g" \
    -e "s#^    bind :7447 #    bind 127.0.0.1:$TLS,[::1]:$TLS #" \
    -e "s#unix@/run/mesh/zenohd.sock#unix@$sock#" \
    -e "s#server zenohd 127.0.0.1:7448#server zenohd 127.0.0.1:$TCP#" \
    "$haconf" >"$work/haproxy.cfg"
for want in "bind 127.0.0.1:$TLS,[::1]:$TLS " "unix@$sock" "127.0.0.1:$TCP" "$work/tls/chain.pem" "$work/operators/operators.lst"; do
  grep -qF "$want" "$work/haproxy.cfg" \
    || { echo "could not rewrite haproxy.cfg: '$want' missing (the bind, the backends and the mount paths must look as they do in mesh/haproxy.cfg)" >&2; exit 2; }
done

sed -e "s#tcp/127.0.0.1:7448#tcp/127.0.0.1:$TCP#" \
    -e "s#unixsock-stream//run/mesh/zenohd.sock#unixsock-stream/$sock#" \
    -e "s#ws/0.0.0.0:8000#ws/127.0.0.1:$WS#" \
    "$conf" >"$work/mesh.json5"
for want in "tcp/127.0.0.1:$TCP" "unixsock-stream/$sock" "ws/127.0.0.1:$WS"; do
  grep -qF "$want" "$work/mesh.json5" \
    || { echo "could not rewrite zenohd.json5: '$want' missing" >&2; exit 2; }
done
if [[ -n $py ]]; then
  # Level 3's observer (acl_test.py): two test-only rules that let a session
  # subscribe to and receive app/**, so that a put the ACL wrongly lets in is
  # seen. Without them a denied put would have nobody permitted to receive it
  # and the case could never fail.
  #
  # The subject is `link_protocols: ["tcp"]`, the same as kd240 -- there is
  # nothing else to key on, because the front end strips the certificate and
  # every board arrives on one socket. So every board gets these two rules
  # for the duration of the test. That does not weaken what the cases prove:
  # a denied put is denied at INGRESS, so it never enters the router at all,
  # and an egress rule cannot resurrect it.
  sed -i \
    -e 's#^    rules: \[$#&\n      { id: "test-observe-sub", permission: "allow", flows: ["ingress"], messages: ["declare_subscriber"], key_exprs: ["app/**"] },\n      { id: "test-observe-recv", permission: "allow", flows: ["egress"], messages: ["put"], key_exprs: ["app/**"] },#' \
    -e 's#^    subjects: \[$#&\n      { id: "test-observer", link_protocols: ["tcp"] },#' \
    -e 's#^    policies: \[$#&\n      { id: "p-test-observer", subjects: ["test-observer"], rules: ["test-observe-sub", "test-observe-recv"] },#' \
    "$work/mesh.json5"
  [[ $(grep -c 'test-observe' "$work/mesh.json5") == 4 ]] \
    || { echo "could not add the observer: zenohd.json5 needs 'rules: [', 'subjects: [', 'policies: [' alone on 4-space lines" >&2; exit 2; }
fi

# ---- level 2a: the configs are valid ----------------------------------
if "$haproxy" -c -f "$work/haproxy.cfg" >"$work/haproxy-check.log" 2>&1; then
  ok "haproxy accepts mesh/haproxy.cfg"
else
  fail "haproxy rejects mesh/haproxy.cfg:"; cat "$work/haproxy-check.log"; exit 1
fi
hav=$("$haproxy" -v 2>/dev/null | head -1)
echo "$hav"
case $("$haproxy" -v 2>/dev/null | sed -n 's/.*version \([0-9]*\)\.\([0-9]*\).*/\1\2/p' | head -1) in
  3[3-9]|[4-9][0-9]) ok "haproxy >= 3.3" ;;
  *) fail "haproxy is older than 3.3 ($hav): ssl-load-extra-files key and the pkcs11 key form need it" ;;
esac

# ---- level 2b: CN routing, with a banner behind each backend ----------
# zenohd is not up yet, so each backend is a one-line echo. This is the only
# way to see *which* backend a session reached from the client side.
socat "TCP-LISTEN:$TCP,bind=127.0.0.1,reuseaddr,fork" SYSTEM:"echo BOARD-BACKEND" >/dev/null 2>&1 &
banner_tcp=$!
pids+=("$banner_tcp")
socat "UNIX-LISTEN:$sock,reuseaddr,fork" SYSTEM:"echo OPERATOR-BACKEND" >/dev/null 2>&1 &
banner_unix=$!
pids+=("$banner_unix")
for _ in $(seq 50); do listening "$TCP" && [[ -S $sock ]] && break; sleep 0.1; done

"$haproxy" -f "$work/haproxy.cfg" -db >"$work/haproxy.log" 2>&1 &
hapid=$!
pids+=("$hapid")
sleep 0.5
kill -0 "$hapid" 2>/dev/null || { fail "haproxy exited:"; cat "$work/haproxy.log"; exit 1; }
for _ in $(seq 50); do listening "$TLS" && break; sleep 0.1; done
if listening "$TLS"; then ok "front end listening on :$TLS"
else fail "front end not listening:"; cat "$work/haproxy.log"; exit 1; fi

# s_client <cert-name|-> [root-name] [issuing-name] [extra args...]: TLS 1.3
# to the front end. Stays a second so TLS 1.3's post-handshake alert is read,
# and so the backend's banner arrives.
#
# `-cert_chain` is not optional and is easy to get wrong: `openssl s_client
# -cert FILE` sends only the FIRST certificate in FILE, so handing it a
# leaf+intermediate bundle still presents a bare leaf and the front end
# answers "unknown ca". The intermediate has to go in -cert_chain.
s_client() {
  local cn=$1 ca=${2:-mesh-root} issuing=${3:-zenoh-ca}; shift 3 || shift $#
  local args=(-tls1_3 -connect "127.0.0.1:$TLS" -servername localhost
              -CAfile "$c/$ca.crt" -verify_return_error)
  if [[ $cn != - ]]; then
    args+=(-cert "$c/$cn.crt" -key "$c/$cn.key")
    [[ $issuing != - ]] && args+=(-cert_chain "$c/$issuing.crt")
  fi
  sleep 1 | timeout 8 openssl s_client "${args[@]}" "$@" 2>&1 || true
}

out=$(s_client tool-t1)
if grep -q "Verify return code: 0" <<<"$out" && grep -q TLSv1.3 <<<"$out"; then
  ok "tool-t1's chain verifies to the root"
else fail "tool-t1 handshake"; grep -iE "alert|verify|error" <<<"$out" | head -5 || true; fi
if grep -q "OPERATOR-BACKEND" <<<"$out"; then
  ok "tool-t1 is routed to the unix socket"
else fail "tool-t1 routing"; grep -E "BACKEND|alert|error" <<<"$out" | head -3 || true; fi
# Depth 2: the server presents leaf + issuing CA, and the client trusts
# only the root, so the path it builds is three certificates deep.
presented=$(grep -cE '^ [0-9]+ s:' <<<"$out" || true)
if [[ $presented == 2 ]]; then
  ok "the front end presents leaf + issuing CA (verified against the root alone)"
else fail "the front end presents $presented certificate(s), want 2"; fi

out=$(s_client kd240-t1)
if grep -q "BOARD-BACKEND" <<<"$out"; then
  ok "kd240-t1 is routed to the tcp backend"
else fail "kd240-t1 routing"; grep -E "BACKEND|alert|error" <<<"$out" | head -3 || true; fi

# Refusals. Each must get neither banner: the front end drops the session.
refuse() { # refuse <message> <out>
  local msg=$1 output=$2
  if grep -qE "OPERATOR-BACKEND|BOARD-BACKEND" <<<"$output"; then
    fail "$msg (it reached a backend)"
  else ok "$msg"; fi
}
refuse "a tool- CN not on the operator allowlist is refused" "$(s_client tool-unlisted)"
refuse "a CN that is neither kd240- nor tool- is refused" "$(s_client notarole-t1)"
refuse "no client certificate is refused" "$(s_client -)"
refuse "a certificate under another root is refused" "$(s_client other-t1 other-root other-ca)"
# The intermediate is not optional: the front end holds only the root.
refuse "a leaf without its issuing CA is refused" "$(s_client tool-t1 mesh-root -)"

# Resumption, which is what keeps full handshakes (one TPM signature each)
# off the critical path.
sess=$work/sess.pem
s_client tool-t1 mesh-root zenoh-ca -sess_out "$sess" >/dev/null
out=$(s_client tool-t1 mesh-root zenoh-ca -sess_in "$sess")
if grep -q "Reused, TLSv1.3" <<<"$out"; then
  ok "a TLS 1.3 session resumes (no signature)"
else fail "session resumption"; grep -iE "session-id|reused|new," <<<"$out" | head -5 || true; fi

# ---- hand the backends over to zenohd ---------------------------------
kill "$banner_tcp" "$banner_unix" 2>/dev/null || true
wait "$banner_tcp" "$banner_unix" 2>/dev/null || true
rm -f "$sock"

RUST_LOG=${RUST_LOG:-info,zenoh::net::routing::interceptor::access_control=trace} \
  "$zenohd" -c "$work/mesh.json5" >"$work/zenohd.log" 2>&1 &
zpid=$!
pids+=("$zpid")
for _ in $(seq 100); do listening "$TCP" && listening "$WS" && [[ -S $sock ]] && break; sleep 0.1; done
sleep 1
ver=$("$zenohd" --version 2>/dev/null | grep -o 'zenohd v[0-9.]*' | tail -1 || true)
echo "${ver:-zenohd (version unknown)}; level 3 needs eclipse-zenoh of the same version"

if kill -0 "$zpid" 2>/dev/null; then ok "zenohd accepts the config and stays up"
else fail "zenohd exited:"; tail -20 "$work/zenohd.log"; exit 1; fi
if listening "$TCP"; then ok "zenohd board listener on 127.0.0.1:$TCP"
else fail "zenohd board listener"; fi
if [[ -S $sock ]]; then ok "zenohd operator socket at $sock"
else fail "zenohd operator socket"; fi
if listening "$WS"; then ok "zenohd ws listener on :$WS"
else fail "zenohd ws listener"; fi

out=$(curl -sS -i -N --max-time 2 -H "Connection: Upgrade" -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" \
  "http://127.0.0.1:$WS/mesh" 2>&1 || true)
if grep -q "^HTTP/1.1 101" <<<"$out"; then ok "ws upgrade on /mesh, no cert"
else fail "ws upgrade on /mesh"; echo "$out" | head -5 || true; fi

# ---- level 3 -------------------------------------------------------------
if [[ -n $py ]]; then
  # The KD240's own router: no ACL, a tcp listener for the device sessions,
  # and the mTLS link to the front end with kd240-t1's chain.
  cat >"$work/edge.json5" <<EOF
{
  mode: "router",
  listen: { endpoints: ["tcp/127.0.0.1:$EDGE"] },
  connect: { endpoints: ["tls/localhost:$TLS"] },
  scouting: { multicast: { enabled: false }, gossip: { enabled: false } },
  plugins_loading: { enabled: false },
  transport: { link: { tls: {
    root_ca_certificate: "$work/tls/ca",
    connect_certificate: "$c/kd240-t1.chain",
    connect_private_key: "$c/kd240-t1.key",
    enable_mtls: true,
  } } },
}
EOF
  RUST_LOG=info "$zenohd" -c "$work/edge.json5" >"$work/edge.log" 2>&1 &
  pids+=("$!")
  for _ in $(seq 50); do listening "$EDGE" && break; sleep 0.1; done
  sleep 1
  for mode in client router; do
    echo "--- level 3, devices as $mode"
    if "$py" -I "$here/acl_test.py" --certs "$c" --root "$work/tls/ca" \
         --tls "tls/localhost:$TLS" --ws "ws/127.0.0.1:$WS" \
         --edge "tcp/127.0.0.1:$EDGE" --devices "$mode"; then
      ok "acl cases ($mode)"
    else fail "acl cases ($mode)"; fi
  done
  n=$(grep -c "is unauthorized to" "$work/zenohd.log" || true)
  echo "router logged $n denials (zenohd.log, \"is unauthorized to\")"
fi

if kill -0 "$hapid" 2>/dev/null; then ok "haproxy still up"; else fail "haproxy died"; fi
if kill -0 "$zpid" 2>/dev/null; then ok "zenohd still up"; else fail "zenohd died"; fi
echo "$fails failure(s)"
# An explicit exit, so that the status is this script's verdict and not
# whatever the EXIT trap's last command happened to return.
if [[ $fails == 0 ]]; then exit 0; else exit 1; fi
