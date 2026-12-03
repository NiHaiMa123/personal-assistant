"""Static executable construction for the checkpointed worker launcher."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat

PYTHON = "/usr/bin/python3"
CODE_ENV = "PA_GOAL_CHECKPOINT_CODE"
LAUNCHER = "checkpoint_launcher.py"
TOOLS = {"checkpoint", "requests"}
HEX_ID = re.compile(r"[0-9a-f]{32}")
PAIRED_FILES = {
    "checkpoint_launcher.py",
    "watch.py",
    "pythonlib/assistant_cli/__init__.py",
    "pythonlib/assistant_cli/checkpoint_exec.py",
    "pythonlib/assistant_cli/goal_checkpoint.py",
    "pythonlib/assistant_cli/project_control.py",
    "pythonlib/assistant_cli/project_requests.py",
}


def require_code_dir(value=None):
    raw = value if value is not None else os.environ.get(CODE_ENV, "")
    if not raw:
        raise ValueError("checkpointed work requires PA_GOAL_CHECKPOINT_CODE or an explicit versioned code directory")
    path = Path(raw)
    if not path.is_absolute() or "\x00" in str(path):
        raise ValueError("checkpoint code directory must be an absolute fixed path")
    return path


def launcher_path(code_dir):
    return require_code_dir(code_dir) / LAUNCHER


def launcher_argv(code_dir, tool, *args):
    if tool not in TOOLS:
        raise ValueError("checkpoint launcher only exposes the exact checkpoint and requests tools")
    launcher = launcher_path(code_dir)
    clean = []
    for value in args:
        text = str(value)
        if not text or "\x00" in text:
            raise ValueError("checkpoint launcher arguments must be non-empty text")
        clean.append(text)
    return [PYTHON, "-I", "-B", str(launcher), tool, *clean]


def launcher_command(code_dir, tool, *args):
    return shlex.join(launcher_argv(code_dir, tool, *args))


def take_command(code_dir, inbox, checkpoint_db, ident):
    if not isinstance(ident, str) or HEX_ID.fullmatch(ident) is None:
        raise ValueError("checkpoint dispatch requires one generated immutable 32-hex ID")
    inbox = Path(inbox)
    checkpoint_db = Path(checkpoint_db)
    if not inbox.is_absolute() or not checkpoint_db.is_absolute():
        raise ValueError("checkpoint worker commands require absolute queue and checkpoint paths")
    return launcher_command(code_dir, "requests", "--db", str(inbox),
                            "--checkpoint-db", str(checkpoint_db), "take", ident)


def layout_complete(code_dir):
    """Return true only when the co-located launcher and module digests match."""
    try:
        root = require_code_dir(code_dir)
        if root.is_symlink():
            return False
        manifest_path = root / "checkpoint-manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            return False
        raw = manifest_path.read_bytes()
        if len(raw) > 16384:
            return False
        manifest = json.loads(raw)
        if not isinstance(manifest, dict) or manifest.get("format") != "pa-goal-checkpoint-code/v1":
            return False
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != PAIRED_FILES:
            return False
        directories = (root, root / "pythonlib", root / "pythonlib" / "assistant_cli")
        for directory in directories:
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_mode & 0o022:
                return False
        if manifest.get("require_root_owner") is True:
            if (any(os.lstat(directory).st_uid != 0 for directory in directories)
                    or any(os.lstat(root / relative).st_uid != 0 for relative in PAIRED_FILES)):
                return False
        for relative, expected in files.items():
            path = root / relative
            if not path.is_file() or path.is_symlink():
                return False
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(65536), b""):
                    digest.update(block)
            if digest.hexdigest() != expected:
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False
