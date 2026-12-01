#!/bin/sh
# Open owner reminder operations after installing a release whose chat service
# contains the local echo boundary. This script is for the operator/Codex; the
# development session must not run it against production.
set -eu
umask 077
revision=$1
case "$revision" in ''|*[!0-9a-f]*) exit 2 ;; esac
test "${#revision}" -eq 40
release=/opt/personal-assistant/qq-dialogue-$revision
dropin=/etc/systemd/system/pa-qq-chat.service.d/review-store.conf
sudo -n test -f "$release/assistant_cli/reminder_echo.py"
sudo -n test -f "$dropin"
test "$(systemctl show pa-qq-chat.service -p WorkingDirectory --value)" = "$release"
if ! grep -Fxq 'Environment=PA_REMINDER_REVIEW_ONLY=1' "$dropin"; then
    grep -Fxq 'SupplementaryGroups=pa-task-store' "$dropin"
    systemctl is-active --quiet pa-qq-chat.service
    exit 0
fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
sudo -n cat "$dropin" | grep -Fvx 'Environment=PA_REMINDER_REVIEW_ONLY=1' >"$tmp/review-store.conf" || true
grep -q 'SupplementaryGroups=pa-task-store' "$tmp/review-store.conf"
sudo -n install -m 0644 "$tmp/review-store.conf" "$dropin"
sudo -n systemctl daemon-reload
sudo -n systemctl restart pa-qq-chat.service
systemctl is-active --quiet pa-qq-chat.service
printf 'QQ reminder title echo boundary installed; owner operations open on %s.\n' "$revision"
