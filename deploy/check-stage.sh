#!/bin/sh
# Run from a checkout or source bundle on a Linux host with a user systemd manager.
set -eu
umask 077
src=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$src"
systemd-analyze verify deploy/systemd/pa-task-review.service deploy/systemd/pa-task-review.timer \
    deploy/systemd/pa-public-brief.service deploy/systemd/pa-public-brief.timer \
    deploy/systemd/pa-knowledge-review.service deploy/systemd/pa-knowledge-review.timer
work=$(mktemp -d /tmp/pa-drill.XXXXXXXX)
unit=pa-drill-${work##*.}
timer_created=no
cleanup() {
    if [ "$timer_created" = yes ]; then
        systemctl --user stop "$unit.timer" >/dev/null 2>&1 || :
        systemctl --user stop "$unit.service" >/dev/null 2>&1 || :
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/home" "$work/state" "$work/tmp"
isolated() {
    env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME="$work/home" XDG_STATE_HOME="$work/state" \
        TMPDIR="$work/tmp" PYTHONDONTWRITEBYTECODE=1 "$@"
}
isolated python3 -m unittest discover -s tests -q
isolated python3 -m deploy.dialogue_samples > "$work/form-one"
isolated python3 -m deploy.dialogue_samples --reverse > "$work/form-two"
isolated python3 - "$work/form-one" "$work/form-two" <<'PY'
from pathlib import Path
import sys
first, second = [Path(p).read_text().splitlines() for p in sys.argv[1:]]
assert len(first) == len(second)
for left, right in zip(first, second):
    if left.startswith(("A  ", "B  ")):
        continue
    assert left == right
for prefix, other in (("A  ", "B  "), ("B  ", "A  ")):
    left = [s[3:] for s in first if s.startswith(prefix)]
    right = [s[3:] for s in second if s.startswith(other)]
    assert len(left) == 3 and left == right
print("dialogue samples passed: 3 factual pairs, both presentation orders; human rating separate")
PY
isolated sh deploy/check-encrypted-restore.sh
isolated python3 - <<'PY'
from contextlib import closing
import time
from assistant_cli.__main__ import connect, state_path
from assistant_cli.tasks import claim, init, set_task, sweep

now = int(time.time())
with closing(connect(state_path())) as db:
    init(db)
    for key, end in (("unknown", now + 120), ("due", now + 120), ("expired", now - 1)):
        set_task(db, task_id=key, title="Fictional check", due=end, opens=now - 10,
                 closes=end, evidence="reported", source="fixture", now=now - 15, expected=0)
        if key == "unknown":
            sweep(db, now)
            assert claim(db, key, 1, now)
    assert dict(db.execute("SELECT task_id, state FROM task_reminder")) == {"unknown": "unknown"}
PY

# Accelerated wakeups exercise the real user timer manager without installing a unit.
systemd-run --user --quiet --collect --unit="$unit" --on-active=1s --on-unit-active=2s \
    --timer-property=AccuracySec=100ms --working-directory="$src" \
    --property="StandardOutput=append:$work/counts" --property=NoNewPrivileges=yes \
    /usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME="$work/home" \
    XDG_STATE_HOME="$work/state" PYTHONDONTWRITEBYTECODE=1 \
    /usr/bin/python3 -m assistant_cli.review_preview
timer_created=yes
tries=0
until [ -f "$work/counts" ] && [ "$(wc -l < "$work/counts")" -ge 2 ]; do
    tries=$((tries + 1))
    if [ "$tries" -gt 30 ]; then echo 'Timed previews did not finish' >&2; exit 1; fi
    sleep 1
done
systemctl --user stop "$unit.timer"
isolated python3 - "$work/counts" <<'PY'
from contextlib import closing
import json
from pathlib import Path
import sys
from assistant_cli.__main__ import connect, state_path

counts = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
assert len(counts) >= 2
assert all(row == {"eligible": 1, "unknown": 1, "recovery_hold": False} for row in counts)
with closing(connect(state_path())) as db:
    states = dict(db.execute("SELECT task_id, state FROM task_reminder"))
    assert states == {"due": "preview", "unknown": "unknown"}
print(f"timer drill passed: {len(counts)} wakes, 1 preview, 1 unresolved reservation")
PY
