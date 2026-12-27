# Gerrit site on a writable volume (GERRIT_SITE). `init --batch` runs on the
# first start and whenever the war version changes; the settings below are
# re-applied on every start, so the env is the source of truth.
#
# env: CANONICAL_WEB_URL    https://git.example.com/
#      OAuth login, one of:
#        DEX_URL            https://auth.example.com   (Dex issuer; wins if set)
#        KEYCLOAK_URL + KEYCLOAK_REALM
#      OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET
#      JAVA_OPTS            optional, e.g. -Xmx512m
: "${GERRIT_SITE:?}" "${GERRIT_WAR:?}" "${GERRIT_VERSION:?}" "${CANONICAL_WEB_URL:?}"
: "${OAUTH_CLIENT_ID:?}" "${OAUTH_CLIENT_SECRET:?}"
if [ -z "${DEX_URL:-}" ]; then
  : "${KEYCLOAK_URL:?set DEX_URL or KEYCLOAK_URL}" "${KEYCLOAK_REALM:?}"
fi
site=$GERRIT_SITE
export HOME=$site/home
mkdir -p "$HOME"

if [ "$(cat "$site/.nix-gerrit-version" 2>/dev/null)" != "$GERRIT_VERSION" ]; then
  java -Duser.home="$HOME" -jar "$GERRIT_WAR" init --batch --no-auto-start --install-all-plugins -d "$site"
  echo "$GERRIT_VERSION" > "$site/.nix-gerrit-version"
fi
install -m 0644 "$GERRIT_OAUTH_JAR" "$site/plugins/oauth.jar"

# secure.config must never exist with a looser mode, even briefly.
[ -e "$site/etc/secure.config" ] || install -m 600 /dev/null "$site/etc/secure.config"
chmod 600 "$site/etc/secure.config"
cfg() { git config -f "$site/etc/gerrit.config" "$@"; }
sec() { git config -f "$site/etc/secure.config" "$@"; }
if [ -n "${DEX_URL:-}" ]; then
  oauth=plugin.gerrit-oauth-provider-dex-oauth
else
  oauth=plugin.gerrit-oauth-provider-keycloak-oauth
fi
cfg gerrit.canonicalWebUrl "$CANONICAL_WEB_URL"
cfg httpd.listenUrl 'proxy-https://*:8080/'
cfg sshd.listenAddress off
cfg auth.type OAUTH
cfg auth.gitBasicAuthPolicy HTTP
if [ -n "${DEX_URL:-}" ]; then
  cfg "$oauth.root-url" "$DEX_URL"
else
  cfg "$oauth.root-url" "$KEYCLOAK_URL"
  cfg "$oauth.realm" "$KEYCLOAK_REALM"
fi
# Only the selected provider's section is kept, or Gerrit lists both logins.
for stale in dex keycloak; do
  [ "plugin.gerrit-oauth-provider-$stale-oauth" = "$oauth" ] || cfg --remove-section "plugin.gerrit-oauth-provider-$stale-oauth" 2>/dev/null || true
  [ "plugin.gerrit-oauth-provider-$stale-oauth" = "$oauth" ] || sec --remove-section "plugin.gerrit-oauth-provider-$stale-oauth" 2>/dev/null || true
done
cfg "$oauth.client-id" "$OAUTH_CLIENT_ID"
sec "$oauth.client-secret" "$OAUTH_CLIENT_SECRET"

# shellcheck disable=SC2086
exec java -Duser.home="$HOME" ${JAVA_OPTS:-} -jar "$GERRIT_WAR" daemon -d "$site" --console-log "$@"
