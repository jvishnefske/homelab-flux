#!/usr/bin/env bash
# Offline tests of scripts/cloudflare-access.sh and scripts/cloudflare-tunnel.sh
# against a stub curl (scripts/cloudflare-test-curl.sh): no network, no
# Cloudflare account. Run by scripts/validate.sh; needs jq.
#
# What they pin down: --dry-run sends nothing but GETs; a fresh account gets
# exactly the objects the scripts promise, with the bodies they promise; a
# converged account gets no change at all; drift is corrected; the scripts
# stop (and change nothing) when Access is missing or DNS has something in
# the way; the token is never in argv or in any output except --print-token's
# stdout.
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin"
ln -s "$repo/scripts/cloudflare-test-curl.sh" "$work/bin/curl"
export PATH="$work/bin:$PATH"

TOKEN=tok-DO-NOT-PRINT-4f1e
TUNNEL_TOKEN=eyJ-tunnel-token-DO-NOT-LOG
export CF_API_TOKEN=$TOKEN CF_ACCOUNT_ID=acc CF_ZONE_ID=zone SITE_HOST=example.com OWNER_EMAIL=owner@example.org
unset ACCESS_IDP_ID

n=0 fails=0 sc=0 status=0
check() {
  local what=$1
  shift
  n=$((n + 1))
  if "$@"; then
    echo "ok $n - $what"
  else
    fails=$((fails + 1))
    echo "not ok $n - $what"
    echo "#   stderr of the last run:"
    sed 's/^/#     /' "$STUB_DIR/err"
  fi
}

# A fresh stub state, with the Zero Trust organization that every run reads.
scenario() {
  sc=$((sc + 1))
  export STUB_DIR=$work/s$sc
  mkdir -p "$STUB_DIR/r"
  : >"$STUB_DIR/calls"
  : >"$STUB_DIR/bodies"
  : >"$STUB_DIR/argv"
  echo "# scenario $sc: $1"
  fixture GET /accounts/acc/access/organizations "$(one '{"name":"home","auth_domain":"hometeam.cloudflareaccess.com"}')"
}
readonly TUNNEL_LIST_PATH='/accounts/acc/cfd_tunnel?name=pond&is_deleted=false'
readonly MSG_EXITS_ZERO='exits 0'
readonly MSG_EXITS_NONZERO='exits non-zero'
readonly MSG_NO_CHANGES='changes nothing'

fixture() {
  local method=$1 path=$2 body=$3
  printf '%s\n' "$body" >"$STUB_DIR/r/$(printf '%s %s' "$method" "$path" | tr -c 'A-Za-z0-9' '_')"
}
one() { printf '{"success":true,"result":%s}' "$1"; }
list() { printf '{"success":true,"result":%s,"result_info":{"page":1,"total_pages":1}}' "$1"; }
page1() { printf '%s?per_page=50&page=1' "$1"; }
run() {
  local script=$1
  shift
  set +e
  "$repo/scripts/$script" "$@" >"$STUB_DIR/out" 2>"$STUB_DIR/err"
  status=$?
  set -e
}

# Assertions.
succeeded() { [[ $status -eq 0 ]]; }
failed() { [[ $status -ne 0 ]]; }
said() { local needle=$1; grep -qF -- "$needle" "$STUB_DIR/err"; }
called() { local call=$1; grep -qxF -- "$call" "$STUB_DIR/calls"; }
no_mutations() { ! grep -vq '^GET ' "$STUB_DIR/calls"; }
mutations_are() { local expected=$1; [[ $(grep -v '^GET ' "$STUB_DIR/calls" || true) == "$expected" ]]; }
# body METHOD PATH JQ: the JQ test holds for the body sent with that call.
body() {
  local method=$1 path=$2 expr=$3
  jq -se --arg m "$method" --arg p "$path" "[.[] | select(.m == \$m and .p == \$p) | .b] | length == 1 and (.[0] | $expr)" "$STUB_DIR/bodies" >/dev/null
}
token_hidden() {
  ! grep -qF -- "$TOKEN" "$STUB_DIR/out" "$STUB_DIR/err" "$STUB_DIR/argv" &&
    ! grep -qF -- "$TUNNEL_TOKEN" "$STUB_DIR/err" "$STUB_DIR/argv"
}

