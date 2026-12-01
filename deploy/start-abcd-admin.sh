#!/bin/sh
# Called by the host administrator from a reviewed release directory after quiescing the old worker.
set -eu
root=/var/lib/pa-abcd-dev
old=/var/lib/pa-brain/pa-development-20261201
work=$root/work
lease=/run/pa-abcd-delegation
unit=pa-abcd-worker.service
native_session=${1:?pass the original A-D native session ID}
case "$native_session" in *[!a-zA-Z0-9_-]*|'') exit 2;; esac
test "$(id -u)" = 0
test "$(systemctl is-active "$unit" || :)" = inactive
test ! -f "$old/abcd-run/finished"
test ! -f "$old/abcd-run/completion"
test ! -f "$old/abcd-run/incident"
test ! -e "$work"
getent passwd pa-abcd-dev >/dev/null || useradd --system --user-group --home-dir "$root" --shell /usr/sbin/nologin pa-abcd-dev
install -d -o root -g root -m 0711 "$root"
install -d -o pa-abcd-dev -g pa-abcd-dev -m 0700 "$work"
install -d -o pa-abcd-dev -g pa-brain -m 2750 "$root/observed"
install -d -o pa-brain -g pa-abcd-dev -m 2750 "$root/control"
install -d -o pa-abcd-dev -g pa-abcd-dev -m 0700 "$work/abcd-run" "$work/home" "$work/config" "$work/state" "$work/cache" "$work/data/devin/cli"
# Copy the exact paused checkout, including uncommitted work. No hard links or shared object store.
cp -a "$old/repo" "$work/repo"
test ! -e "$work/repo/.git/objects/info/alternates"
test -d "$work/repo/.git"
test ! -L "$work/repo/.git"
cp -aL "$old/cli-3000.15.14" "$work/cli-3000.15.14"
python3 - "$old/data/devin/cli/sessions.db" "$work/data/devin/cli/sessions.db" "$native_session" <<'PY'
import sqlite3,sys
from contextlib import closing
with closing(sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True)) as source, closing(sqlite3.connect(sys.argv[2])) as dest:
    if not source.execute("SELECT 1 FROM message_nodes WHERE session_id=? LIMIT 1",(sys.argv[3],)).fetchone():
        raise ValueError("native session missing")
    source.backup(dest)
PY
ln -s /run/credentials/$unit/devin "$work/data/devin/credentials.toml"
chown -hR pa-abcd-dev:pa-abcd-dev "$work"
install -m 0644 "$old/../.ssh/github-personal-assistant.hosts" "$root/github-known-hosts"
install -m 0644 deploy/abcd_terminals.py deploy/abcd_privileged_worker.py /usr/local/lib/pa-abcd/
install -d -m 0700 "$lease"
printf '%s\n' 'Defaults env_reset' 'Defaults timestamp_timeout=0' 'root ALL=(ALL:ALL) ALL' 'pa-abcd-dev ALL=(ALL:ALL) NOPASSWD: ALL' > "$lease/sudoers"
chmod 0440 "$lease/sudoers"
visudo -cf "$lease/sudoers"
# The host's sudoers is untouched. Only this unit sees the volatile policy.
drop=/run/systemd/system/$unit.d
watch=/run/systemd/system/pa-abcd-monitor.service.d
install -d -m 0755 "$drop" "$watch"
cat > "$drop/goal-lease.conf" <<UNIT
[Unit]
ConditionPathExists=$lease/sudoers
[Service]
User=pa-abcd-dev
Group=pa-abcd-dev
WorkingDirectory=$work/repo
BindReadOnlyPaths=
BindReadOnlyPaths=$lease/sudoers:/etc/sudoers
LoadCredential=devin:/var/lib/pa-brain/.local/share/devin/credentials.toml
LoadCredential=github:/var/lib/pa-brain/.ssh/personal-assistant-main
Environment=HOME=$work/home PA_PROJECT_ROOT=$work PA_NATIVE_SESSION=$native_session XDG_CONFIG_HOME=$work/config XDG_STATE_HOME=$work/state XDG_DATA_HOME=$work/data XDG_CACHE_HOME=$work/cache
Environment="GIT_SSH_COMMAND=ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o UserKnownHostsFile=$root/github-known-hosts -i %d/github"
ExecStart=
ExecStart=/usr/bin/python3 -B /usr/local/lib/pa-abcd/abcd_privileged_worker.py
ExecStopPost=+/usr/bin/rm -f $lease/sudoers
Restart=no
KillMode=control-group
UNIT
printf '[Service]\nEnvironment=PA_ISOLATED_REVIEW=1\n' > "$watch/goal-review.conf"
systemctl daemon-reload
systemctl start "$unit"
systemctl restart pa-abcd-monitor.service
