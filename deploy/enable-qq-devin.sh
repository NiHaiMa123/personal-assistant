#!/bin/sh
# Install the owner-only persistent Devin control service and route the existing QQ hook to it.
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
base=/opt/personal-assistant
release=$base/qq-dialogue-$revision
unit=/etc/systemd/system/pa-qq-devin.service
state=/var/lib/pa-devin
workspace=$state/workspace
credential=$state/devin-cli/data/devin/credentials.toml
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

test -x /var/lib/pa-brain/.local/bin/devin
getent group pa-qq >/dev/null
if ! id pa-devin >/dev/null 2>&1; then
    sudo -n useradd --system --home "$state" --shell /usr/sbin/nologin --gid pa-qq pa-devin
fi
sudo -n install -d -o pa-devin -g pa-qq -m 0700 "$state" "$workspace"
sudo -n install -d -o root -g root -m 0755 "$release" "$release/assistant_cli" "$release/deploy" "$release/tests"
sudo -n install -o root -g root -m 0644 assistant_cli/*.py "$release/assistant_cli/"
sudo -n install -o root -g root -m 0644 deploy/devin_session_oneshot.py "$release/deploy/"
sudo -n install -o root -g root -m 0644 tests/test_dev_session.py "$release/tests/"
(cd / && sudo -n -u pa-devin env PYTHONPATH="$release" /usr/bin/python3 -B -c 'from assistant_cli.dev_session import DevController')
(cd "$release" && sudo -n -u pa-devin env PYTHONPATH="$release" HOME="$state" /usr/bin/python3 -B -m deploy.devin_session_oneshot)

if [ ! -f "$credential" ]; then
    echo 'pa-qq-devin service files verified, but the dedicated Devin CLI credential is missing; not changing the QQ hook.' >&2
    echo 'expected credential path (content is never printed): /var/lib/pa-devin/devin-cli/data/devin/credentials.toml' >&2
    exit 3
fi
if ! find "$workspace" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    echo 'development workspace is empty; provision the fixed independent Git checkout before enabling QQ control.' >&2
    exit 3
fi

sed "s|@RELEASE@|$release|g" deploy/systemd/pa-qq-devin.service > "$tmp/unit"
if [ -e "$unit" ]; then
    grep -Fxq '# Managed by personal-assistant QQ Devin control' "$unit"
elif systemctl cat pa-qq-devin.service >/dev/null 2>&1; then
    exit 2
fi
sudo -n systemd-analyze verify "$tmp/unit"
sudo -n install -m 0644 "$tmp/unit" "$unit"
sudo -n systemctl daemon-reload
sudo -n systemctl restart pa-qq-devin.service
for _ in $(seq 1 15); do
    sudo -n -u pa-qq test -S /run/pa-qq-devin/dev.sock && break
    sleep 1
done
sudo -n -u pa-qq test -S /run/pa-qq-devin/dev.sock
systemctl is-active --quiet pa-qq-devin.service
sudo -n systemctl enable pa-qq-devin.service
sh deploy/enable-qq-dialogue.sh "$revision" --chat --dev
printf 'QQ Devin control release %s active; socket and gateway verified.\n' "$revision"