# The Cloudflare objects as cloudflare-access.sh leaves them, with the extra
# fields the API adds.
access_converged() {
  fixture GET "$(page1 /accounts/acc/access/identity_providers)" "$(list '[{"id":"otp1","name":"One-time PIN","type":"onetimepin","config":{}}]')"
  fixture GET "$(page1 /accounts/acc/access/policies)" "$(list '[
    {"id":"p1","name":"Pond: the owner only","decision":"allow","include":[{"email":{"email":"owner@example.org"}}],"require":[{"login_method":{"id":"otp1"}}],"exclude":[],"app_count":1,"reusable":true},
    {"id":"p2","name":"Pond ACME challenge: everyone (bypass)","decision":"bypass","include":[{"everyone":{}}],"created_at":"2026-12-14T00:00:00Z"}]')"
  fixture GET "$(page1 /accounts/acc/access/apps)" "$(list '[
    {"id":"other","name":"Unrelated","domain":"other.example.com","type":"self_hosted","aud":"aud-other"},
    {"id":"a1","name":"Pond","domain":"pond.example.com","type":"self_hosted","aud":"aud-pond",
     "policies":[{"id":"p1","precedence":1,"name":"Pond: the owner only","decision":"allow"}],
     "allowed_idps":["otp1"],"auto_redirect_to_identity":true,"session_duration":"12h",
     "app_launcher_visible":false,"http_only_cookie_attribute":true,"same_site_cookie_attribute":"lax",
     "enable_binding_cookie":false,"created_at":"2026-12-14T00:00:00Z"},
    {"id":"a2","name":"Pond ACME challenge","domain":"pond.example.com/.well-known/acme-challenge","type":"self_hosted","aud":"aud-acme",
     "policies":[{"id":"p2","precedence":1}]}]')"
}

# The routes cloudflare-tunnel.sh writes, as the API might return them.
routes_converged='{"tunnel_id":"t1","version":3,"source":"cloudflare","config":{"ingress":[
  {"hostname":"pond.example.com","path":"^/\\.well-known/acme-challenge/","service":"http://traefik.kube-system.svc.cluster.local:80","originRequest":{"httpHostHeader":"pond.example.com"}},
  {"hostname":"pond.example.com","path":"","service":"http://pond.vishnefske.svc.cluster.local:80","originRequest":{"access":{"required":true,"teamName":"hometeam","audTag":["aud-pond"]}}},
  {"service":"http_status:404","originRequest":{}}],"warp-routing":{"enabled":false}}}'
home_a='{"id":"a-home","type":"A","name":"pond.example.com","content":"203.0.113.7","proxied":false,"ttl":1}'

# --- cloudflare-access.sh ---------------------------------------------------

scenario "access, --dry-run on an empty account"
run cloudflare-access.sh --dry-run
check "$MSG_EXITS_ZERO" succeeded
check "sends nothing but GETs" no_mutations
check "would create the One-time PIN login" said "login: One-time PIN: create"
check "would create the owner policy" said 'policy "Pond: the owner only": create'
check "would create the ACME bypass policy" said 'policy "Pond ACME challenge: everyone (bypass)": create'
check "would create the Pond app" said "app pond.example.com: create"
check "would create the ACME bypass app" said "app pond.example.com/.well-known/acme-challenge: create"
check "prints the would-be request" said "DRY-RUN would send: POST /accounts/acc/access/apps"
check "prints the owner's e-mail in the would-be policy" said '"email": "owner@example.org"'
check "keeps the token out of argv and output" token_hidden

scenario "access, for real on an empty account"
run cloudflare-access.sh
check "$MSG_EXITS_ZERO" succeeded
check "creates the login, two policies and two apps, in that order" mutations_are "POST /accounts/acc/access/identity_providers
POST /accounts/acc/access/policies
POST /accounts/acc/access/policies
POST /accounts/acc/access/apps
POST /accounts/acc/access/apps"
check "login is One-time PIN" body POST /accounts/acc/access/identity_providers '.type == "onetimepin"'
check "owner policy: allow, only the owner's e-mail, only that login" \
  jq -se '[.[] | select(.p == "/accounts/acc/access/policies") | .b][0]
    == {name: "Pond: the owner only", decision: "allow", include: [{email: {email: "owner@example.org"}}],
        require: [{login_method: {id: "new-1"}}], exclude: []}' "$STUB_DIR/bodies"
