#!/usr/bin/env bash
# The pond-db Job's script (pond-db.yaml: db.sh and sync.sql),
# run for real against a throwaway PostgreSQL and Guacamole 1.6.0's own
# schema: the owner is the only user and has no usable password and no
# admin rights, guacadmin and any other user go, the connections file is the
# whole truth, a bad file changes nothing and never shows a VNC password,
# and a schema/image version mismatch stops the Job.
#
# Needs initdb, pg_ctl, psql (PostgreSQL 17, the major of vishnefske/postgres)
# and curl on PATH. `just pond-db-test`; CI job `pond-db`.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
manifest="$here/../pond-db.yaml"
schema_url=https://raw.githubusercontent.com/apache/guacamole-client/1.6.0/extensions/guacamole-auth-jdbc/modules/guacamole-auth-jdbc-postgresql/schema/001-create-schema.sql
schema_sha=7c9dd608b92274bda78823471116366ede7e8450d9783476e461b0347f59e159

work=$(mktemp -d)
cleanup() {
  pg_ctl -D "$work/pg" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

fails=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fails=$((fails + 1)); }
holds() { # holds NAME COMMAND...: ok when the command succeeds
  local name=$1; shift
  if "$@"; then ok "$name"; else bad "$name"; fi
}
never() { # never NAME COMMAND...: ok when the command fails
  local name=$1; shift
  if "$@"; then bad "$name"; else ok "$name"; fi
}
check() { # check NAME EXPECTED ACTUAL
  local name=$1 expected=$2 actual=$3
  if [[ "$expected" == "$actual" ]]; then ok "$name"; else bad "$name: expected [$expected], got [$actual]"; fi
}

# The two ConfigMap keys, as the Job mounts them (a block scalar indented 4).
mkdir -p "$work/scripts"
for key in db.sh sync.sql; do
  awk -v key="  $key: |" '
    $0 == key { on = 1; next }
    on && /^ {0,3}[^ ]/ { exit }
    on { sub(/^    /, ""); print }' "$manifest" > "$work/scripts/$key"
  [[ -s "$work/scripts/$key" ]] || { echo "no $key in $manifest" >&2; exit 1; }
done

curl --proto =https -fsSL "$schema_url" -o "$work/001-create-schema.sql"
echo "$schema_sha  $work/001-create-schema.sql" | sha256sum -c --quiet

# PostgreSQL with password (SCRAM) auth on a private socket, as in the cluster.
printf 'supersecret' > "$work/pw"
initdb -D "$work/pg" -U super --pwfile="$work/pw" -A scram-sha-256 -E UTF8 --no-locale >/dev/null
mkdir "$work/sock"
pg_ctl -D "$work/pg" -w -l "$work/pg.log" \
  -o "-c listen_addresses='' -k $work/sock" start >/dev/null

export PGHOST="$work/sock" SCHEMA="$work/001-create-schema.sql"
export POSTGRES_USER=super POSTGRES_PASSWORD=supersecret
export POND_DB_NAME=pond POND_DB_USER=pond POND_DB_PASSWORD="g'pw\"x"
export GUACAMOLE_VERSION=1.6.0 OWNER_EMAIL=Owner@Example.ORG
export CONNECTIONS="$work/none.json"
owner=owner@example.org

job() { bash "$work/scripts/db.sh" > "$work/out" 2>&1; }
q() { local sql=$1; PGPASSWORD=supersecret psql -X -qtA -v ON_ERROR_STOP=1 -U super -d pond -c "$sql"; }

# --- first run: database, schema, the owner
if job; then ok "first run"; else bad "first run"; cat "$work/out"; exit 1; fi
check "schema version recorded" 1.6.0 "$(q 'SELECT version FROM homelab_schema')"
check "database owned by its role" pond \
  "$(q "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'pond'")"
check "exactly one user, the owner lower-cased" "$owner" \
  "$(q "SELECT string_agg(name, ',') FROM guacamole_entity WHERE type = 'USER'")"
check "no guacadmin" 0 "$(q "SELECT count(*) FROM guacamole_entity WHERE name = 'guacadmin'")"
check "owner has no system permission" 0 "$(q 'SELECT count(*) FROM guacamole_system_permission')"
check "owner may READ itself and nothing more" READ \
  "$(q "SELECT string_agg(permission::text, ',') FROM guacamole_user_permission")"
