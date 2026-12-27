# Gitea with its state on /data. app.ini is (re)written from GITEA__section__KEY
# env on every start, the same as the upstream image.
mkdir -p /data/custom/conf /data/home
export HOME=/data/home
ini=/data/custom/conf/app.ini
[ -f "$ini" ] || : > "$ini"
gitea config edit-ini --config "$ini" --apply-env --in-place
exec gitea web --config "$ini" "$@"