check "ACME policy: bypass for everyone" \
  jq -se '[.[] | select(.p == "/accounts/acc/access/policies") | .b][1] | .decision == "bypass" and .include == [{everyone: {}}]' "$STUB_DIR/bodies"
check "Pond app: the hostname, the owner policy, that login only, not in the launcher" \
  jq -se '[.[] | select(.p == "/accounts/acc/access/apps") | .b][0]
    | .domain == "pond.example.com" and .type == "self_hosted" and .policies == [{id: "new-2", precedence: 1}]
      and .allowed_idps == ["new-1"] and .auto_redirect_to_identity and .app_launcher_visible == false
      and .http_only_cookie_attribute and .session_duration == "12h"' "$STUB_DIR/bodies"
check "ACME app: only the challenge path, the bypass policy" \
  jq -se '[.[] | select(.p == "/accounts/acc/access/apps") | .b][1]
    | .domain == "pond.example.com/.well-known/acme-challenge" and .policies == [{id: "new-3", precedence: 1}]' "$STUB_DIR/bodies"
check "prints the new app's AUD" said "Pond app AUD tag: aud-new-4"
check "keeps the token out of argv and output" token_hidden

scenario "access, again on a converged account"
access_converged
run cloudflare-access.sh
check "$MSG_EXITS_ZERO" succeeded
check "$MSG_NO_CHANGES" no_mutations
check "says the login is unchanged" said "login: One-time PIN (otp1): unchanged"
check "says the Pond app is unchanged" said "app pond.example.com (a1): unchanged"
check "says the ACME app is unchanged" said "app pond.example.com/.well-known/acme-challenge (a2): unchanged"
check "prints the existing AUD" said "Pond app AUD tag: aud-pond"

scenario "access, someone widened the owner policy and showed the app in the launcher"
access_converged
fixture GET "$(page1 /accounts/acc/access/policies)" "$(list '[
  {"id":"p1","name":"Pond: the owner only","decision":"allow","include":[{"email":{"email":"owner@example.org"}},{"email_domain":{"domain":"example.org"}}],"require":[{"login_method":{"id":"otp1"}}],"exclude":[]},
  {"id":"p2","name":"Pond ACME challenge: everyone (bypass)","decision":"bypass","include":[{"everyone":{}}]}]')"
sed -i 's/"app_launcher_visible":false,"http_only/"app_launcher_visible":true,"http_only/' \
  "$STUB_DIR/r/$(printf 'GET %s' "$(page1 /accounts/acc/access/apps)" | tr -c 'A-Za-z0-9' '_')"
run cloudflare-access.sh --dry-run
check "dry run: changes nothing" no_mutations
check "dry run: says it would update the policy and the app" said 'policy "Pond: the owner only" (p1): update'
run cloudflare-access.sh
check "puts the policy and the app back, nothing else" mutations_are "PUT /accounts/acc/access/policies/p1
PUT /accounts/acc/access/apps/a1"
check "the policy is the owner only again" body PUT /accounts/acc/access/policies/p1 '.include == [{email: {email: "owner@example.org"}}]'

scenario "access, with ACCESS_IDP_ID naming the owner's own login"
fixture GET "$(page1 /accounts/acc/access/identity_providers)" "$(list '[{"id":"gh1","type":"github"}]')"
ACCESS_IDP_ID=gh1 run cloudflare-access.sh
check "$MSG_EXITS_ZERO" succeeded
check "creates no One-time PIN login" bash -c "! grep -q identity_providers <(grep -v '^GET' '$STUB_DIR/calls')"
check "requires that login" jq -se '[.[] | select(.p == "/accounts/acc/access/apps" and .b.domain == "pond.example.com") | .b.allowed_idps] == [["gh1"]]' "$STUB_DIR/bodies"
check "the owner policy requires it too" jq -se '[.[] | select(.b.name == "Pond: the owner only") | .b.require] == [[{login_method: {id: "gh1"}}]]' "$STUB_DIR/bodies"
ACCESS_IDP_ID=nope run cloudflare-access.sh
check "refuses an ACCESS_IDP_ID the account lacks" failed

