#!/bin/sh
# Install the owner agent under a fixed system account, migrating dynamic-user state without reading it into the repo.
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
code=/opt/pa-owner-agent/$revision
unit=/etc/systemd/system/pa-owner-agent.service
state=/var/lib/pa-owner-agent
stamp=$(date +%Y%m%d%H%M%S)
migration=/var/lib/pa-owner-agent-migration/$stamp
tmp=$(mktemp -d)
changed=no
finish() {
    if [ "$changed" = yes ]; then
        sudo -n systemctl stop pa-owner-agent.service || true
        if sudo -n test -L "$migration/dynamic-state-link"; then
            if sudo -n test -d "$state"; then sudo -n mv -T "$state" "$migration/failed-fixed-state"; fi
            sudo -n mv -T "$migration/dynamic-state-link" "$state"
        fi
        if [ "${created_user:-no}" = yes ]; then sudo -n userdel pa-owner-agent; fi
        if [ -f "$tmp/previous-unit" ]; then sudo -n install -m 0644 "$tmp/previous-unit" "$unit" 2>/dev/null || true; fi
        sudo -n systemctl daemon-reload 2>/dev/null || true
        sudo -n systemctl start pa-owner-agent.service 2>/dev/null || true
    fi
    rm -rf -- "$tmp"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM
# Fail before touching the service when this host has not delegated the required operations.
sudo -n true
if [ -e "$unit" ]; then
    grep -Fxq '# Managed by personal-assistant owner agent' "$unit"
    sudo -n cp "$unit" "$tmp/previous-unit"
fi
# Let already queued or running turns finish.  Only a count is inspected; message content never leaves the host database.
for _ in $(seq 1 120); do
    busy=$(sudo -n /usr/bin/python3 -B - "$state/turns.sqlite" <<'PY' 2>/dev/null || printf 0
import sqlite3,sys
try:
    db=sqlite3.connect(sys.argv[1],timeout=1)
    print(db.execute("SELECT count(*) FROM turn WHERE state IN ('queued','working','classifying','classifying-hold')").fetchone()[0])
    db.close()
except Exception:
    print(0)
PY
)
    [ "$busy" = 0 ] && break
    sleep 1
done
busy=$(sudo -n /usr/bin/python3 -B - "$state/turns.sqlite" <<'PY' 2>/dev/null || printf 1
import sqlite3,sys
try:
    db=sqlite3.connect(sys.argv[1],timeout=1)
    print(db.execute("SELECT count(*) FROM turn WHERE state IN ('queued','working','classifying','classifying-hold')").fetchone()[0])
    db.close()
except Exception:
    print(1)
PY
)
[ "$busy" = 0 ]
fixed=$(systemctl show pa-owner-agent.service -p DynamicUser --value)
if [ "$fixed" = no ] && [ -d "$state" ] && [ ! -L "$state" ] && getent passwd pa-owner-agent >/dev/null; then
    migration='existing fixed account'
else
sudo -n systemctl stop pa-owner-agent.service
changed=yes
# Wait for systemd to release the dynamic identity before creating the fixed account.
for _ in $(seq 1 20); do
    getent passwd pa-owner-agent >/dev/null || break
    sudo -n test ! -d /run/systemd/dynamic-uid 2>/dev/null || sleep 1
done
if ! getent passwd pa-owner-agent >/dev/null; then
    sudo -n useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin pa-owner-agent
    created_user=yes
fi
sudo -n install -d -m 0700 "$migration"
{
    printf 'unit=\n'; systemctl cat pa-owner-agent.service 2>/dev/null || true
    printf '\nstate_link='; readlink "$state" 2>/dev/null || printf 'not-a-link'
    printf '\nstate_stat='; stat -c '%U:%G %a %F' "$state" 2>/dev/null || true
    printf '\n'
} | sudo -n tee "$migration/manifest" >/dev/null
if [ -e "$state" ] || [ -L "$state" ]; then
    sudo -n cp -a "$state" "$migration/state-backup" 2>/dev/null || sudo -n cp -a "$state/" "$migration/state-backup"
fi
real=$(sudo -n readlink -f "$state")
case "$real" in
    /var/lib/private/pa-owner-agent)
        sudo -n install -d -m 0700 "$migration/fixed-state"
        sudo -n cp -a "$real/." "$migration/fixed-state/"
        sudo -n mv -T "$state" "$migration/dynamic-state-link"
        sudo -n mv -T "$migration/fixed-state" "$state"
        ;;
esac
sudo -n install -d -o pa-owner-agent -g pa-owner-agent -m 0700 "$state"
sudo -n chown -R pa-owner-agent:pa-owner-agent "$state"
fi
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-delivery
ledger=/var/lib/pa-qq-delivery/ledger.sqlite
if ! sudo -n test -e "$ledger"; then
    sudo -n -u pa-qq sh -c 'umask 0007; set -C; : > "$1"' sh "$ledger"
fi
binary=$(sudo -n -u pa-brain readlink -f /var/lib/pa-brain/.local/bin/devin)
case "$binary" in /var/lib/pa-brain/.local/share/devin/cli/_versions/*/bin/devin) ;; *) exit 2 ;; esac
vendor=${binary%/bin/devin}
sudo -n install -d -m 0755 "$code/agent" "$code/assistant_cli"
sudo -n install -m 0644 assistant_cli/*.py "$code/assistant_cli/"
sudo -n install -m 0644 agent/assistant.md agent/brain.toml "$code/agent/"
sed -e "s|@CODE@|$code|g" -e "s|@VENDOR@|$vendor|g" deploy/systemd/pa-owner-agent.service > "$tmp/pa-owner-agent.service"
sudo -n systemd-analyze verify "$tmp/pa-owner-agent.service"
changed=yes
sudo -n install -m 0644 "$tmp/pa-owner-agent.service" "$unit"
sudo -n systemctl daemon-reload
sudo -n systemctl restart pa-owner-agent.service
for _ in $(seq 1 15); do
    sudo -n -u pa-qq test -S /run/pa-owner-agent/agent.sock && break
    sleep 1
done
sudo -n -u pa-qq test -S /run/pa-owner-agent/agent.sock
sudo -n systemctl enable pa-owner-agent.service
printf '[Service]\nEnvironment=PA_OWNER_AGENT_SOCKET=/run/pa-owner-agent/agent.sock\n' > "$tmp/agent.conf"
dir=/etc/systemd/system/pa-qq-chat.service.d
sudo -n install -d -m 0755 "$dir"
sudo -n install -m 0644 "$tmp/agent.conf" "$dir/owner-agent.conf"
sudo -n systemctl daemon-reload
changed=no
sh deploy/enable-qq-chat.sh "$revision" model-only
sh deploy/enable-qq-dialogue.sh "$revision" --chat --images --profile
printf 'Owner agent active as fixed account pa-owner-agent; migration record %s.\n' "$migration"
