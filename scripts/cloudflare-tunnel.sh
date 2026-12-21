#!/usr/bin/env bash
# The Cloudflare side of Pond's tunnel (apps/vishnefske/CLOUDFLARE.md).
# Idempotent: run it again and it changes only what differs. It makes:
#
#   tunnel "pond"     remotely managed (config_src cloudflare): its routes
#                     live in Cloudflare, cloudflared in the cluster only
#                     needs its token
#   its routes        1. pond.$SITE_HOST, path ^/\.well-known/acme-challenge/
#                        -> http://traefik.kube-system.svc.cluster.local:80,
#                           Host pond.$SITE_HOST (Let's Encrypt renewals)
#                     2. pond.$SITE_HOST
#                        -> http://pond.vishnefske.svc.cluster.local:80, with
#                           access.required: cloudflared itself rejects any
#                           request without a valid Access JWT for the Pond
#                           app (team and AUD looked up here)
#                     3. everything else -> 404
#                     and WARP routing off. It stops if private-network
#                     routes are attached to the tunnel.
#   DNS               pond.$SITE_HOST CNAME <tunnel id>.cfargotunnel.com,
#                     proxied (orange cloud). It REPLACES the DNS-only A/AAAA
#                     record(s) of pond.$SITE_HOST, and only those: no other
#                     name is touched. The old values are printed first.
#
# Run scripts/cloudflare-access.sh first: this refuses to route the hostname
# while the Pond Access app (and the ACME bypass app) don't exist.
#
#   --dry-run      read only: print what it would change
#   --print-token  after converging, print the tunnel token on stdout (and
#                  nothing else there), for:
#                    scripts/cloudflare-tunnel.sh --print-token |
#                      kubectl -n vishnefske create secret generic cloudflared \
#                        --from-file=TUNNEL_TOKEN=/dev/stdin
#   --revert       the way back: pond.$SITE_HOST becomes DNS-only again, a
#                  copy of auth.$SITE_HOST's A/AAAA (or CNAME) record(s), and
#                  the tunnel CNAME is deleted. The tunnel and the Access apps
#                  stay (unused); delete them in the dashboard if wanted.
#
# Environment (export in the shell; never from git):
#   CF_API_TOKEN   API token with:
#                    Account > Cloudflare Tunnel > Edit (also reads the
#                      tunnel's private-network routes; if that list is
#                      refused, add Cloudflare One Networks > Read)
#                    Account > Access: Apps and Policies > Read
#                    Account > Access: Organizations, Identity Providers,
#                      and Groups > Read
#                    Zone > DNS > Edit, for this one zone only
#   CF_ACCOUNT_ID  the account id
#   CF_ZONE_ID     the zone id of $SITE_HOST
#   SITE_HOST      the zone's apex, e.g. example.com
# OWNER_EMAIL is not needed here.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null # validate.sh lints the library on its own
. "$here/cloudflare-lib.sh"

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

print_token=false
revert=false
for arg in "$@"; do
  case $arg in
    --dry-run) DRY_RUN=true ;;
    --print-token) print_token=true ;;
    --revert) revert=true ;;
    -h | --help) usage; exit 0 ;;
    *) die "unknown argument: $arg (try --help)" ;;
  esac
done
if $revert && $print_token; then die "--revert and --print-token don't go together"; fi

need_tools
need_env CF_API_TOKEN CF_ACCOUNT_ID CF_ZONE_ID SITE_HOST
[[ $SITE_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]+$ ]] || die "SITE_HOST must be a lower-case DNS name such as example.com"

host=pond.$SITE_HOST
tunnel_name=pond
acc=/accounts/$CF_ACCOUNT_ID
zone=/zones/$CF_ZONE_ID
comment="Pond via Cloudflare Tunnel (homelab-flux scripts/cloudflare-tunnel.sh)"

if $DRY_RUN; then log "dry run: reading only; every change is printed and none is sent"; fi

# only_name NAME: keep the records (stdin) of exactly NAME. The API's name=
# filter should already do that; this makes sure a record of another name
# can never be deleted below, whatever the API returns.
only_name() {
  local name=$1
  jq -c --arg n "$name" '[.[] | select(.name == $n)]'
}

