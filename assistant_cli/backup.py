"""Private SQLite snapshots and quarantined restores; no network transport."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

from .__main__ import state_path

DATABASE = "assistant.sqlite3"
STORE_FILES = {"assistant": DATABASE, "profile": "profile.sqlite3", "knowledge": "knowledge.sqlite3",
               "digest": "digest-delivery.sqlite", "qq-claims": "qq-memory-claims.sqlite"}
ARCHIVE_STORES = {**STORE_FILES, "qq-delivery": "ledger.sqlite"}
MANIFEST = "manifest.json"
GUARD_SCHEMA = """CREATE TABLE IF NOT EXISTS recovery_guard(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    captured INTEGER NOT NULL, restored INTEGER NOT NULL, revision TEXT NOT NULL
)"""


def _directory(path):
    original = Path(path)
    if original.is_symlink():
        raise ValueError("destination must not be a symlink")
    absolute = original.resolve()
    repo = Path(__file__).resolve().parent.parent
    if absolute.is_relative_to(repo):
        raise ValueError("snapshot and restored state must stay outside the checkout")
    absolute.mkdir(mode=0o700, exist_ok=False)
    return absolute


def on_recovery_hold(db):
    present = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='recovery_guard'").fetchone()
    return bool(present and db.execute("SELECT 1 FROM recovery_guard").fetchone())


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _integrity(db, store):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    required = {"assistant": {"memory"}, "profile": {"memory"},
                "knowledge": {"knowledge_evidence", "knowledge_job"},
                "digest": {"digest_delivery"}, "qq-claims": {"qq_memory_claim"},
                "qq-delivery": {"task", "task_step", "artifact", "delivery"}}[store]
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not required.issubset(tables):
        raise ValueError("source schema does not match the selected store")


def _private_file(path):
    path.touch(mode=0o600, exist_ok=False)
    return path


def _sync(path):
    # Windows requires a writable handle for FlushFileBuffers.
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _cleanup(directory, names):
    # Only known files in a directory created by this call, never an existing DB.
    for name in names:
        (directory / name).unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


def snapshot(source, destination, *, revision, store="assistant", now=time.time):
    if store not in ARCHIVE_STORES:
        raise ValueError("unknown store")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("full Git revision required")
    source = Path(source).resolve()
    if not source.is_file():
        raise ValueError("source database not found")
    directory = _directory(destination)
    dbfile = directory / ARCHIVE_STORES[store]
    started = int(now())
    try:
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=2)) as src, \
                closing(sqlite3.connect(_private_file(dbfile))) as db:
            limit = time.monotonic() + 10
            def deadline(*_):
                if time.monotonic() > limit:
                    raise TimeoutError("SQLite backup did not complete")
            src.backup(db, pages=64, progress=deadline, sleep=0.05)
            _integrity(db, store)
        _sync(dbfile)
        manifest = {"format": 1, "started": started, "captured": int(now()),
                    "code_revision": revision, "sha256": _digest(dbfile)}
        if store != "assistant":
            manifest.update(format=2, store=store)
        marker = _private_file(directory / MANIFEST)
        marker.write_text(json.dumps(manifest, sort_keys=True)+"\n", encoding="utf-8")
        _sync(marker)
        return manifest
    except Exception:
        _cleanup(directory, (dbfile.name, dbfile.name+"-journal", MANIFEST))
        raise


def restore(bundle, destination, *, now=time.time):
    bundle = Path(bundle).resolve()
    manifest = json.loads((bundle/MANIFEST).read_text(encoding="utf-8"))
    if (not isinstance(manifest, dict) or type(manifest.get("format")) is not int
            or manifest["format"] not in (1, 2)
            or type(manifest.get("captured")) is not int
            or not isinstance(manifest.get("code_revision"),str)
            or not re.fullmatch(r"[a-f0-9]{40}",manifest["code_revision"])
            or not isinstance(manifest.get("sha256"),str)
            or not re.fullmatch(r"[a-f0-9]{64}",manifest["sha256"])):
        raise ValueError("invalid backup manifest")
    store = "assistant" if manifest["format"] == 1 else manifest.get("store")
    if not isinstance(store, str) or store not in ARCHIVE_STORES:
        raise ValueError("invalid store in manifest")
    filename = ARCHIVE_STORES[store]
    directory = _directory(destination)
    temporary = directory / ".restore-in-progress"
    try:
        shutil.copyfile(bundle/filename, _private_file(temporary))
        if _digest(temporary) != manifest["sha256"]:
            raise ValueError("snapshot checksum mismatch")
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            _integrity(db, store)
            db.execute(GUARD_SCHEMA)
            db.execute("INSERT OR REPLACE INTO recovery_guard VALUES (1,?,?,?)",
                       (manifest["captured"], int(now()), manifest["code_revision"]))
        ready = directory / filename
        _sync(temporary)
        temporary.rename(ready)
        return {"status": "review_only", "capture": manifest["captured"],
                "code_revision": manifest["code_revision"]}
    except Exception:
        _cleanup(directory, (temporary.name, temporary.name+"-journal"))
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="Private local backup and quarantined restore.")
    sub = parser.add_subparsers(dest="cmd",required=True)
    take = sub.add_parser("snapshot")
    take.add_argument("destination", type=Path)
    take.add_argument("--revision",required=True)
    take.add_argument("--store", choices=ARCHIVE_STORES, default="assistant")
    take.add_argument("--source", type=Path, help="source database (required for knowledge, digest, qq-claims and qq-delivery)")
    recover = sub.add_parser("restore")
    recover.add_argument("bundle", type=Path)
    recover.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "snapshot":
            if args.store not in {"assistant", "profile"} and args.source is None:
                raise ValueError("--source is required for this store")
            source = args.source or state_path().with_name(STORE_FILES[args.store])
            result = snapshot(source, args.destination, revision=args.revision, store=args.store)
        else:
            destination = args.destination.resolve()
            if destination == state_path().parent:
                raise ValueError("never restore over the configured live state directory")
            result = restore(args.bundle, args.destination)
    except (OSError,ValueError,sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result,sort_keys=True))


if __name__ == "__main__":
    main()

