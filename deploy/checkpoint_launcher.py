"""Fixed isolated entry point for checkpointed worker commands.

This file is installed in a versioned code directory together with a small
pythonlib tree and a digest manifest.  It intentionally exposes only two local
module entry points; it is not a general Python module runner.
"""
import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import sys

TOOLS = {
    "checkpoint": "assistant_cli.goal_checkpoint",
    "requests": "assistant_cli.project_requests",
}
REQUIRED = (
    "checkpoint_launcher.py",
    "watch.py",
    "pythonlib/assistant_cli/__init__.py",
    "pythonlib/assistant_cli/checkpoint_exec.py",
    "pythonlib/assistant_cli/goal_checkpoint.py",
    "pythonlib/assistant_cli/project_control.py",
    "pythonlib/assistant_cli/project_requests.py")
MAX_MANIFEST = 16384


def _regular_private_file(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_mode & 0o022:
        raise SystemExit("checkpoint launcher files must be regular and not group/other writable")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _verified_pythonlib(root):
    launcher = root / "checkpoint_launcher.py"
    manifest_path = root / "checkpoint-manifest.json"
    _regular_private_file(launcher)
    _regular_private_file(manifest_path)
    with open(manifest_path, "rb") as handle:
        raw = handle.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise SystemExit("checkpoint launcher manifest is too large")
    try:
        manifest = json.loads(raw)
    except ValueError:
        raise SystemExit("checkpoint launcher manifest is malformed")
    if not isinstance(manifest, dict) or manifest.get("format") != "pa-goal-checkpoint-code/v1":
        raise SystemExit("checkpoint launcher manifest format mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(REQUIRED):
        raise SystemExit("checkpoint launcher manifest does not name exactly the paired modules")
    directories = (root, root / "pythonlib", root / "pythonlib" / "assistant_cli")
    try:
        for directory in directories:
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_mode & 0o022:
                raise SystemExit("checkpoint launcher directories must be real and not group/other writable")
        if manifest.get("require_root_owner") is True:
            if (any(os.lstat(directory).st_uid != 0 for directory in directories)
                    or any(os.lstat(root / relative).st_uid != 0 for relative in REQUIRED)):
                raise SystemExit("production checkpoint launcher layout must be root-owned")
    except OSError:
        raise SystemExit("production checkpoint launcher layout is incomplete")
    for relative in REQUIRED:
        path = root / relative
        _regular_private_file(path)
        if files[relative] != _sha256(path):
            raise SystemExit("checkpoint launcher paired code digest mismatch")
    pythonlib = root / "pythonlib"
    info = os.lstat(pythonlib)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise SystemExit("checkpoint launcher pythonlib must be a real directory")
    return pythonlib


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 1 or argv[0] not in TOOLS:
        print("usage: checkpoint_launcher.py {checkpoint|requests} ...", file=sys.stderr)
        return 2
    root = Path(os.path.abspath(__file__)).parent
    pythonlib = _verified_pythonlib(root)
    sys.path.insert(0, str(pythonlib))
    tool = argv[0]
    sys.argv = ["checkpoint-launcher-" + tool, *argv[1:]]
    module = importlib.import_module(TOOLS[tool])
    result = module.main()
    return 0 if result is None else result


if __name__ == "__main__":
    raise SystemExit(main())
