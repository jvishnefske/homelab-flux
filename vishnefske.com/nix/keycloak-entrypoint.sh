# Keycloak, pre-built for postgres (KC_BUILD = the `kc.sh build` output in
# the store). Its home must be writable, so it's assembled under /tmp with
# lib/providers/themes linked from the store, like the NixOS module does.
#
# Runtime config is the usual KC_* env (KC_DB_URL, KC_HOSTNAME, ...).
# Realm JSON files mounted at /realm are imported on start (skipped by
# Keycloak if the realm already exists).
: "${KC_BUILD:?}"
home=/tmp/keycloak
rm -rf "$home"
mkdir -p "$home/data/import"
ln -s "$KC_BUILD/lib" "$KC_BUILD/providers" "$KC_BUILD/themes" "$home/"
cp -r "$KC_BUILD/conf" "$home/conf"
chmod -R u+w "$home/conf"
export KC_HOME_DIR=$home KC_CONF_DIR=$home/conf

args=(start --optimized)
shopt -s nullglob
realms=(/realm/*.json)
if [ ${#realms[@]} -gt 0 ]; then
  cp -L "${realms[@]}" "$home/data/import/"
  args+=(--import-realm)
fi
exec "$KC_BUILD/bin/kc.sh" "${args[@]}" "$@"
