#!/bin/sh
# Install the shared reminder store and QQ sender after the ordinary chat release exists.
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
release=/opt/personal-assistant/qq-dialogue-$revision
test -d "$release/assistant_cli"
old=/var/lib/pa-task-review/personal-assistant/assistant.sqlite3
shared=/var/lib/pa-tasks/tasks.sqlite
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-tasks
if [ -f "$old" ]; then
    sudo -n env PYTHONPATH="$release" /usr/bin/python3 -B -c \
      'import json,sys; from assistant_cli.task_migration import migrate_tasks; print(json.dumps(migrate_tasks(sys.argv[1],sys.argv[2])))' \
      "$old" "$shared"
    sudo -n chown pa-qq:pa-qq "$shared" "$shared"-wal "$shared"-shm 2>/dev/null || sudo -n chown pa-qq:pa-qq "$shared"
    sudo -n chmod 0660 "$shared" "$shared"-wal "$shared"-shm 2>/dev/null || sudo -n chmod 0660 "$shared"
fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
for unit in pa-task-review.service pa-task-review.timer pa-qq-task-remind.service pa-qq-task-remind.timer; do
    sudo -n install -m 0644 "deploy/systemd/$unit" "$tmp/$unit"
    sudo -n systemd-analyze verify "$tmp/$unit" >/dev/null
    sudo -n install -m 0644 "$tmp/$unit" "/etc/systemd/system/$unit"
done
sudo -n systemctl daemon-reload
sudo -n systemctl enable pa-task-review.timer pa-qq-task-remind.timer
sudo -n systemctl restart pa-task-review.timer pa-qq-task-remind.timer
sudo -n systemctl restart pa-qq-chat.service
systemctl is-active --quiet pa-qq-chat.service
printf 'QQ reminder store and sender release %s active.\n' "$revision"
