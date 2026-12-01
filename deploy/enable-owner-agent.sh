#!/bin/sh
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
code=/opt/pa-owner-agent/$revision
unit=/etc/systemd/system/pa-owner-agent.service
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
if [ -e "$unit" ]; then grep -Fxq '# Managed by personal-assistant owner agent' "$unit"; fi
binary=$(sudo -n -u pa-brain readlink -f /var/lib/pa-brain/.local/bin/devin)
case "$binary" in /var/lib/pa-brain/.local/share/devin/cli/_versions/*/bin/devin) ;; *) exit 2 ;; esac
vendor=${binary%/bin/devin}
sudo -n install -d -m 0755 "$code/agent" "$code/assistant_cli"
sudo -n install -m 0644 assistant_cli/*.py "$code/assistant_cli/"
sudo -n install -m 0644 agent/assistant.md agent/brain.toml "$code/agent/"
sed -e "s|@CODE@|$code|g" -e "s|@VENDOR@|$vendor|g" deploy/systemd/pa-owner-agent.service > "$tmp/unit"
sudo -n install -m 0644 "$tmp/unit" "$unit"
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
sh deploy/enable-qq-chat.sh "$revision" model-only