scenario "access, the API refuses"
fixture GET /accounts/acc/access/organizations '{"success":false,"errors":[{"code":9109,"message":"Unauthorized to access requested resource"}]}'
run cloudflare-access.sh
check "$MSG_EXITS_NONZERO" failed
check "shows Cloudflare's error" said "9109: Unauthorized to access requested resource"
check "keeps the token out of argv and output" token_hidden

scenario "access, without OWNER_EMAIL"
OWNER_EMAIL='' run cloudflare-access.sh
check "$MSG_EXITS_NONZERO" failed
check "names the missing variable" said "OWNER_EMAIL is not set"
check "calls nothing" bash -c "[[ ! -s '$STUB_DIR/calls' ]]"

# --- cloudflare-tunnel.sh ---------------------------------------------------

scenario "tunnel, before Access exists"
run cloudflare-tunnel.sh
check "$MSG_EXITS_NONZERO" failed
check "says to run cloudflare-access.sh first" said "run scripts/cloudflare-access.sh first"
check "$MSG_NO_CHANGES" no_mutations

scenario "tunnel, --dry-run: no tunnel yet, pond has its DNS-only A record"
access_converged
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list "[$home_a]")"
run cloudflare-tunnel.sh --dry-run
check "$MSG_EXITS_ZERO" succeeded
check "sends nothing but GETs" no_mutations
check "would create the tunnel" said "tunnel pond: create (remotely managed)"
check "would set the routes" said "tunnel routes: set"
check "shows the A record it would replace" said "A pond.example.com -> 203.0.113.7 (DNS only)"
check "would create the proxied CNAME" said "DNS pond.example.com: create CNAME <new tunnel id>.cfargotunnel.com (proxied)"
check "keeps the token out of argv and output" token_hidden

scenario "tunnel, for real: no tunnel yet, pond has its DNS-only A record"
access_converged
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list "[$home_a]")"
run cloudflare-tunnel.sh
check "$MSG_EXITS_ZERO" succeeded
check "creates the tunnel, sets its routes, swaps the A record for the CNAME" mutations_are "POST /accounts/acc/cfd_tunnel
PUT /accounts/acc/cfd_tunnel/new-1/configurations
DELETE /zones/zone/dns_records/a-home
POST /zones/zone/dns_records"
check "does not read the routes of the tunnel it just made" bash -c "! grep -q 'GET .*/configurations' '$STUB_DIR/calls'"
check "the tunnel is remotely managed" body POST /accounts/acc/cfd_tunnel '. == {name: "pond", config_src: "cloudflare"}'
check "route 1: only the ACME path, to Traefik's HTTP port, with the Host" body PUT /accounts/acc/cfd_tunnel/new-1/configurations \
  '.config.ingress[0] == {hostname: "pond.example.com", path: "^/\\.well-known/acme-challenge/",
     service: "http://traefik.kube-system.svc.cluster.local:80", originRequest: {httpHostHeader: "pond.example.com"}}'
check "route 2: Pond, and cloudflared requires the Access JWT (team, AUD)" body PUT /accounts/acc/cfd_tunnel/new-1/configurations \
  '.config.ingress[1] == {hostname: "pond.example.com", service: "http://pond.vishnefske.svc.cluster.local:80",
     originRequest: {access: {required: true, teamName: "hometeam", audTag: ["aud-pond"]}}}'
check "WARP routing off" body PUT /accounts/acc/cfd_tunnel/new-1/configurations '.config["warp-routing"] == {enabled: false}'
check "route 3: everything else is a 404" body PUT /accounts/acc/cfd_tunnel/new-1/configurations \
  '.config.ingress | length == 3 and .[2] == {service: "http_status:404"}'
check "the CNAME points at the tunnel and is proxied" body POST /zones/zone/dns_records \
  '.type == "CNAME" and .name == "pond.example.com" and .content == "new-1.cfargotunnel.com" and .proxied == true'
