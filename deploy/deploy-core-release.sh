#!/usr/bin/env bash
# Deploy the four production core pieces from one immutable git commit.
set -euo pipefail
umask 077

usage() {
    cat >&2 <<'EOF'
usage:
  deploy/deploy-core-release.sh [--dry-run] [--no-gateway] [40-char-commit]
  deploy/deploy-core-release.sh [--dry-run] --rollback

Deploys pa-owner-agent, pa-qq-chat, pa-qq-delivery and the pa-qq hook from one
commit.  State, credentials, owner bindings and timers are not modified.
EOF
}

dry_run=0
rollback=0
no_gateway=0
target=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) dry_run=1 ;;
        --rollback) rollback=1 ;;
        --no-gateway) no_gateway=1 ;;
        -h|--help) usage; exit 0 ;;
        --) shift; break ;;
        -*)
            echo "unknown option: $1" >&2
            usage
            exit 2 ;;
        *)
            if [ -n "$target" ]; then
                echo "only one target commit may be given" >&2
                usage
                exit 2
            fi
            target=$1 ;;
    esac
    shift
done
if [ "$#" -gt 0 ]; then
    if [ -n "$target" ]; then
        echo "only one target commit may be given" >&2
        usage
        exit 2
    fi
    target=$1
    shift
    [ "$#" -eq 0 ] || { usage; exit 2; }
fi
if [ "$rollback" = 1 ] && [ -n "$target" ]; then
    echo "--rollback does not take an explicit target; pass that commit without --rollback" >&2
    exit 2
fi

state_dir=/var/lib/pa-core-release
if [ "$rollback" = 1 ]; then
    target=$(sudo -n cat "$state_dir/previous-sha" 2>/dev/null || true)
    if ! printf '%s' "$target" | grep -Eq '^[0-9a-f]{40}$'; then
        echo "no previous unified core release is recorded" >&2
        exit 2
    fi
elif [ -z "$target" ]; then
    target=$(git rev-parse HEAD)
fi
if ! printf '%s' "$target" | grep -Eq '^[0-9a-f]{40}$'; then
    echo "target must be a lowercase 40-character commit id" >&2
    exit 2
fi
if ! git cat-file -e "$target^{commit}" 2>/dev/null; then
    echo "target commit is not available locally: $target" >&2
    exit 2
fi

log() { printf '%s\n' "$*"; }
say() { printf 'deploy-core-release: %s\n' "$*"; }

tmp=$(mktemp -d /tmp/pa-core-release.XXXXXXXX)
rollback_needed=0
finished=0

dropins=(
    /etc/systemd/system/pa-owner-agent.service.d/95-public-tools-1203.conf
    /etc/systemd/system/pa-owner-agent.service.d/96-qq-subtitle-entry.conf
    /etc/systemd/system/pa-owner-agent.service.d/97-round-control-1203.conf
    /etc/systemd/system/pa-qq-chat.service.d/97-round-control-1203.conf
    /etc/systemd/system/pa-qq-chat.service.d/99-follow-release.conf
    /etc/systemd/system/pa-qq-chat.service.d/99-memory-release.conf
)
units=(
    /etc/systemd/system/pa-ops-broker.service
    /etc/systemd/system/pa-owner-agent.service
    /etc/systemd/system/pa-qq-chat.service
    /etc/systemd/system/pa-qq-delivery.service
    /etc/systemd/system/pa-owner-schedule.service
    /etc/systemd/system/pa-qq-task-remind.service
    /etc/systemd/system/pa-qq-follow-send.service
    /etc/systemd/system/pa-bilibili-caption-review.service
    /etc/systemd/system/pa-qq-history-review.service
)

backup_key() {
    printf '%s' "$1" | sed 's|^/||; s|/|__|g'
}

backup_host() {
    mkdir -p "$tmp/host-backup/units" "$tmp/host-backup/dropins"
    local unit key
    for unit in "${units[@]}"; do
        key=$(backup_key "$unit")
        if sudo -n test -f "$unit"; then
            sudo -n cp -a "$unit" "$tmp/host-backup/units/$key"
        fi
    done
    local dropin
    for dropin in "${dropins[@]}"; do
        key=$(backup_key "$dropin")
        if sudo -n test -f "$dropin"; then
            sudo -n cp -a "$dropin" "$tmp/host-backup/dropins/$key"
        fi
    done
    if sudo -n test -f /opt/personal-assistant/qq-bot.py; then
        sudo -n cp -a /opt/personal-assistant/qq-bot.py "$tmp/host-backup/qq-bot.py"
    fi
    {
        for unit in pa-ops-broker.service pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-qq.service pa-owner-schedule.service pa-qq-task-remind.service pa-qq-follow-send.service pa-bilibili-caption-review.service pa-qq-history-review.service; do
            printf '\n[%s]\n' "$unit"
            systemctl show "$unit" -p WorkingDirectory -p DropInPaths -p ActiveState -p SubState 2>/dev/null || true
        done
    } > "$tmp/host-backup/service-state.txt"
}

