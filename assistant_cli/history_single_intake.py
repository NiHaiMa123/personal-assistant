"""Operator-only intake of one explicitly authorized old item for the history-review timer."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time

from . import conversation_evidence
from .knowledge_review import SIGNAL_PRIORITY, valid_label

SLOT_SCOPE = "owner-selected"
SLOT_CHANNEL = "manual-single"
MAX_INPUT = 4096
DEFAULT_PATH = Path("/var/lib/pa-qq-chat/history-input/conversation.sqlite3")


def connect_store(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("expected a real private evidence path")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    attrs = path.parent.stat()
    if os.name == "posix" and (attrs.st_uid != os.geteuid() or stat.S_IMODE(attrs.st_mode) & 0o077):
        raise ValueError("expected a private directory owned by the operator account")
    if path.exists():
        attrs = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(attrs.st_mode) or attrs.st_nlink != 1 or
                (os.name == "posix" and (attrs.st_uid != os.geteuid() or stat.S_IMODE(attrs.st_mode) & 0o077))):
            raise ValueError("expected a private regular evidence file")
    previous = os.umask(0o077)
    try:
        db = sqlite3.connect(path, timeout=10)
    finally:
        os.umask(previous)
    try:
        conversation_evidence.init(db)
        # The unique slot must hold even if two processes pass the early read at once.
        db.execute("""CREATE TRIGGER IF NOT EXISTS owner_single_record_limit
            BEFORE INSERT ON conversation_item
            WHEN EXISTS (SELECT 1 FROM evidence_grant WHERE id=NEW.grant_id
                         AND scope='owner-selected' AND channel='manual-single')
                 AND EXISTS (SELECT 1 FROM conversation_item WHERE grant_id=NEW.grant_id
                             AND ref_hash<>NEW.ref_hash)
            BEGIN SELECT RAISE(ABORT,'single_history_slot_occupied'); END""")
    except BaseException:
        db.close()
        raise
    return db


def parse_record(raw):
    if len(raw) > MAX_INPUT:
        raise ValueError("single-record input exceeds 4096 bytes")
    def unique_object(pairs):
        keys = [key for key, value in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate single-record field")
        return dict(pairs)
    try:
        record = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError:
        raise ValueError("expected one JSON object on stdin") from None
    if not isinstance(record, dict) or not {"reference", "summary", "observed"} <= set(record):
        raise ValueError("expected reference, summary and observed only")
    extra = set(record) - {"reference", "summary", "observed", "signal"}
    if extra:
        raise ValueError("unexpected single-record fields")
    signal = record.get("signal", "first_topic")
    if not isinstance(signal,str) or signal not in SIGNAL_PRIORITY:
        raise ValueError("unsupported review signal")
    return {"reference": record["reference"], "summary": record["summary"],
            "observed": record["observed"], "signal": signal}


def active_slot(db):
    return db.execute("SELECT * FROM evidence_grant WHERE scope=? AND channel=?",
                      (SLOT_SCOPE, SLOT_CHANNEL)).fetchone()


def intake(path, topic, version, *, since, retention, grant_seconds, document, now=None):
    now = int(time.time()) if now is None else int(now)
    if not valid_label(topic) or not valid_label(version):
        raise ValueError("expected the approved public topic and version")
    if type(since) is not int or type(retention) is not int or type(grant_seconds) is not int \
            or not 0 <= since <= now or not 0 < retention <= 31 * 86400 \
            or not 300 <= grant_seconds <= 7200:
        raise ValueError("invalid authorization window or retention")
    record = parse_record(document)
    if type(record["observed"]) is not int:
        raise ValueError("expected an integer observation time")
    if not valid_label(record["reference"]) or not valid_label(record["summary"]):
        raise ValueError("expected bounded reference and summary text")
    until = now + grant_seconds
    expires = min(until, record["observed"] + retention)
    if not since <= record["observed"] <= now < expires:
        return {"status": "outside_window", "slot_records": 0, "grant_expires": until,
                "record_expires": expires}
    record.update({"topic": topic, "version": version})
    with closing(connect_store(path)) as db:
        # Match the expiration sweep used by conversation_evidence without
        # nesting its write transaction inside the grant creation transaction.
        db.execute("DELETE FROM evidence_grant WHERE until<=?", (now,))
        db.execute("DELETE FROM conversation_item WHERE expires<=?", (now,))
        db.commit()
        existing = active_slot(db)
        if existing:
            pairs = {tuple(row) for row in db.execute("SELECT topic,version FROM grant_pair WHERE grant_id=?",
                                                      (existing["id"],))}
            if pairs != {(topic, version)}:
                raise ValueError("revoke the existing owner-selected grant before changing its scope")
            grant_id = existing["id"]
            until = existing["until"]
            expires = min(until, record["observed"] + existing["retention"])
            if not existing["since"] <= record["observed"] <= now < expires:
                count = db.execute("SELECT count(*) FROM conversation_item WHERE grant_id=?",
                                   (grant_id,)).fetchone()[0]
                return {"status": "outside_window", "slot_records": count,
                        "grant_expires": until, "record_expires": expires}
        else:
            grant_id = conversation_evidence.grant(db, SLOT_SCOPE, SLOT_CHANNEL, since=since, until=until,
                                                   retention=retention, products=[], now=now,
                                                   pairs=[(topic, version)])
        digest = conversation_evidence._ref_hash(grant_id, record["reference"])
        hashes = {row[0] for row in db.execute("SELECT ref_hash FROM conversation_item WHERE grant_id=?",
                                               (grant_id,))}
        if hashes and digest not in hashes:
            count = len(hashes)
            return {"status": "slot_occupied", "slot_records": count,
                    "grant_expires": until, "record_expires": expires}
        try:
            status = conversation_evidence.ingest(db, grant_id, record, now=now)
        except sqlite3.IntegrityError as exc:
            if str(exc) != "single_history_slot_occupied":
                raise
            status = "slot_occupied"
        # Counts and expiry are operational metadata. The reference, summary and grant ID stay local.
        count = db.execute("SELECT count(*) FROM conversation_item WHERE grant_id=?", (grant_id,)).fetchone()[0]
    return {"status": status, "slot_records": count, "grant_expires": until, "record_expires": expires}


def revoke_slot(path, *, now=None):
    now = int(time.time()) if now is None else int(now)
    if not path.is_file():
        return {"status": "no_authorized_input", "revoked": 0}
    with closing(connect_store(path)) as db:
        row = active_slot(db)
        revoked = bool(row and conversation_evidence.revoke(db, row[0], now))
    return {"status": "ok", "revoked": int(revoked)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--revoke", action="store_true", help="revoke the active owner-selected single-item grant")
    parser.add_argument("--topic")
    parser.add_argument("--version")
    parser.add_argument("--since", type=int)
    parser.add_argument("--retention-seconds", type=int)
    parser.add_argument("--grant-seconds", type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        if args.revoke:
            result = revoke_slot(args.input)
        else:
            missing = [name for name in ("topic", "version", "since", "retention_seconds")
                       if getattr(args, name) is None]
            if missing:
                parser.error("missing " + ", ".join("--" + name.replace("_", "-") for name in missing))
            raw = sys.stdin.buffer.read(MAX_INPUT + 1)
            result = intake(args.input, args.topic, args.version, since=args.since,
                            retention=args.retention_seconds, grant_seconds=args.grant_seconds,
                            document=raw)
    except (OSError, sqlite3.Error) as exc:
        parser.error("private evidence unavailable: " + type(exc).__name__)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in ("recorded", "already_recorded", "ok", "no_authorized_input") else 1


if __name__ == "__main__":
    raise SystemExit(main())