check "touches no other DNS name" bash -c "! grep -E '/dns_records' '$STUB_DIR/calls' | grep -v -e 'name=pond.example.com' -e '^DELETE /zones/zone/dns_records/a-home$' -e '^POST /zones/zone/dns_records$' | grep -q ."

scenario "tunnel, again when everything is in place, with --print-token"
access_converged
fixture GET "$(page1 "$TUNNEL_LIST_PATH")" "$(list '[{"id":"t1","name":"pond","config_src":"cloudflare","status":"healthy"}]')"
fixture GET /accounts/acc/cfd_tunnel/t1/configurations "$(one "$routes_converged")"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list '[{"id":"c1","type":"CNAME","name":"pond.example.com","content":"t1.cfargotunnel.com","proxied":true}]')"
fixture GET /accounts/acc/cfd_tunnel/t1/token "$(one "\"$TUNNEL_TOKEN\"")"
run cloudflare-tunnel.sh --print-token
check "$MSG_EXITS_ZERO" succeeded
check "$MSG_NO_CHANGES" no_mutations
check "says the routes are unchanged" said "tunnel routes: unchanged"
check "says the CNAME is unchanged" said "CNAME t1.cfargotunnel.com (proxied): unchanged"
check "stdout is exactly the tunnel token" bash -c "[[ \$(cat '$STUB_DIR/out') == '$TUNNEL_TOKEN' ]]"
check "the tunnel token is not on stderr, the API token nowhere" token_hidden

scenario "tunnel, someone turned the orange cloud off and dropped the Access check"
access_converged
fixture GET "$(page1 "$TUNNEL_LIST_PATH")" "$(list '[{"id":"t1","name":"pond","config_src":"cloudflare"}]')"
fixture GET /accounts/acc/cfd_tunnel/t1/configurations "$(one "$(jq -c '.config.ingress[1].originRequest = {} | .config["warp-routing"].enabled = true' <<<"$routes_converged")")"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list '[{"id":"c1","type":"CNAME","name":"pond.example.com","content":"t1.cfargotunnel.com","proxied":false}]')"
run cloudflare-tunnel.sh
check "puts both back, nothing else" mutations_are "PUT /accounts/acc/cfd_tunnel/t1/configurations
PATCH /zones/zone/dns_records/c1"
check "the Access check is back" body PUT /accounts/acc/cfd_tunnel/t1/configurations '.config.ingress[1].originRequest.access.required == true'
check "WARP routing is off again" body PUT /accounts/acc/cfd_tunnel/t1/configurations '.config["warp-routing"] == {enabled: false}'
check "the record is proxied again" body PATCH /zones/zone/dns_records/c1 '.proxied == true'

scenario "tunnel, the API ignores the name filter and returns the whole zone"
access_converged
fixture GET "$(page1 "$TUNNEL_LIST_PATH")" "$(list '[{"id":"t1","name":"pond","config_src":"cloudflare"}]')"
fixture GET /accounts/acc/cfd_tunnel/t1/configurations "$(one "$routes_converged")"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list "[$home_a,{\"id\":\"apex\",\"type\":\"A\",\"name\":\"example.com\",\"content\":\"203.0.113.7\",\"proxied\":false},{\"id\":\"mx\",\"type\":\"MX\",\"name\":\"example.com\",\"content\":\"mail.example.com\"}]")"
run cloudflare-tunnel.sh
check "$MSG_EXITS_ZERO" succeeded
check "replaces only pond's A record" mutations_are "DELETE /zones/zone/dns_records/a-home
POST /zones/zone/dns_records"
fixture GET "$(page1 /zones/zone/dns_records?name=auth.example.com)" "$(list '[{"id":"auth1","type":"A","name":"auth.example.com","content":"203.0.113.7","proxied":false},{"id":"apex","type":"A","name":"example.com","content":"198.51.100.1","proxied":true}]')"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list '[{"id":"c1","type":"CNAME","name":"pond.example.com","content":"t1.cfargotunnel.com","proxied":true},{"id":"apex","type":"A","name":"example.com","content":"198.51.100.1","proxied":true}]')"
: >"$STUB_DIR/calls"; : >"$STUB_DIR/bodies"
run cloudflare-tunnel.sh --revert
check "--revert: deletes only pond's CNAME, copies only auth's record" mutations_are "DELETE /zones/zone/dns_records/c1
POST /zones/zone/dns_records"
check "--revert: the copy is auth's address" body POST /zones/zone/dns_records '.content == "203.0.113.7" and .name == "pond.example.com"'

