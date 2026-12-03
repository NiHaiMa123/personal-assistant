"""Explicit workspace files in an encrypted archive; never walk or restore a live workspace."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tarfile

MIB = 1024 * 1024
MAX_FILES = 32
MAX_FILE = 8 * MIB
MAX_TOTAL = 32 * MIB
MANIFEST = "workspace/manifest.json"
PREFIX = "workspace/files/"
EXT = {".txt", ".md", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".pdf"}


def _name(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 220 or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("invalid workspace relative path")
    parts = name.split("/")
    if (len(parts) > 6 or any(not p or p.startswith(".") or p.endswith((" ", ".")) or
          ":" in p or p.casefold().split(".")[0] in
          {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
          for p in parts) or Path(parts[-1]).suffix.lower() not in EXT):
        raise ValueError("invalid workspace relative path or type")
    return parts


def _names(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_FILES:
        raise ValueError("explicit workspace selection required")
    recorded = set()
    for item in items:
        parts = _name(item)
        key = tuple(x.casefold() for x in parts)
        if any(key[:len(old)] == old or old[:len(key)] == key for old in recorded):
            raise ValueError("duplicate or conflicting workspace paths")
        recorded.add(key)
    return items


def _open_at(rootfd, name, stack):
    parts = _name(name)
    parent = rootfd
    for part in parts[:-1]:
        parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, parent)
    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    return stack.enter_context(os.fdopen(fd, "rb"))


def _signature(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


def add(tar, root, names, limit):
    """Copy bounded, explicit files from a private workspace; no symlinks or hardlinks."""
    names = _names(names)
    if not root.is_absolute() or root.anchor != "/" or len(root.parts) < 2 or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("workspace capture requires an absolute Linux path")
    # Walk from / with no symlinks at any level; hold the opened directory.
    with ExitStack() as roots:
        parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        roots.callback(os.close, parent)
        for part in root.parts[1:]:
            if part in (".", ".."):
                raise ValueError("invalid workspace root")
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            roots.callback(os.close, parent)
        root_info = os.fstat(parent)
        if root_info.st_mode & 0o077 or root_info.st_uid != os.geteuid():
            raise ValueError("workspace root must be private and owned by capture user")
        entries, total = [], 0
        for name in names:
            with ExitStack() as files:
                src = _open_at(parent, name, files)
                before = os.fstat(src.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or before.st_uid != root_info.st_uid or before.st_size > MAX_FILE):
                    raise ValueError("workspace item is not a bounded owned regular file")
                if total + before.st_size > MAX_TOTAL or tar.offset + before.st_size + 2048 > limit:
                    raise ValueError("workspace exceeds the configured archive size")
                data = src.read(before.st_size + 1)
                after = os.fstat(src.fileno())
                if len(data) != before.st_size or _signature(before) != _signature(after):
                    raise ValueError("workspace changed during capture; quiesce writers and retry")
                _member(tar, PREFIX + name, data)
                entries.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
                total += len(data)
    _member(tar, MANIFEST, (json.dumps({"format": 1, "files": entries}, ensure_ascii=True) + "\n").encode())
    return len(entries)


def _member(tar, path, data):
    from io import BytesIO
    item = tarfile.TarInfo(path)
    item.mode = 0o600
    item.size = len(data)
    tar.addfile(item, BytesIO(data))


def validate_members(members, directory):
    """Verify exact manifest membership, uncompressed byte limits and per-file digest."""
    if MANIFEST not in members or members[MANIFEST] > 32768:
        raise ValueError("missing or oversized workspace manifest")
    data = json.loads((directory / MANIFEST).read_bytes())
    if not isinstance(data, dict) or set(data) != {"format", "files"} or type(data["format"]) is not int or data["format"] != 1:
        raise ValueError("unknown workspace manifest format")
    rows = data["files"]
    if not isinstance(rows, list) or any(not isinstance(r, dict) or set(r) != {"path", "size", "sha256"} for r in rows):
        raise ValueError("invalid workspace manifest")
    names = _names([row["path"] for row in rows])
    if set(members) != {MANIFEST, *(PREFIX + name for name in names)}:
        raise ValueError("workspace manifest membership differs")
    for row in rows:
        path = PREFIX + row["path"]
        if (type(row["size"]) is not int or not 0 <= row["size"] <= MAX_FILE
                or members[path] != row["size"] or not isinstance(row["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError("invalid workspace file metadata")
        with (directory / path).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                raise ValueError("workspace file checksum differs")
    return len(rows)
