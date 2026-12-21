#!/usr/bin/env bash
# Cloudflare Access in front of Pond (pond.$SITE_HOST): the second gate,
# before Keycloak. Idempotent: run it again and it changes only what differs.
# apps/vishnefske/CLOUDFLARE.md has the whole design; this makes:
#
#   identity provider  One-time PIN (a code mailed to the owner; no password),
#                      unless ACCESS_IDP_ID names one the account already has
#                      (e.g. the owner's Google or GitHub login in Zero Trust)
#   policy "Pond: the owner only"
#                      allow, include e-mail == $OWNER_EMAIL, require that
#                      login method
#   app "Pond"         self-hosted, pond.$SITE_HOST, that policy, that login
#                      only, 12 h session, HttpOnly + SameSite=Lax cookie, not
#                      in the App Launcher
#   policy "Pond ACME challenge: everyone (bypass)" and
#   app "Pond ACME challenge"
#                      pond.$SITE_HOST/.well-known/acme-challenge only, so
#                      Let's Encrypt can still renew pond-tls (the more
#                      specific path wins over the app above)
#
# and prints the Pond app's AUD tag (not a secret: every Access JWT for the
# app carries it). Run it BEFORE scripts/cloudflare-tunnel.sh, which refuses
# to route the hostname until the Pond app exists.
#
# Environment (export in the shell; never from git):
#   CF_API_TOKEN   API token, scoped to this one account with:
#                    Account > Access: Apps and Policies > Edit
#                    Account > Access: Organizations, Identity Providers,
#                      and Groups > Edit   (Read is enough once the
#                      One-time PIN provider exists, or with ACCESS_IDP_ID)
#   CF_ACCOUNT_ID  the account id
#   OWNER_EMAIL    the one address allowed in
#   SITE_HOST      the zone's apex, e.g. example.com (Pond is pond.$SITE_HOST)
#   ACCESS_IDP_ID  optional: use this identity provider instead of One-time PIN
# CF_ZONE_ID is not needed here (Access apps belong to the account).
#
#   scripts/cloudflare-access.sh --dry-run   # read only: prints what it would change
#   scripts/cloudflare-access.sh             # converge
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null # validate.sh lints the library on its own
. "$here/cloudflare-lib.sh"

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

for arg in "$@"; do
  case $arg in
    --dry-run) DRY_RUN=true ;;
    -h | --help) usage; exit 0 ;;
    *) die "unknown argument: $arg (try --help)" ;;
  esac
done

