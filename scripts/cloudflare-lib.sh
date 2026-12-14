# shellcheck shell=bash
# Shared by scripts/cloudflare-access.sh and scripts/cloudflare-tunnel.sh:
# one Cloudflare API call at a time, the token kept out of argv and output.
#
# Everything human-readable goes to stderr; stdout is kept for what a caller
# pipes (cloudflare-tunnel.sh --print-token).

# A failed call inside $(...) must stop the script, not just the subshell.
shopt -s inherit_errexit

CF_API=https://api.cloudflare.com/client/v4
DRY_RUN=false

log() { printf '%s\n' "$*" >&2; }
die() { printf '%s: %s\n' "${0##*/}" "$*" >&2; exit 1; }

# need_env VAR...: every named variable must be set and non-empty.
need_env() {
  local v
  for v in "$@"; do
    [[ -n ${!v:-} ]] || die "$v is not set (export it in the shell; it is never read from git)"
  done
}

need_tools() {
  local t
  for t in curl jq; do
    command -v "$t" >/dev/null || die "$t is not on PATH"
  done
}

# The Authorization header, written to a pipe (curl -H @file), so the token
# is never an argument that `ps` would show.
_cf_auth_header() { printf 'Authorization: Bearer %s\n' "$CF_API_TOKEN"; }

# _cf_call METHOD PATH [JSON]: one API call; prints the whole response, or
# prints Cloudflare's errors (never the token) and exits.
_cf_call() {
  local method=$1 path=$2 body=${3-} out
  if [[ -n $body ]]; then
    out=$(curl --silent --show-error --proto '=https' --tlsv1.2 --max-time 60 \
      -X "$method" -H @<(_cf_auth_header) -H 'Content-Type: application/json' \
      --data-binary @- "$CF_API$path" <<<"$body") || die "$method $path: curl failed"
  else
    out=$(curl --silent --show-error --proto '=https' --tlsv1.2 --max-time 60 \
      -X "$method" -H @<(_cf_auth_header) \
      "$CF_API$path") || die "$method $path: curl failed"
  fi
  if ! jq -e '.success == true' >/dev/null 2>&1 <<<"$out"; then
    log "$method $path failed:"
    jq -r '(.errors // [])[] | "  \(.code): \(.message)"' <<<"$out" >&2 2>/dev/null ||
      log "  (not a Cloudflare API response)"
    exit 1
  fi
  printf '%s\n' "$out"
}

# cf METHOD PATH [JSON]: one call; prints its .result. GET always runs.
# With --dry-run anything else is logged with its body and not sent, and
# prints `null` (callers handle that).
cf() {
  local method=$1 path=$2 body=${3-} out
  if [[ $method != GET ]] && $DRY_RUN; then
    log "  DRY-RUN would send: $method $path"
    if [[ -n $body ]]; then jq -S . <<<"$body" | sed 's/^/      /' >&2; fi
    echo null
    return 0
  fi
  out=$(_cf_call "$@") || exit 1
  jq -c '.result' <<<"$out"
}

# cf_list PATH: every page of a list endpoint, as one JSON array.
cf_list() {
  local path=$1 sep='?' page=1 pages all='[]' out
  [[ $path == *\?* ]] && sep='&'
  while :; do
    out=$(_cf_call GET "$path${sep}per_page=50&page=$page") || exit 1
    all=$(jq -c --argjson a "$all" '$a + (.result // [])' <<<"$out")
    pages=$(jq -r '.result_info.total_pages // 1' <<<"$out")
    ((page >= pages)) && break
    page=$((page + 1))
  done
  printf '%s\n' "$all"
}

# team_name: the Zero Trust team (the <team> of <team>.cloudflareaccess.com).
team_name() {
  local org domain
  org=$(cf GET "/accounts/$CF_ACCOUNT_ID/access/organizations")
  domain=$(jq -r '.auth_domain // empty' <<<"$org")
  [[ $domain == *.cloudflareaccess.com ]] ||
    die "no Zero Trust organization (team domain) on this account: create one in the Cloudflare dashboard (Zero Trust) first"
  printf '%s\n' "${domain%.cloudflareaccess.com}"
}
