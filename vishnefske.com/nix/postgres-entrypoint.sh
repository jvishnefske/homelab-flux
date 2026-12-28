# PostgreSQL for keycloak/gitea/gerrit (port of services/init-databases.sh).
#
# env: POSTGRES_USER, POSTGRES_PASSWORD   superuser
#      DATABASES="keycloak gitea gerrit"  one database + owner role each, from
#      <NAME>_DB_NAME, <NAME>_DB_USER, <NAME>_DB_PASSWORD (NAME upper-cased)
#      PGDATA                             set by the image
# initdb runs on an empty PGDATA. Roles/databases are reconciled on every
# start (created if missing, passwords reset from env), so rotating a
# password is: change the Secret, restart the pod.
: "${POSTGRES_USER:?}" "${POSTGRES_PASSWORD:?}" "${PGDATA:?}"
export PGDATA
sock=/tmp

mkdir -p "$PGDATA"
chmod 700 "$PGDATA"
if [ ! -s "$PGDATA/PG_VERSION" ]; then
  pw=$(mktemp)
  printf '%s' "$POSTGRES_PASSWORD" > "$pw"
  initdb -D "$PGDATA" -U "$POSTGRES_USER" --pwfile="$pw" -E UTF8 --no-locale \
    --auth-local=trust --auth-host=scram-sha-256
  rm -f "$pw"
  printf '%s\n' 'host all all 0.0.0.0/0 scram-sha-256' 'host all all ::/0 scram-sha-256' \
    >> "$PGDATA/pg_hba.conf"
fi

# Reconcile roles and databases on a socket-only server.
pg_ctl -D "$PGDATA" -w -o "-c listen_addresses='' -k $sock" start
for svc in ${DATABASES:-}; do
  up=$(printf '%s' "$svc" | tr '[:lower:]' '[:upper:]')
  n=${up}_DB_NAME u=${up}_DB_USER p=${up}_DB_PASSWORD
  echo "postgres-entrypoint: database ${!n}, owner ${!u}"
  # The password goes in via the environment (\getenv), not argv.
  DB_PW=${!p} psql -q -v ON_ERROR_STOP=1 -h "$sock" -U "$POSTGRES_USER" -d postgres \
    -v db="${!n}" -v usr="${!u}" <<'SQL'
\getenv pw DB_PW
SELECT format('CREATE ROLE %I LOGIN', :'usr')
  WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'usr')\gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', :'usr', :'pw')\gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'usr')
  WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db')\gexec
SQL
done
pg_ctl -D "$PGDATA" -w -m fast stop

exec postgres -D "$PGDATA" -k "$sock" -c listen_addresses='*' "$@"