# describe RECORDS: one line per DNS record, for the log.
describe() {
  jq -r '.[] | "    \(.type) \(.name) -> \(.content) (\(if .proxied then "proxied" else "DNS only" end))"' >&2
}

# --- the way back -------------------------------------------------------------
if $revert; then
  auth=$(cf_list "$zone/dns_records?name=auth.$SITE_HOST" | only_name "auth.$SITE_HOST")
  want=$(jq -c '[.[] | select(.type == "A" or .type == "AAAA" or .type == "CNAME") | {type, content}]' <<<"$auth")
  [[ $(jq length <<<"$want") -gt 0 ]] || die "auth.$SITE_HOST has no A, AAAA or CNAME record to copy"
  recs=$(cf_list "$zone/dns_records?name=$host" | only_name "$host")
  log "pond.$SITE_HOST now:"; describe <<<"$recs"
  log "pond.$SITE_HOST after --revert (DNS only, like auth.$SITE_HOST):"
  jq -c --arg h "$host" '[.[] | . + {name: $h, proxied: false}]' <<<"$want" | describe
  # Delete every A/AAAA/CNAME at the name that is not already wanted as-is.
  while read -r rec; do
    id=$(jq -r .id <<<"$rec")
    if jq -e --argjson w "$want" '. as $r | .proxied == false and any($w[]; .type == $r.type and .content == $r.content)' >/dev/null <<<"$rec"; then
      log "keep: $(jq -r '"\(.type) \(.content)"' <<<"$rec")"
    else
      log "delete: $(jq -r '"\(.type) \(.content)"' <<<"$rec")"
      cf DELETE "$zone/dns_records/$id" >/dev/null
    fi
  done < <(jq -c '.[] | select(.type == "A" or .type == "AAAA" or .type == "CNAME")' <<<"$recs")
  while read -r w; do
    if jq -e --argjson w "$w" 'any(.[]; .type == $w.type and .content == $w.content and .proxied == false)' >/dev/null <<<"$recs"; then
      continue
    fi
    log "create: $(jq -r '"\(.type) \(.content)"' <<<"$w") (DNS only)"
    cf POST "$zone/dns_records" "$(jq -c --arg h "$host" '{type, name: $h, content, proxied: false, ttl: 1}' <<<"$w")" >/dev/null
  done < <(jq -c '.[]' <<<"$want")
  log "DNS is back to the port-forward path. Next: take cloudflare-tunnel out of"
  log "components: in apps/vishnefske/kustomization.yaml (CLOUDFLARE.md, \"Switching back\")."
  exit 0
fi

# --- Access must exist first ------------------------------------------------------
team=$(team_name)
apps=$(cf_list "$acc/access/apps")
aud=$(jq -r --arg d "$host" 'first(.[] | select(.domain == $d) | .aud) // empty' <<<"$apps")
[[ -n $aud ]] || die "no Access application for $host: run scripts/cloudflare-access.sh first (the hostname is never routed without Access)"
jq -e --arg d "$host/.well-known/acme-challenge" 'any(.[]; .domain == $d)' >/dev/null <<<"$apps" ||
  die "no Access bypass app for $host/.well-known/acme-challenge: run scripts/cloudflare-access.sh first"
log "Access: team $team, Pond app AUD $aud"

# --- the tunnel -------------------------------------------------------------
tunnels=$(cf_list "$acc/cfd_tunnel?name=$tunnel_name&is_deleted=false")
new_tunnel=false
tunnel=$(jq -c --arg n "$tunnel_name" 'first(.[] | select(.name == $n)) // empty' <<<"$tunnels")
if [[ -n $tunnel ]]; then
  tid=$(jq -r .id <<<"$tunnel")
  jq -e '.config_src == "cloudflare" or (.config_src == null and .remote_config == true)' >/dev/null <<<"$tunnel" ||
    die "tunnel $tunnel_name ($tid) is locally managed; its routes would come from a config file, not from here. Delete or rename it first"
  log "tunnel $tunnel_name ($tid): exists"
else
  log "tunnel $tunnel_name: create (remotely managed)"
  r=$(cf POST "$acc/cfd_tunnel" "$(jq -cn --arg n "$tunnel_name" '{name: $n, config_src: "cloudflare"}')")
  tid=$(jq -r '.id // "<new tunnel id>"' <<<"$r")
  new_tunnel=true
fi