restore_host() {
    echo "deploy-core-release: attempting to restore the previous core unit and hook configuration" >&2
    local unit key dropin
    for unit in "${units[@]}"; do
        key=$(backup_key "$unit")
        if [ -f "$tmp/host-backup/units/$key" ]; then
            sudo -n install -m 0644 "$tmp/host-backup/units/$key" "$unit" 2>/dev/null || true
        else
            sudo -n rm -f -- "$unit" 2>/dev/null || true
        fi
    done
    for dropin in "${dropins[@]}"; do
        key=$(backup_key "$dropin")
        sudo -n rm -f -- "$dropin" 2>/dev/null || true
        if [ -f "$tmp/host-backup/dropins/$key" ]; then
            sudo -n install -D -m 0644 "$tmp/host-backup/dropins/$key" "$dropin" 2>/dev/null || true
        fi
    done
    if [ "$no_gateway" = 0 ] && [ -f "$tmp/host-backup/qq-bot.py" ]; then
        sudo -n install -m 0644 "$tmp/host-backup/qq-bot.py" /opt/personal-assistant/qq-bot.py 2>/dev/null || true
    fi
    sudo -n systemctl daemon-reload 2>/dev/null || true
    sudo -n systemctl reset-failed pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-qq.service 2>/dev/null || true
    sudo -n systemctl restart pa-ops-broker.service pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service 2>/dev/null || true
    if [ "$no_gateway" = 0 ]; then
        sudo -n systemctl restart pa-qq.service 2>/dev/null || true
    fi
}

