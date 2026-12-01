#!/bin/sh
set -eu
umask 077
revision=$1
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
release=/opt/personal-assistant/qq-dialogue-$revision
unit=/etc/systemd/system/pa-qq-chat.service
tmp=$(mktemp -d)
changed=no
enabled=no
active=no
finish() {
    if [ "$changed" = yes ]; then
        if [ "$enabled" = no ]; then sudo -n systemctl disable pa-qq-chat.service; fi
        sudo -n systemctl stop pa-qq-chat.service
        if [ -f "$tmp/previous" ]; then
            sudo -n install -m 0644 "$tmp/previous" "$unit"
        else
            sudo -n rm -f -- "$unit"
        fi
        sudo -n systemctl daemon-reload
        if [ "$active" = yes ]; then sudo -n systemctl start pa-qq-chat.service; fi
    fi
    rm -rf -- "$tmp"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM
if [ -e "$unit" ]; then
    grep -Fxq '# Managed by personal-assistant QQ chat' "$unit"
    cp "$unit" "$tmp/previous"
elif systemctl cat pa-qq-chat.service >/dev/null 2>&1; then
    exit 2
fi
systemctl is-active --quiet pa-qq-chat.service && active=yes
systemctl is-enabled --quiet pa-qq-chat.service 2>/dev/null && enabled=yes
if [ "${2:-}" = model-only ]; then test "$active" = yes; fi
sudo -n install -d -m 0755 "$release" "$release/assistant_cli" "$release/deploy"
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-memory
for store in assistant.sqlite assistant.sqlite-wal assistant.sqlite-shm profile.sqlite3 profile.sqlite3-wal profile.sqlite3-shm; do
    if sudo -n test -e "/var/lib/pa-qq-memory/$store"; then
        sudo -n chown pa-qq:pa-qq "/var/lib/pa-qq-memory/$store"
        sudo -n chmod 0660 "/var/lib/pa-qq-memory/$store"
    fi
done
sudo -n install -m 0644 assistant_cli/*.py "$release/assistant_cli/"
sudo -n install -m 0644 deploy/qq_chat_probe.py deploy/qq_digest.py deploy/qq_follow_send.py "$release/deploy/"
sed "s|@RELEASE@|$release|g" deploy/systemd/pa-qq-chat.service > "$tmp/unit"
changed=yes
sudo -n install -m 0644 "$tmp/unit" "$unit"
sudo -n systemctl daemon-reload
sudo -n systemctl restart pa-qq-chat.service
for _ in $(seq 1 15); do
    sudo -n -u pa-qq test -S /run/pa-qq-chat/chat.sock && break
    sleep 1
done
if [ "${2:-}" = model-only ]; then
    sudo -n -u pa-qq test -S /run/pa-qq-chat/chat.sock
    systemctl is-active --quiet pa-qq-chat.service
    changed=no
    printf 'QQ model service active on %s; socket ready.\n' "$revision"
    exit 0
fi
(cd "$release" && sudo -n -u pa-qq /usr/bin/python3 -B -m deploy.qq_chat_probe)
sudo -n systemctl enable pa-qq-chat.service
sh deploy/enable-qq-dialogue.sh "$revision" --chat --profile
changed=no
