#!/bin/sh
# Install the mediated follow-up sender after the matching QQ chat release exists.
set -eu
umask 077
revision=$1
case "$revision" in ''|*[!0-9a-f]*) exit 2 ;; esac
test "${#revision}" -eq 40
release=/opt/personal-assistant/qq-dialogue-$revision
sudo -n test -f "$release/assistant_cli/follow_delivery.py"
sudo -n test -f "$release/deploy/qq_follow_send.py"
test "$(systemctl show pa-qq-chat.service -p WorkingDirectory --value)" = "$release"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
sed "s|@RELEASE@|$release|g" deploy/systemd/pa-qq-follow-send.service >"$tmp/pa-qq-follow-send.service"
cp deploy/systemd/pa-qq-follow-send.timer "$tmp/pa-qq-follow-send.timer"
sudo -n systemd-analyze verify "$tmp/pa-qq-follow-send.service" "$tmp/pa-qq-follow-send.timer"
sudo -n install -m 0644 "$tmp/pa-qq-follow-send.service" "$tmp/pa-qq-follow-send.timer" /etc/systemd/system/
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now pa-qq-follow-send.timer
systemctl is-active --quiet pa-qq-follow-send.timer
printf 'QQ follow notification timer enabled for %s; first send waits for the timer.\n' "$revision"
