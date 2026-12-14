#!/usr/bin/env bash
# A stand-in for curl, for scripts/cloudflare-test.sh only: it never touches
# the network. Linked into a temporary PATH as `curl`, it understands the
# few options scripts/cloudflare-lib.sh uses and answers from $STUB_DIR:
#
#   $STUB_DIR/r/<key>   the response for "<METHOD> <path>", key = that string
#                       with every non-alphanumeric character as _
#   otherwise           GET: an empty list; POST: the body echoed back with a
#                       new id (and aud); PUT/PATCH/DELETE: {"id": "x"}
#
# It logs "<METHOD> <path>" to $STUB_DIR/calls, each body sent (as
# {"m", "p", "b"}) to $STUB_DIR/bodies, and its argv to $STUB_DIR/argv, and
# answers an authentication error unless the Authorization header, read
# from the -H @file, is "Bearer $CF_API_TOKEN".
set -euo pipefail
: "${STUB_DIR:?}"
base=https://api.cloudflare.com/client/v4
method=GET url='' body='' auth=''
printf '%s\n' "$*" >>"$STUB_DIR/argv"
while [[ $# -gt 0 ]]; do
  case $1 in
    -X) method=$2; shift ;;
    -H)
      if [[ $2 == @* ]]; then
        auth=$(grep -i '^Authorization: ' "${2#@}" || true)
      fi
      shift
      ;;
    --data-binary)
      [[ $2 == @- ]] || { echo "stub curl: only --data-binary @- is supported" >&2; exit 2; }
      body=$(cat)
      shift
      ;;
    --max-time | --proto) shift ;;
    --silent | --show-error | --tlsv1.2) ;;
    https://*) url=$1 ;;
    *) echo "stub curl: unexpected argument $1" >&2; exit 2 ;;
  esac
  shift
done
[[ $url == "$base"/* ]] || { echo "stub curl: not the Cloudflare API: $url" >&2; exit 2; }
path=${url#"$base"}
printf '%s %s\n' "$method" "$path" >>"$STUB_DIR/calls"
if [[ $auth != "Authorization: Bearer $CF_API_TOKEN" ]]; then
  echo '{"success":false,"errors":[{"code":10000,"message":"Authentication error"}]}'
  exit 0
fi
if [[ $method != GET ]]; then
  jq -c -n --arg m "$method" --arg p "$path" --arg b "$body" \
    '{m: $m, p: $p, b: (if $b == "" then null else ($b | fromjson) end)}' >>"$STUB_DIR/bodies"
fi
key=$(printf '%s %s' "$method" "$path" | tr -c 'A-Za-z0-9' '_')
if [[ -f $STUB_DIR/r/$key ]]; then
  cat "$STUB_DIR/r/$key"
  exit 0
fi
case $method in
  GET) echo '{"success":true,"result":[],"result_info":{"page":1,"total_pages":1}}' ;;
  POST)
    n=$(grep -c '^POST ' "$STUB_DIR/calls")
    jq -c --arg id "new-$n" '{success: true, result: (. + {id: $id, aud: "aud-\($id)"})}' <<<"$body"
    ;;
  *) echo '{"success":true,"result":{"id":"x"}}' ;;
esac