# --- its routes ---------------------------------------------------------------
ingress=$(jq -cn --arg h "$host" --arg team "$team" --arg aud "$aud" '[
  {hostname: $h, path: "^/\\.well-known/acme-challenge/",
   service: "http://traefik.kube-system.svc.cluster.local:80",
   originRequest: {httpHostHeader: $h}},
  {hostname: $h,
   service: "http://pond.vishnefske.svc.cluster.local:80",
   originRequest: {access: {required: true, teamName: $team, audTag: [$aud]}}},
  {service: "http_status:404"}]')
# Compare without empty fields, which the API may add or drop.
clean='walk(if type == "object" then with_entries(select(.value != null and .value != "" and .value != {})) else . end)'
# A tunnel made just now has no routes yet: nothing to read.
current='null'
if ! $new_tunnel; then
  current=$(cf GET "$acc/cfd_tunnel/$tid/configurations")
fi
# The whole config, not just the routes: WARP routing stays off, and there is
# no tunnel-wide originRequest that could change how route 2 behaves.
config=$(jq -cn --argjson i "$ingress" '{ingress: $i, "warp-routing": {enabled: false}}')
if jq -e --argjson w "$config" "(.config // null | $clean) == (\$w | $clean)" >/dev/null <<<"$current"; then
  log "tunnel routes: unchanged"
else
  log "tunnel routes: set"
  cf PUT "$acc/cfd_tunnel/$tid/configurations" "$(jq -cn --argjson c "$config" '{config: $c}')" >/dev/null
fi

# Private-network routes would let enrolled WARP clients reach the cluster
# through cloudflared without the Pond Access app: refuse to go on.
if ! $new_tunnel; then
  routes=$(cf_list "$acc/teamnet/routes?tunnel_id=$tid&is_deleted=false")
  if [[ $(jq length <<<"$routes") -gt 0 ]]; then
    jq -r '.[] | "    \(.network) (\(.comment // ""))"' <<<"$routes" >&2
    die "tunnel $tunnel_name has private-network routes (above); Pond's tunnel must have none. Delete them in Zero Trust > Networks > Routes"
  fi
fi

# --- DNS: pond.$SITE_HOST -> the tunnel, proxied ------------------------------------
target=$tid.cfargotunnel.com
recs=$(cf_list "$zone/dns_records?name=$host" | only_name "$host")
cname=$(jq -c 'first(.[] | select(.type == "CNAME")) // empty' <<<"$recs")
want_rec=$(jq -cn --arg h "$host" --arg t "$target" --arg c "$comment" \
  '{type: "CNAME", name: $h, content: $t, proxied: true, ttl: 1, comment: $c}')
if [[ -n $cname ]]; then
  if jq -e --arg t "$target" '.content == $t and .proxied == true' >/dev/null <<<"$cname"; then
    log "DNS $host: CNAME $target (proxied): unchanged"
  else
    log "DNS $host: update the CNAME"; describe <<<"[$cname]"
    cf PATCH "$zone/dns_records/$(jq -r .id <<<"$cname")" "$want_rec" >/dev/null
  fi
else
  others=$(jq -c '[.[] | select(.type != "A" and .type != "AAAA")]' <<<"$recs")
  if [[ $(jq length <<<"$others") -gt 0 ]]; then
    log "DNS $host has records a CNAME can't sit beside:"; describe <<<"$others"
    die "remove those by hand first; nothing was changed in DNS"
  fi
  if [[ $(jq length <<<"$recs") -gt 0 ]]; then
    log "DNS $host: these are replaced (--revert puts a DNS-only copy of auth.$SITE_HOST back):"
    describe <<<"$recs"
    while read -r id; do
      cf DELETE "$zone/dns_records/$id" >/dev/null
    done < <(jq -r '.[].id' <<<"$recs")
  fi
  log "DNS $host: create CNAME $target (proxied)"
  cf POST "$zone/dns_records" "$want_rec" >/dev/null
fi

if $print_token; then
  [[ $tid != "<new tunnel id>" ]] || die "no tunnel yet (dry run): nothing to print"
  cf GET "$acc/cfd_tunnel/$tid/token" | jq -r .
else
  log "next: put the tunnel token in Secret cloudflared (--print-token; CLOUDFLARE.md step 7)"
fi