check "the role can log in with its password" 1 \
  "$(PGPASSWORD="$POND_DB_PASSWORD" psql -X -qtA -U pond -d pond -c 'SELECT 1')"
h1=$(q "SELECT encode(password_hash, 'hex') FROM guacamole_user")
check "password hash is 32 random bytes" 64 "${#h1}"
# Guacamole's check is SHA-256(password || HEX(salt)); the empty password and
# 'guacadmin' must not match.
for pw in '' guacadmin; do
  check "password '$pw' does not log in" f "$(q "SELECT password_hash = sha256(convert_to('$pw' || upper(encode(password_salt, 'hex')), 'UTF8')) FROM guacamole_user")"
done
holds "no connections file: said so" grep -q 'no Secret pond-connections' "$work/out"

# --- someone added guacadmin (002-create-admin-user.sql), another user and
# made the owner an administrator: the next run undoes all of it.
q "INSERT INTO guacamole_entity (name, type) VALUES ('guacadmin', 'USER'), ('mallory', 'USER');
   INSERT INTO guacamole_user (entity_id, password_hash, password_salt, password_date)
     SELECT entity_id, decode('CA458A7D494E3BE824F5E1E175A1556C0F8EEF2C2D7DF3633BEC4A29C4411960', 'hex'),
            decode('FE24ADC5E11E2B25288D1704ABE67A79E342ECC26064CE69C5B3177795A82264', 'hex'), now()
     FROM guacamole_entity WHERE name IN ('guacadmin', 'mallory');
   INSERT INTO guacamole_system_permission SELECT entity_id, 'ADMINISTER' FROM guacamole_entity WHERE type = 'USER';
   UPDATE guacamole_user SET disabled = true;
   INSERT INTO guacamole_entity (name, type) VALUES ('admins', 'USER_GROUP');" >/dev/null
if job; then ok "second run"; else bad "second run"; cat "$work/out"; fi
check "guacadmin and mallory are gone" "$owner" \
  "$(q "SELECT string_agg(name, ',') FROM guacamole_entity WHERE type = 'USER'")"
check "user groups removed" 0 "$(q "SELECT count(*) FROM guacamole_entity WHERE type = 'USER_GROUP'")"
check "ADMINISTER revoked" 0 "$(q 'SELECT count(*) FROM guacamole_system_permission')"
check "owner enabled again" f "$(q 'SELECT disabled FROM guacamole_user')"
h2=$(q "SELECT encode(password_hash, 'hex') FROM guacamole_user")
holds "password hash re-randomised every run" [ "$h1" != "$h2" ]

# --- connections
pw1="vnc'pw\"one\\x"
cat > "$work/c.json" <<EOF
{
  "connections": [
    { "name": "office", "hostname": "192.0.2.10", "port": 5900, "password": "$(printf '%s' "$pw1" | sed 's/\\/\\\\/g; s/"/\\"/g')" },
    { "name": "lab", "hostname": "192.0.2.11", "password": "two",
      "parameters": { "disable-paste": "false", "read-only": true } },
    { "name": "rdp", "protocol": "rdp", "hostname": "192.0.2.12", "username": "ru", "password": "rdp-pw-9f3a" }
  ]
}
EOF
export CONNECTIONS="$work/c.json"
if job; then ok "connections run"; else bad "connections run"; cat "$work/out"; fi
holds "names logged" grep -q '^connections: lab, office, rdp$' "$work/out"
never "no password logged" grep -qF -e "$pw1" -e two -e rdp-pw-9f3a "$work/out"
check "three connections" "lab,office,rdp" "$(q "SELECT string_agg(connection_name, ',' ORDER BY connection_name) FROM guacamole_connection")"
p() { # p CONNECTION PARAMETER
  local connection=$1 parameter=$2
  q "SELECT parameter_value FROM guacamole_connection_parameter p JOIN guacamole_connection c USING (connection_id) WHERE c.connection_name = '$connection' AND p.parameter_name = '$parameter'"
}
check "password stored exactly" "$pw1" "$(p office password)"
check "port given" 5900 "$(p office port)"
check "port defaults to 5900" 5900 "$(p lab port)"
check "copy off by default" true "$(p office disable-copy)"
check "paste off by default" true "$(p office disable-paste)"
check "paste overridden per connection" false "$(p lab disable-paste)"
check "a JSON boolean becomes text" true "$(p lab read-only)"
check "rdp port defaults to 3389" 3389 "$(p rdp port)"
check "rdp username stored" ru "$(p rdp username)"
check "rdp ignore-cert default" true "$(p rdp ignore-cert)"
check "vnc has no rdp default" "" "$(p office ignore-cert)"
check "no sftp" false "$(p office enable-sftp)"
check "no recording" "" "$(p office recording-path)"
check "owner may READ all" 3 \
  "$(q "SELECT count(*) FROM guacamole_connection_permission cp JOIN guacamole_entity e USING (entity_id) WHERE e.name = '$owner' AND permission = 'READ'")"
