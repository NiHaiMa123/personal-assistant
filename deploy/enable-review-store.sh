#!/bin/sh
# Switch the existing counts-only timer to the migrated task ledger.
set -eu
umask 077
revision=$1
case "$revision" in ''|*[!0-9a-f]*) exit 2 ;; esac
test "${#revision}" -eq 40
code=/opt/pa-task-review/$revision
old=/var/lib/pa-task-review/personal-assistant/assistant.sqlite3
shared=/var/lib/pa-tasks/tasks.sqlite
unit=/etc/systemd/system/pa-task-review.service.d/zz-migrated-store.conf
chat=/etc/systemd/system/pa-qq-chat.service.d/review-store.conf
tmp=$(mktemp -d)
restore=no
finish() {
    if [ "$restore" = yes ]; then
        for entry in "$unit" "$chat"; do
            prev="$tmp/$(basename "$entry").prev"
            if [ -f "$prev" ]; then sudo -n install -m 0644 "$prev" "$entry"
            else sudo -n rm -f "$entry"; fi
        done
        sudo -n systemctl daemon-reload
        sudo -n systemctl start pa-task-review.timer
    fi
    rm -rf -- "$tmp"
}
trap finish EXIT
sudo -n test -f "$old"
systemctl is-active --quiet pa-task-review.timer
getent group pa-task-store >/dev/null || sudo -n groupadd --system pa-task-store
sudo -n install -d -m 0755 "$code/assistant_cli" "$(dirname "$unit")" "$(dirname "$chat")"
sudo -n install -m 0644 assistant_cli/*.py "$code/assistant_cli/"
sudo -n install -d -o root -g pa-task-store -m 2770 /var/lib/pa-tasks
for entry in "$unit" "$chat"; do
    if [ -f "$entry" ]; then cp "$entry" "$tmp/$(basename "$entry").prev"; fi
done
restore=yes
sudo -n systemctl stop pa-task-review.timer
# Let an in-flight review finish before taking its final snapshot.
for i in $(seq 1 65); do
    case "$(systemctl show pa-task-review.service -p ActiveState --value)" in inactive|failed) break ;; esac
    sleep 1
done
test "$(systemctl show pa-task-review.service -p ActiveState --value)" = inactive
if ! sudo -n test -e "$unit"; then
    sudo -n env PYTHONPATH="$code" python3 -B -c 'import sys; from assistant_cli.task_migration import migrate_tasks; print(migrate_tasks(*sys.argv[1:]))' "$old" "$shared"
else
    sudo -n test -f "$shared"
fi
sudo -n chown pa-brain:pa-task-store "$shared"
sudo -n chmod 0660 "$shared"
cat >"$tmp/review" <<EOF
[Service]
WorkingDirectory=$code
SupplementaryGroups=pa-task-store
ReadWritePaths=/var/lib/pa-tasks
ExecStart=
ExecStart=/usr/bin/python3 -B -m assistant_cli.review_preview --db $shared
UMask=0007
EOF
cat >"$tmp/chat" <<EOF
[Service]
SupplementaryGroups=pa-task-store
Environment=PA_REMINDER_REVIEW_ONLY=1
EOF
sudo -n install -m 0644 "$tmp/review" "$unit"
sudo -n install -m 0644 "$tmp/chat" "$chat"
sudo -n systemctl daemon-reload
sudo -n systemctl start pa-task-review.service
test "$(systemctl show pa-task-review.service -p Result --value)" = success
sudo -n systemctl start pa-task-review.timer
restore=no
printf 'Migrated task review oneshot passed on %s.\n' "$revision"