cleanup() {
    rc=$?
    if [ "$rc" -ne 0 ] && [ "$rollback_needed" = 1 ] && [ "$dry_run" = 0 ] && [ "$finished" = 0 ]; then
        restore_host
    fi
    if [ -d "$tmp/host-backup" ]; then
        sudo -n rm -rf -- "$tmp/host-backup" 2>/dev/null || true
    fi
    rm -rf -- "$tmp" 2>/dev/null || true
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

say "target $target"
mkdir "$tmp/source" "$tmp/test-home" "$tmp/test-state" "$tmp/test-tmp"
paths=$(git show "$target:deploy/stage-files.txt")
# The manifest validator rechecks these names.  They are deliberately simple
# allowlisted paths, so word splitting is safe and lets git verify every pathspec.
# shellcheck disable=SC2086
git archive --format=tar "$target" -- $paths | tar -xf - -C "$tmp/source"
python3 "$tmp/source/deploy/check_stage_manifest.py" --root "$tmp/source"
for required in \
    assistant_cli/agent_runtime.py \
    assistant_cli/qq_chat.py \
    assistant_cli/qq_delivery.py \
    assistant_cli/qq_memory.py \
    deploy/prepare_qq_entry.py \
    deploy/systemd/pa-ops-broker.service \
    deploy/systemd/pa-owner-agent.service \
    deploy/systemd/pa-qq-chat.service \
    deploy/systemd/pa-qq-delivery.service \
    deploy/systemd/pa-owner-schedule.service \
    deploy/systemd/pa-qq-task-remind.service \
    deploy/systemd/pa-qq-follow-send.service \
    deploy/systemd/pa-bilibili-caption-review.service \
    deploy/systemd/pa-bilibili-caption-review.timer \
    deploy/systemd/pa-qq-history-review.service \
    agent/assistant.md \
    agent/brain.toml; do
    test -f "$tmp/source/$required"
done

say "running the full unittest suite in the immutable source export"
(
    cd "$tmp/source"
    env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
        HOME="$tmp/test-home" XDG_STATE_HOME="$tmp/test-state" TMPDIR="$tmp/test-tmp" \
        PYTHONDONTWRITEBYTECODE=1 timeout 300 python3 -m unittest discover -s tests -q
)

for account in pa-owner-agent pa-qq pa-brain; do
    getent passwd "$account" >/dev/null
done
test -x /opt/personal-assistant/qq-venv/bin/python
test -f /opt/personal-assistant/qq-bot.py
vendor_bin=$(sudo -n -u pa-brain readlink -f /var/lib/pa-brain/.local/bin/devin)
case "$vendor_bin" in
    /var/lib/pa-brain/.local/share/devin/cli/_versions/*/bin/devin) ;;
    *) echo "unexpected Devin CLI vendor path" >&2; exit 2 ;;
esac
vendor=${vendor_bin%/bin/devin}
sudo -n -u pa-brain test -d "$vendor/bin"
sudo -n -u pa-brain test -x "$vendor/bin/devin"
release=/opt/pa-core-releases/$target
entry=/opt/personal-assistant/qq-bot.py
ledger=/var/lib/pa-qq-delivery/ledger.sqlite
stray='/var/lib/pa-qq-delivery/ledger.sqlite?mode=ro'

mkdir "$tmp/rendered"
sed -e "s|@CODE@|$release|g" -e "s|@VENDOR@|$vendor|g" \
    "$tmp/source/deploy/systemd/pa-owner-agent.service" > "$tmp/rendered/pa-owner-agent.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-qq-chat.service" > "$tmp/rendered/pa-qq-chat.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-qq-delivery.service" > "$tmp/rendered/pa-qq-delivery.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-ops-broker.service" > "$tmp/rendered/pa-ops-broker.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-owner-schedule.service" > "$tmp/rendered/pa-owner-schedule.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-qq-task-remind.service" > "$tmp/rendered/pa-qq-task-remind.service"
sed -e "s|@RELEASE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-qq-follow-send.service" > "$tmp/rendered/pa-qq-follow-send.service"
sed -e "s|@CODE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-bilibili-caption-review.service" > "$tmp/rendered/pa-bilibili-caption-review.service"
sed -e "s|@CODE@|$release|g" \
    "$tmp/source/deploy/systemd/pa-qq-history-review.service" > "$tmp/rendered/pa-qq-history-review.service"
sudo -n systemd-analyze verify \
    "$tmp/rendered/pa-ops-broker.service" \
    "$tmp/rendered/pa-owner-agent.service" \
    "$tmp/rendered/pa-qq-chat.service" \
    "$tmp/rendered/pa-qq-delivery.service" \
    "$tmp/rendered/pa-owner-schedule.service" \
    "$tmp/rendered/pa-qq-task-remind.service" \
    "$tmp/rendered/pa-qq-follow-send.service" \
    "$tmp/rendered/pa-bilibili-caption-review.service" \
    "$tmp/rendered/pa-qq-history-review.service"
python3 "$tmp/source/deploy/prepare_qq_entry.py" "$entry" "$release" "$tmp/entry.py" \
    --chat --images --profile --fast-ack

if sudo -n test -e "$stray"; then
    if ! sudo -n test -f "$stray" || sudo -n test -s "$stray"; then
        echo "refusing to remove non-empty or non-regular stray ledger path" >&2
        exit 2
    fi
fi

# Wait for queued or running owner turns to finish before switching the process.
# Only the count is inspected; private message content is never read here.
busy=1
for _ in $(seq 1 120); do
    busy=$(sudo -n /usr/bin/python3 -B - /var/lib/pa-owner-agent/turns.sqlite <<'PY' 2>/dev/null || printf 1
import sqlite3, sys
try:
    db = sqlite3.connect(sys.argv[1], timeout=1)
    print(db.execute("SELECT count(*) FROM turn WHERE state IN ('queued','working','classifying','classifying-hold')").fetchone()[0])
    db.close()
except Exception:
    print(0)
PY
)
    [ "$busy" = 0 ] && break
    sleep 1
done
if [ "$busy" != 0 ]; then
    echo "owner agent still has active turns; not switching core release" >&2
    exit 1
fi

if [ "$dry_run" = 1 ]; then
    cat <<EOF
deploy-core-release: dry run validation passed for $target
would install immutable source at $release
would update units:
  pa-ops-broker.service      WorkingDirectory=$release
  pa-owner-agent.service     WorkingDirectory=$release
  pa-qq-chat.service         WorkingDirectory=$release
  pa-qq-delivery.service     WorkingDirectory=$release
  pa-owner-schedule.service  WorkingDirectory=$release
  pa-qq-task-remind.service  WorkingDirectory=$release
  pa-qq-follow-send.service          WorkingDirectory=$release
  pa-bilibili-caption-review.service  WorkingDirectory=$release
  pa-qq-history-review.service        WorkingDirectory=$release
would rewrite the owner hook in /opt/personal-assistant/qq-bot.py for two-stage fast-ack delivery
would remove temporary drop-ins:
$(printf '  %s\n' "${dropins[@]}")
would remove the zero-byte stray ledger path if present and reset the stale failed fixture unit
would not modify /var/lib/pa-* databases, credentials, owner bindings, or timers
EOF
    exit 0
fi

sudo -n true
backup_host
rollback_needed=1

say "stopping core services briefly for an atomic cutover"
if [ "$no_gateway" = 0 ]; then
    sudo -n systemctl stop pa-qq.service
fi
sudo -n systemctl stop pa-qq-chat.service pa-qq-delivery.service pa-owner-agent.service pa-ops-broker.service 2>/dev/null || true

say "installing immutable source release"
if sudo -n test -d "$release"; then
    sudo -n test -f "$release/deploy/stage-files.txt"
    sudo -n test -f "$release/assistant_cli/agent_runtime.py"
    sudo -n test -f "$release/agent/assistant.md"
else
    sudo -n install -d -m 0755 /opt/pa-core-releases
    sudo -n mv -T "$tmp/source" "$release"
    sudo -n chown -R root:root "$release"
fi
sudo -n chmod -R u=rwX,go=rX "$release"
sudo -n -u pa-owner-agent test -r "$release/assistant_cli/agent_runtime.py"
sudo -n -u pa-brain test -r "$release/assistant_cli/qq_chat.py"
sudo -n -u pa-qq test -r "$release/assistant_cli/qq_delivery.py"

say "installing unified unit files"
sudo -n install -m 0644 "$tmp/rendered/pa-owner-agent.service" /etc/systemd/system/pa-owner-agent.service
sudo -n install -m 0644 "$tmp/rendered/pa-qq-chat.service" /etc/systemd/system/pa-qq-chat.service
sudo -n install -m 0644 "$tmp/rendered/pa-qq-delivery.service" /etc/systemd/system/pa-qq-delivery.service
sudo -n install -m 0644 "$tmp/rendered/pa-ops-broker.service" /etc/systemd/system/pa-ops-broker.service
sudo -n install -m 0644 "$tmp/rendered/pa-owner-schedule.service" /etc/systemd/system/pa-owner-schedule.service
sudo -n install -m 0644 "$tmp/rendered/pa-qq-task-remind.service" /etc/systemd/system/pa-qq-task-remind.service
sudo -n install -m 0644 "$tmp/rendered/pa-qq-follow-send.service" /etc/systemd/system/pa-qq-follow-send.service
sudo -n install -m 0644 "$tmp/rendered/pa-bilibili-caption-review.service" /etc/systemd/system/pa-bilibili-caption-review.service
sudo -n install -m 0644 "$tmp/rendered/pa-qq-history-review.service" /etc/systemd/system/pa-qq-history-review.service

say "removing superseded single-file release drop-ins"
for dropin in "${dropins[@]}"; do
    sudo -n rm -f -- "$dropin"
done

say "preserving state permissions and removing only the known zero-byte stray path"
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-delivery
if ! sudo -n test -e "$ledger"; then
    sudo -n -u pa-qq sh -c 'umask 0007; set -C; : > "$1"' sh "$ledger"
fi
if sudo -n test -e "$stray"; then
    sudo -n rm -f -- "$stray"
fi
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-memory
for store in assistant.sqlite assistant.sqlite-wal assistant.sqlite-shm profile.sqlite3 profile.sqlite3-wal profile.sqlite3-shm; do
    if sudo -n test -e "/var/lib/pa-qq-memory/$store"; then
        sudo -n chown pa-qq:pa-qq "/var/lib/pa-qq-memory/$store"
        sudo -n chmod 0660 "/var/lib/pa-qq-memory/$store"
    fi
done

sudo -n systemctl reset-failed pa-history-fixture-b5a8cbfbc3b7.service >/dev/null 2>&1 || true

sudo -n systemctl daemon-reload
sudo -n systemctl reset-failed pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-qq.service >/dev/null 2>&1 || true
sudo -n systemctl reset-failed pa-ops-broker.service pa-owner-schedule.service pa-qq-task-remind.service pa-qq-follow-send.service >/dev/null 2>&1 || true
sudo -n systemctl enable pa-ops-broker.service pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service >/dev/null

say "starting ops broker"
sudo -n systemctl start pa-ops-broker.service
broker_ready=0
for _ in $(seq 1 15); do
    if sudo -n -u pa-qq test -S /run/pa-ops-broker/ops.sock; then
        broker_ready=1
        break
    fi
    sleep 1
done
[ "$broker_ready" = 1 ]

say "starting owner agent"
sudo -n systemctl start pa-owner-agent.service
owner_ready=0
for _ in $(seq 1 30); do
    owner_pid=$(systemctl show pa-owner-agent.service -p MainPID --value)
    if sudo -n -u pa-qq test -S /run/pa-owner-agent/agent.sock \
        && [ -n "$owner_pid" ] && [ "$owner_pid" != 0 ] \
        && sudo -n nsenter -t "$owner_pid" -m test -x /run/pa-owner-agent/vendor/bin/devin; then
        owner_ready=1
        break
    fi
    sleep 1
done
[ "$owner_ready" = 1 ]

say "starting QQ chat broker"
sudo -n systemctl start pa-qq-chat.service
chat_ready=0
for _ in $(seq 1 30); do
    if sudo -n -u pa-qq test -S /run/pa-qq-chat/chat.sock \
        && sudo -n -u pa-qq test -S /run/pa-ops-broker/ops.sock; then
        chat_ready=1
        break
    fi
    sleep 1
done
[ "$chat_ready" = 1 ]

say "starting QQ delivery transport"
sudo -n systemctl start pa-qq-delivery.service
systemctl is-active --quiet pa-qq-delivery.service

if [ "$no_gateway" = 0 ]; then
    say "installing QQ hook from the same commit"
    sudo -n install -o root -g root -m 0644 "$tmp/entry.py" "$release/entry.next"
    sudo -n mv -T -- "$release/entry.next" "$entry"
    sudo -n systemctl restart pa-qq.service
    invocation=$(systemctl show pa-qq.service -p InvocationID --value)
    connected=0
    for _ in $(seq 1 30); do
        if systemctl is-active --quiet pa-qq.service \
            && sudo -n journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -o cat --no-pager 2>/dev/null \
                | grep -Fxq 'QQ gateway connected'; then
            connected=1
            break
        fi
        sleep 1
    done
    [ "$connected" = 1 ]
else
    say "skipping QQ gateway hook/restart (--no-gateway)"
fi

say "verifying unified production shape"
for unit in pa-ops-broker.service pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-qq.service; do
    systemctl is-active --quiet "$unit"
done
for unit in pa-ops-broker.service pa-owner-agent.service pa-qq-chat.service pa-qq-delivery.service pa-owner-schedule.service pa-qq-task-remind.service pa-qq-follow-send.service pa-bilibili-caption-review.service pa-qq-history-review.service; do
    actual=$(systemctl show "$unit" -p WorkingDirectory --value)
    [ "$actual" = "$release" ]
done
owner_drops=$(systemctl show pa-owner-agent.service -p DropInPaths --value)
chat_drops=$(systemctl show pa-qq-chat.service -p DropInPaths --value)
for forbidden in 95-public-tools-1203.conf 96-qq-subtitle-entry.conf 97-round-control-1203.conf \
    99-follow-release.conf 99-memory-release.conf; do
    case " $owner_drops $chat_drops " in
        *"$forbidden"*) echo "temporary drop-in still active: $forbidden" >&2; exit 1 ;;
    esac
done
sudo -n -u pa-qq test -S /run/pa-owner-agent/agent.sock
sudo -n -u pa-qq test -S /run/pa-qq-chat/chat.sock
if sudo -n test -e "$stray"; then
    echo "stray ledger path still exists" >&2
    exit 1
fi

say "recording unified release rollback metadata"
sudo -n install -d -m 0700 "$state_dir"
old_current=$(sudo -n cat "$state_dir/current-sha" 2>/dev/null || true)
if printf '%s' "$old_current" | grep -Eq '^[0-9a-f]{40}$' && [ "$old_current" != "$target" ]; then
    printf '%s\n' "$old_current" > "$tmp/previous-sha"
    sudo -n install -m 0600 "$tmp/previous-sha" "$state_dir/previous-sha"
fi
printf '%s\n' "$target" > "$tmp/current-sha"
sudo -n install -m 0600 "$tmp/current-sha" "$state_dir/current-sha"

finished=1
rollback_needed=0
say "core release $target active; owner/chat sockets and QQ gateway are healthy"