scenario "tunnel, someone attached a private-network route to it"
access_converged
fixture GET "$(page1 "$TUNNEL_LIST_PATH")" "$(list '[{"id":"t1","name":"pond","config_src":"cloudflare"}]')"
fixture GET /accounts/acc/cfd_tunnel/t1/configurations "$(one "$routes_converged")"
fixture GET "$(page1 '/accounts/acc/teamnet/routes?tunnel_id=t1&is_deleted=false')" "$(list '[{"id":"r1","network":"10.42.0.0/16","tunnel_id":"t1"}]')"
run cloudflare-tunnel.sh
check "$MSG_EXITS_NONZERO" failed
check "names the route" said "10.42.0.0/16"
check "$MSG_NO_CHANGES" no_mutations

scenario "tunnel, a locally-managed tunnel named pond exists"
access_converged
fixture GET "$(page1 "$TUNNEL_LIST_PATH")" "$(list '[{"id":"t9","name":"pond","config_src":"local"}]')"
run cloudflare-tunnel.sh
check "$MSG_EXITS_NONZERO" failed
check "says why" said "is locally managed"
check "$MSG_NO_CHANGES" no_mutations

scenario "tunnel, pond has a TXT record a CNAME can't sit beside"
access_converged
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list "[$home_a,{\"id\":\"txt1\",\"type\":\"TXT\",\"name\":\"pond.example.com\",\"content\":\"v=x\",\"proxied\":false}]")"
run cloudflare-tunnel.sh
check "$MSG_EXITS_NONZERO" failed
check "says to remove it by hand" said "remove those by hand first"
check "deletes no DNS record" bash -c "! grep -q '^DELETE' '$STUB_DIR/calls'"

scenario "tunnel, without CF_ZONE_ID"
CF_ZONE_ID='' run cloudflare-tunnel.sh
check "$MSG_EXITS_NONZERO" failed
check "names the missing variable" said "CF_ZONE_ID is not set"
check "calls nothing" bash -c "[[ ! -s '$STUB_DIR/calls' ]]"

scenario "tunnel --revert --dry-run"
fixture GET "$(page1 /zones/zone/dns_records?name=auth.example.com)" "$(list '[{"id":"auth1","type":"A","name":"auth.example.com","content":"203.0.113.7","proxied":false}]')"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list '[{"id":"c1","type":"CNAME","name":"pond.example.com","content":"t1.cfargotunnel.com","proxied":true}]')"
run cloudflare-tunnel.sh --revert --dry-run
check "$MSG_EXITS_ZERO" succeeded
check "sends nothing but GETs" no_mutations
check "would delete the tunnel CNAME" said "delete: CNAME t1.cfargotunnel.com"
check "would create the DNS-only A record auth has" said "create: A 203.0.113.7 (DNS only)"

scenario "tunnel --revert"
fixture GET "$(page1 /zones/zone/dns_records?name=auth.example.com)" "$(list '[{"id":"auth1","type":"A","name":"auth.example.com","content":"203.0.113.7","proxied":false}]')"
fixture GET "$(page1 /zones/zone/dns_records?name=pond.example.com)" "$(list '[{"id":"c1","type":"CNAME","name":"pond.example.com","content":"t1.cfargotunnel.com","proxied":true}]')"
run cloudflare-tunnel.sh --revert
check "deletes the CNAME, then creates the A record" mutations_are "DELETE /zones/zone/dns_records/c1
POST /zones/zone/dns_records"
check "the A record is auth's address, DNS only" body POST /zones/zone/dns_records \
  '. == {type: "A", name: "pond.example.com", content: "203.0.113.7", proxied: false, ttl: 1}'
check "never touches auth's record" bash -c "! grep -q auth1 '$STUB_DIR/calls'"

echo "1..$n"
if [[ $fails -gt 0 ]]; then
  echo "# $fails of $n failed"
  exit 1
fi
echo "# all $n passed"
