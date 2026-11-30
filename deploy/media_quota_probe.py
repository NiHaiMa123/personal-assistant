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
