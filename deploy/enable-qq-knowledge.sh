#!/bin/sh
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
release=/opt/personal-assistant/qq-dialogue-$revision
test -f "$release/assistant_cli/knowledge_public.py"
dir=/etc/systemd/system
name=pa-qq-knowledge-review
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
sed "s|@RELEASE@|$release|g" deploy/systemd/pa-qq-knowledge-review.service > "$tmp/$name.service"
cp deploy/systemd/pa-knowledge-review.timer "$tmp/$name.timer"
for kind in service timer; do
    path="$dir/$name.$kind"
    if [ -f "$path" ]; then
        if [ "$kind" = service ]; then
            grep -Fxq '# Managed by personal-assistant QQ knowledge review' "$path"
        else
            cmp -s "$tmp/$name.timer" "$path"
        fi
    elif systemctl cat "$name.$kind" >/dev/null 2>&1; then
        exit 2
    fi
done
sudo -n systemd-analyze verify "$tmp/$name.service" "$tmp/$name.timer"
sudo -n install -m 0644 "$tmp/$name.service" "$tmp/$name.timer" "$dir/"
sudo -n systemctl daemon-reload
sudo -n systemctl start "$name.service"
test "$(systemctl show "$name.service" -p Result --value)" = success
sudo -n systemctl enable --now "$name.timer"
systemctl is-active --quiet "$name.timer"
printf 'QQ public knowledge review passed; quarter-hour timer enabled.\n'
