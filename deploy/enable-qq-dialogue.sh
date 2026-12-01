#!/bin/sh
# Run from a verified source bundle, after the owner-dialogue oneshot has passed.
set -eu
umask 077
revision=$1
shift
case "$revision" in *[!a-f0-9]*|'') exit 2 ;; esac
test "${#revision}" -eq 40
base=/opt/personal-assistant
entry=$base/qq-bot.py
release=$base/qq-dialogue-$revision
service=pa-qq.service
test -f "$entry" && test ! -L "$entry"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
before=$(sha256sum "$entry" | cut -d' ' -f1)
backup=$base/qq-bot.before-$before.py
python3 -B deploy/prepare_qq_entry.py "$entry" "$release" "$tmp/entry.py" "$@"
sudo -n install -d -o root -g root -m 0755 "$release" "$release/assistant_cli"
sudo -n install -o root -g root -m 0644 assistant_cli/*.py "$release/assistant_cli/"
case " $* " in *" --profile "*)
    sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-memory
    (cd / && sudo -n -u pa-qq env PYTHONPATH="$release" /usr/bin/python3 -B -c 'from assistant_cli.__main__ import connect; connect("/var/lib/pa-qq-memory/profile.sqlite3").close()')
    sudo -n chmod 0660 /var/lib/pa-qq-memory/profile.sqlite3 ;;
esac
# Load the actual release under the same Unix account without touching live state.
(cd / && sudo -n -u pa-qq env PYTHONPATH="$release" /usr/bin/python3 -B -c 'from assistant_cli.qq_memory import MemoryReplies')
test "$(sha256sum "$entry" | cut -d' ' -f1)" = "$before"
if cmp -s "$entry" "$tmp/entry.py"; then
    systemctl is-active --quiet "$service"
    echo "QQ dialogue hook already active."
    exit 0
fi
sudo -n install -o root -g root -m 0600 "$entry" "$backup"
sudo -n install -o root -g root -m 0644 "$tmp/entry.py" "$release/entry.next"
sudo -n mv -T -- "$release/entry.next" "$entry"
if sudo -n systemctl restart "$service"; then
    invocation=$(systemctl show "$service" -p InvocationID --value)
    for _ in $(seq 1 30); do
        if systemctl is-active --quiet "$service" && sudo -n journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -o cat --no-pager |
            grep -Fxq 'QQ gateway connected'; then
            printf 'QQ dialogue release %s active; fresh gateway connection confirmed.\n' "$revision"
            exit 0
        fi
        sleep 1
    done
fi
sudo -n install -o root -g root -m 0644 "$backup" "$release/entry.rollback"
sudo -n mv -T -- "$release/entry.rollback" "$entry"
sudo -n systemctl restart "$service"
echo 'QQ gateway check failed; previous entry restored.' >&2
exit 1