need_tools
need_env CF_API_TOKEN CF_ACCOUNT_ID OWNER_EMAIL SITE_HOST
[[ $OWNER_EMAIL =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || die "OWNER_EMAIL does not look like an e-mail address"
[[ $SITE_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]+$ ]] || die "SITE_HOST must be a lower-case DNS name such as example.com"

host=pond.$SITE_HOST
acme_domain=$host/.well-known/acme-challenge
acc=/accounts/$CF_ACCOUNT_ID/access

if $DRY_RUN; then log "dry run: reading only; every change is printed and none is sent"; fi

team=$(team_name)
log "Zero Trust team: $team ($team.cloudflareaccess.com)"

# --- login method -----------------------------------------------------------
idps=$(cf_list "$acc/identity_providers")
if [[ -n ${ACCESS_IDP_ID:-} ]]; then
  jq -e --arg id "$ACCESS_IDP_ID" 'any(.[]; .id == $id)' >/dev/null <<<"$idps" ||
    die "ACCESS_IDP_ID $ACCESS_IDP_ID is not an identity provider of this account"
  idp=$ACCESS_IDP_ID
  log "login: identity provider $idp (ACCESS_IDP_ID): unchanged"
else
  idp=$(jq -r 'first(.[] | select(.type == "onetimepin") | .id) // empty' <<<"$idps")
  if [[ -n $idp ]]; then
    log "login: One-time PIN ($idp): unchanged"
  else
    log "login: One-time PIN: create"
    r=$(cf POST "$acc/identity_providers" '{"name":"One-time PIN","type":"onetimepin","config":{}}')
    idp=$(jq -r '.id // "<new One-time PIN id>"' <<<"$r")
  fi
fi

# matches WANT: true if the current object (stdin) already has every field of
# WANT. A missing or null list counts as [], a missing boolean as false;
# policies compare by id and precedence.
matches() {
  local want=$1
  jq -e --argjson w "$want" '
    . as $c
    | ($c | if has("policies") then .policies = [(.policies // [])[] | {id, precedence}] else . end) as $c
    | all($w | to_entries[];
        .key as $k
        | .value == (if ($c | has($k)) and $c[$k] != null then $c[$k]
                     elif (.value | type) == "array" then []
                     elif (.value | type) == "boolean" then false else null end))
  ' >/dev/null
}

# --- policies (reusable, account level) -------------------------------------
policies=$(cf_list "$acc/policies")

# ensure_policy WANT: create or update the policy named in WANT; prints its id.
ensure_policy() {
  local want=$1 name cur id r
  name=$(jq -r .name <<<"$want")
  cur=$(jq -c --arg n "$name" 'first(.[] | select(.name == $n)) // empty' <<<"$policies")
  if [[ -z $cur ]]; then
    log "policy \"$name\": create"
    r=$(cf POST "$acc/policies" "$want")
    jq -r --arg n "$name" '.id // "<new policy \($n)>"' <<<"$r"
    return
  fi
  id=$(jq -r .id <<<"$cur")
  if matches "$want" <<<"$cur"; then
    log "policy \"$name\" ($id): unchanged"
  else
    log "policy \"$name\" ($id): update"
    cf PUT "$acc/policies/$id" "$want" >/dev/null
  fi
  printf '%s\n' "$id"
}

owner_policy=$(ensure_policy "$(jq -cn --arg e "$OWNER_EMAIL" --arg idp "$idp" '{
  name: "Pond: the owner only", decision: "allow",
  include: [{email: {email: $e}}],
  require: [{login_method: {id: $idp}}],
  exclude: []}')")
acme_policy=$(ensure_policy "$(jq -cn '{
  name: "Pond ACME challenge: everyone (bypass)", decision: "bypass",
  include: [{everyone: {}}], require: [], exclude: []}')")

# --- applications -----------------------------------------------------------
apps=$(cf_list "$acc/apps")

# ensure_app WANT: create or update the app for WANT's domain; prints its AUD.
ensure_app() {
  local want=$1 domain cur id r
  domain=$(jq -r .domain <<<"$want")
  cur=$(jq -c --arg d "$domain" 'first(.[] | select(.domain == $d)) // empty' <<<"$apps")
  if [[ -z $cur ]]; then
    log "app $domain: create"
    r=$(cf POST "$acc/apps" "$want")
    jq -r '.aud // "<AUD of the new app>"' <<<"$r"
    return
  fi
  id=$(jq -r .id <<<"$cur")
  if matches "$want" <<<"$cur"; then
    log "app $domain ($id): unchanged"
  else
    log "app $domain ($id): update"
    cf PUT "$acc/apps/$id" "$want" >/dev/null
  fi
  jq -r .aud <<<"$cur"
}

aud=$(ensure_app "$(jq -cn --arg d "$host" --arg idp "$idp" --arg p "$owner_policy" '{
  name: "Pond", type: "self_hosted", domain: $d,
  policies: [{id: $p, precedence: 1}],
  allowed_idps: [$idp], auto_redirect_to_identity: true,
  session_duration: "12h",
  app_launcher_visible: false,
  http_only_cookie_attribute: true, same_site_cookie_attribute: "lax"}')")
ensure_app "$(jq -cn --arg d "$acme_domain" --arg p "$acme_policy" '{
  name: "Pond ACME challenge", type: "self_hosted", domain: $d,
  policies: [{id: $p, precedence: 1}],
  app_launcher_visible: false}')" >/dev/null

log "Pond app AUD tag: $aud"
log "next: scripts/cloudflare-tunnel.sh --dry-run"