office_id=$(q "SELECT connection_id FROM guacamole_connection WHERE connection_name = 'office'")

# --- a connection added by hand, a group and a guacd override: all undone
q "INSERT INTO guacamole_connection (connection_name, protocol) VALUES ('rogue', 'ssh');
   UPDATE guacamole_connection SET proxy_hostname = '203.0.113.9' WHERE connection_name = 'office';" >/dev/null
# --- and "lab" is dropped from the file
cat > "$work/c.json" <<'EOF'
{ "connections": [ { "name": "office", "hostname": "192.0.2.20", "password": "new" } ] }
EOF
if job; then ok "pruning run"; else bad "pruning run"; cat "$work/out"; fi
check "only the file's connections remain" office "$(q "SELECT string_agg(connection_name, ',') FROM guacamole_connection")"
check "kept connection keeps its id" "$office_id" "$(q "SELECT connection_id FROM guacamole_connection")"
check "hostname updated" 192.0.2.20 "$(p office hostname)"
check "guacd override removed" "" "$(q "SELECT proxy_hostname FROM guacamole_connection")"

# --- bad files: nothing changes, no password in the output
before=$(q "SELECT string_agg(parameter_name || '=' || parameter_value, ',' ORDER BY parameter_name) FROM guacamole_connection_parameter")
printf '{ "connections": [ { "name": "x", "hostname": "h", "password": "leak-me-1" } ' > "$work/c.json"
if job; then bad "invalid JSON accepted"; else ok "invalid JSON refused: $(tail -1 "$work/out")"; fi
never "invalid JSON: no password in the output" grep -q leak-me-1 "$work/out"
for bad_json in \
  '{"connections":[{"name":"x","hostname":"h","protocol":"ssh","password":"leak-me-2"}]}' \
  '{"connections":[{"name":"x","password":"leak-me-2"}]}' \
  '{"connections":[{"name":"x","hostname":"a","password":"leak-me-2"},{"name":"x","hostname":"b"}]}'; do
  printf '%s\n' "$bad_json" > "$work/c.json"
  if job; then bad "refused: $bad_json"; else ok "refused: $(tail -1 "$work/out")"; fi
  never "  and no password in the output" grep -q leak-me-2 "$work/out"
done
check "a refused file changed nothing" "$before" \
  "$(q "SELECT string_agg(parameter_name || '=' || parameter_value, ',' ORDER BY parameter_name) FROM guacamole_connection_parameter")"

# --- the documented example is accepted as it stands
export CONNECTIONS="$here/connections.example.json"
holds "connections.example.json run" job
check "example: all three connections" "desk,lab (view only, paste allowed),rainier (RDP remote login)" \
  "$(q "SELECT string_agg(connection_name, ',' ORDER BY connection_name) FROM guacamole_connection")"
check "example: read-only kept" true "$(p 'lab (view only, paste allowed)' read-only)"
export CONNECTIONS="$work/c.json"

# --- an empty list removes every connection
echo '{"connections": []}' > "$work/c.json"
holds "empty list run" job
check "no connections" 0 "$(q 'SELECT count(*) FROM guacamole_connection')"

# --- another image version: stop, change nothing
if GUACAMOLE_VERSION=1.6.1 job; then bad "version mismatch accepted"; else ok "version mismatch refused"; fi
holds "mismatch explains itself" grep -q "apply the image's upgrade SQL" "$work/out"

echo "$fails failure(s)"
[[ "$fails" -eq 0 ]]
