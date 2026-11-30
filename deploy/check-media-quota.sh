#!/bin/sh
# Linux staging probe. Runs only the embedded synthetic writers, with no media input.
set -eu
umask 077
work=$(mktemp -d /tmp/pa-quota.XXXXXXXX)
root="$work/root"
cleanup() {
    if [ "$(systemctl show pa-media-quota-fixture.service -p RootDirectory --value 2>/dev/null)" = "$root" ]; then
        sudo -n systemctl stop pa-media-quota-fixture.service >/dev/null 2>&1 || :
    fi
    # The system manager creates root-owned mount propagation directories.
    if [ -d "$root/run" ]; then
        sudo -n find "$root/run" -xdev -depth -type d -empty -delete
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir -p "$root/usr" "$root/work" "$root/var" "$root/dev"
chmod 0755 "$root" "$root/usr" "$root/work" "$root/var" "$root/dev"
ln -s usr/bin "$root/bin"
ln -s usr/lib "$root/lib"
if [ -d /lib64 ]; then ln -s usr/lib64 "$root/lib64"; fi
ln -s /work "$root/tmp"
ln -s /work "$root/var/tmp"
cat > "$root/probe.py" <<'PY'
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile

block = b"x" * 65536
if len(sys.argv) > 1:
    with open(Path(tempfile.gettempdir()) / "synthetic-ocr", "wb", buffering=0) as out:
        try:
            for _ in range(128):
                out.write(block)
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            sys.exit(0)
    sys.exit("child exceeded aggregate budget")

assert os.geteuid() != 0
scratch = Path("/work")
fs = os.statvfs(scratch)
assert 0 < fs.f_blocks * fs.f_frsize <= 8 * 1024**2
for directory in ("/tmp", "/var/tmp", tempfile.gettempdir()):
    assert os.stat(directory).st_dev == scratch.stat().st_dev
for directory in ("/", "/usr", "/var", "/dev", "/run", "/dev/shm"):
    if os.path.isdir(directory):
        assert not os.access(directory, os.W_OK), directory
for name, count in (("synthetic-video", 48), ("synthetic-audio", 32)):
    with (scratch / name).open("wb", buffering=0) as out:
        for _ in range(count):
            assert out.write(block) == len(block)
subprocess.run([sys.executable, "-IB", "/probe.py", "child"], check=True)
try:
    (scratch / "merge-output").write_bytes(block)
except OSError as exc:
    assert exc.errno == errno.ENOSPC
else:
    raise AssertionError("parent wrote past the shared quota")
print("media quota passed: parent and child reached the same 8 MiB limit")
PY
chmod 0444 "$root/probe.py"
# A fixed transient unit name also prevents concurrent runs of this rehearsal.
sudo -n systemd-run --quiet --pipe --wait --collect --unit=pa-media-quota-fixture \
    -p Type=exec -p User=nobody -p Group=nogroup -p "RootDirectory=$root" \
    -p MountAPIVFS=no -p BindReadOnlyPaths=/usr -p ProtectSystem=strict -p ReadWritePaths=/work \
    -p "TemporaryFileSystem=/work:rw,nosuid,nodev,noexec,size=8M,nr_inodes=256,mode=1777" \
    -p PrivateNetwork=yes -p PrivateTmp=no -p NoNewPrivileges=yes -p CapabilityBoundingSet= \
    -p RestrictNamespaces=yes -p WorkingDirectory=/work -p MemoryMax=128M -p TasksMax=16 \
    -p RuntimeMaxSec=20s /usr/bin/env -i PATH=/usr/bin:/bin HOME=/work TMPDIR=/work \
    /usr/bin/python3 -IB /probe.py
