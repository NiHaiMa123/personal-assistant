#!/bin/sh
# Install one new immutable checkpoint code layout.  This script is an operator
# tool only; it never overwrites an existing versioned directory.
set -eu
if [ "$#" -ne 2 ]; then
    echo "usage: install-checkpoint-code.sh SOURCE_REPO VERSIONED_OUTPUT_DIR" >&2
    exit 2
fi
src=$1
out=$2
[ "$(id -u)" -eq 0 ] || { echo "must run as root so the launcher and modules are root-owned" >&2; exit 1; }
version=${out#/opt/pa-goal-checkpoint/}
case "$version" in
    ''|*[!0-9a-f]*) echo "output must name a full hex revision under /opt/pa-goal-checkpoint" >&2; exit 2 ;;
esac
[ "${#version}" -eq 40 ] && [ "$out" = "/opt/pa-goal-checkpoint/$version" ] || exit 2
[ ! -e "$out" ] && [ ! -L "$out" ] || { echo "versioned output already exists; refusing to overwrite" >&2; exit 1; }
src=$(/usr/bin/realpath -e -- "$src")
# Scripts run as root only from a reviewed, root-staged, non-writable tree.
# The caller must invoke this installer from that same trusted tree.
if ! /usr/bin/python3 -I -B - "$src" <<'PY_CHECK'
import os
from pathlib import Path
import stat
import sys

root = Path(sys.argv[1])
dirs = (root, *root.parents, root / "deploy", root / "assistant_cli", Path("/opt"))
target = Path("/opt/pa-goal-checkpoint")
if os.path.lexists(target):
    dirs += (target,)
names = (
    "deploy/build_checkpoint_code.py", "deploy/checkpoint_launcher.py",
    "deploy/project_goal_watch.py", "assistant_cli/__init__.py",
    "assistant_cli/checkpoint_exec.py", "assistant_cli/goal_checkpoint.py",
    "assistant_cli/project_control.py", "assistant_cli/project_requests.py",
)
try:
    for path, kind in [(p, stat.S_ISDIR) for p in dirs] + [(root / n, stat.S_ISREG) for n in names]:
        info = path.lstat()
        if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError
except (OSError, ValueError):
    raise SystemExit(1)
PY_CHECK
then
    echo "use an independently reviewed root-owned source tree, not a development checkout" >&2
    exit 1
fi
tmp=$(/usr/bin/mktemp -d /tmp/pa-checkpoint-code.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT HUP INT TERM
/usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -B "$src/deploy/build_checkpoint_code.py" --source "$src" --require-root-owner "$tmp/code"
install -d -m 0755 /opt/pa-goal-checkpoint
mkdir -m 0755 -- "$out"
cp -a -- "$tmp/code/." "$out/"
chown -R root:root -- "$out"
find "$out" -type d -exec chmod 0755 -- {} +
find "$out" -type f -exec chmod 0444 -- {} +
/usr/bin/python3 -I -B "$out/checkpoint_launcher.py" checkpoint --help >/dev/null
rm -rf -- "$tmp"
trap - EXIT HUP INT TERM
printf 'installed root-owned checkpoint code layout at %s\n' "$out"
