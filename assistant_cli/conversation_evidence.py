"""Import explicitly permitted local evidence and queue its reviewed public topic."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from uuid import uuid4

from . import knowledge_queue as queue
from .__main__ import state_path
from .knowledge_public import PUBLIC_PAIRS
from .knowledge_review import SIGNAL_PRIORITY, valid_label


def init(db):
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys=ON;
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS evidence_grant(
            id TEXT PRIMARY KEY, scope TEXT NOT NULL, channel TEXT NOT NULL,
            since INTEGER NOT NULL, until INTEGER NOT NULL, retention INTEGER NOT NULL,
            products TEXT NOT NULL, UNIQUE(scope,channel));
        CREATE TABLE IF NOT EXISTS conversation_item(
            grant_id TEXT NOT NULL REFERENCES evidence_grant(id) ON DELETE CASCADE,
            ref_hash TEXT NOT NULL, reference TEXT, summary TEXT,
            observed INTEGER NOT NULL, expires INTEGER NOT NULL, product TEXT, signal TEXT,
            public_id TEXT UNIQUE, queued INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(grant_id,ref_hash));
        CREATE INDEX IF NOT EXISTS conversation_expiry ON conversation_item(expires);
        CREATE INDEX IF NOT EXISTS conversation_pending ON conversation_item(grant_id)
            WHERE public_id IS NOT NULL AND queued=0;
        CREATE TABLE IF NOT EXISTS grant_pair(
            grant_id TEXT NOT NULL REFERENCES evidence_grant(id) ON DELETE CASCADE,
            topic TEXT NOT NULL, version TEXT NOT NULL, PRIMARY KEY(grant_id,topic,version));
        CREATE TABLE IF NOT EXISTS history_checkpoint(
            grant_id TEXT PRIMARY KEY REFERENCES evidence_grant(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL, source_cursor TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_pair(
            grant_id TEXT NOT NULL, ref_hash TEXT NOT NULL, topic TEXT NOT NULL, version TEXT NOT NULL,
            PRIMARY KEY(grant_id,ref_hash),
            FOREIGN KEY(grant_id,ref_hash) REFERENCES conversation_item(grant_id,ref_hash) ON DELETE CASCADE,
            FOREIGN KEY(grant_id,topic,version) REFERENCES grant_pair(grant_id,topic,version) ON DELETE CASCADE);
    """)


@contextmanager
def _transaction(db, now=None):
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(time.time())
        db.execute("DELETE FROM evidence_grant WHERE until<=?", (now,))
        db.execute("DELETE FROM conversation_item WHERE expires<=?", (now,))
        yield now


def grant(db, scope, channel, *, since, until, retention, products, now, pairs=()):
    if not valid_label(scope) or not valid_label(channel):
        raise ValueError("expected a project and a channel")
    if not (0 <= since <= now < until < 2**63 and 0 < retention < 2**63):
        raise ValueError("invalid authorization window or retention")
    if not set(products) <= PUBLIC_PAIRS.keys():
        raise ValueError("unsupported public product")
    approved = set()
    for topic, version in pairs:
        if not valid_label(topic) or not valid_label(version):
            raise ValueError("expected a public topic and version")
        if topic in {name for name, _ in PUBLIC_PAIRS.values()}:
            raise ValueError("use --product for a managed public source")
        approved.add((topic, version))
    settings = (since, until, retention, json.dumps(sorted(set(products))))
    with _transaction(db, now):
        old = db.execute("SELECT id,since,until,retention,products FROM evidence_grant WHERE scope=? AND channel=?",
                         (scope, channel)).fetchone()
        if old:
            previous = {tuple(row) for row in db.execute(
                "SELECT topic,version FROM grant_pair WHERE grant_id=?", (old["id"],))}
            if tuple(old)[1:] != settings or previous != approved:
                raise ValueError("revoke the existing grant before changing its scope")
            return old["id"]
        key = uuid4().hex
        db.execute("INSERT INTO evidence_grant VALUES(?,?,?,?,?,?,?)", (key, scope, channel, *settings))
        db.executemany("INSERT INTO grant_pair VALUES(?,?,?)", ((key, t, v) for t, v in approved))
        return key


def _ref_hash(grant_id, reference):
    if not valid_label(reference):
        raise ValueError("expected a short reference")
    return hashlib.sha256((grant_id + "\0" + reference).encode()).hexdigest()


def ingest(db, grant_id, record, now=None):
    with _transaction(db, now) as checked:
        allowed = db.execute("SELECT * FROM evidence_grant WHERE id=?", (grant_id,)).fetchone()
        return _ingest_record(db, allowed, record, checked) if allowed else "inactive"


def _ingest_record(db, allowed, record, now):
    grant_id = allowed["id"]
    if not isinstance(record, dict) or set(record) not in (
            {"reference", "summary", "observed"}, {"reference", "summary", "observed", "product", "signal"},
            {"reference", "summary", "observed", "topic", "version", "signal"}):
        raise ValueError("unexpected evidence fields")
    reference, summary, observed = (record[k] for k in ("reference", "summary", "observed"))
    digest = _ref_hash(grant_id, reference)
    if not valid_label(summary) or type(observed) is not int:
        raise ValueError("expected a short summary and observation time")
    product, signal = record.get("product"), record.get("signal")
    topic, version = record.get("topic"), record.get("version")
    if "topic" in record and not (valid_label(topic) and valid_label(version)):
        raise ValueError("invalid public topic or version")
    if "signal" in record and (not isinstance(signal, str) or signal not in SIGNAL_PRIORITY):
        raise ValueError("unsupported review signal")
    if "product" in record and (not isinstance(product, str) or product not in PUBLIC_PAIRS):
        raise ValueError("unsupported public review request")
    if product and product not in json.loads(allowed["products"]):
        return "outside_scope"
    if topic and not db.execute("SELECT 1 FROM grant_pair WHERE grant_id=? AND topic=? AND version=?",
                                (grant_id, topic, version)).fetchone():
        return "outside_scope"
    expires = min(allowed["until"], observed + allowed["retention"])
    if not allowed["since"] <= observed <= now < expires:
        return "outside_window"
    prior = db.execute("""SELECT reference,summary,observed,product,signal,topic,version FROM conversation_item
        LEFT JOIN conversation_pair USING (grant_id,ref_hash) WHERE grant_id=? AND ref_hash=?""",
        (grant_id, digest)).fetchone()
    fields = (reference, summary, observed, product, signal)
    if prior:
        if prior["reference"] is None:
            return "forgotten"
        if tuple(prior) != (*fields, topic, version):
            raise ValueError("changed evidence requires a distinct reference")
        return "already_recorded"
    db.execute("""INSERT INTO conversation_item
        (grant_id,ref_hash,reference,summary,observed,product,signal,expires,public_id)
        VALUES(?,?,?,?,?,?,?,?,?)""", (grant_id, digest, *fields, expires, uuid4().hex if signal else None))
    if topic:
        db.execute("INSERT INTO conversation_pair VALUES(?,?,?,?)", (grant_id, digest, topic, version))
    return "recorded"


def show(db, grant_id, reference, now):
    with _transaction(db, now):
        row = db.execute("""SELECT reference,summary,observed,expires FROM conversation_item
            WHERE grant_id=? AND ref_hash=? AND reference IS NOT NULL""",
            (grant_id, _ref_hash(grant_id, reference))).fetchone()
        return dict(row) if row else None


def _checkpoint(db, grant_id):
    row = db.execute("SELECT revision,source_cursor FROM history_checkpoint WHERE grant_id=?",
                     (grant_id,)).fetchone()
    return {"revision": row[0], "cursor": row[1]} if row else {"revision": 0, "cursor": None}


def checkpoint(db, grant_id):
    with _transaction(db):
        if not db.execute("SELECT 1 FROM evidence_grant WHERE id=?", (grant_id,)).fetchone():
            return {"status": "inactive"}
        return {"status": "active", **_checkpoint(db, grant_id)}


def ingest_page(db, grant_id, page):
    if not isinstance(page, dict) or set(page) != {"revision", "after", "next", "records"}:
        raise ValueError("expected revision, after, next and records")
    revision, after, next_cursor, records = (page[k] for k in ("revision", "after", "next", "records"))
    if (type(revision) is not int or revision < 0 or (after is not None and not valid_label(after))
            or not valid_label(next_cursor) or next_cursor == after
            or not isinstance(records, list) or len(records) > queue.BATCH_SIZE):
        raise ValueError("invalid checkpoint or oversized page")
    with _transaction(db) as now:
        allowed = db.execute("SELECT * FROM evidence_grant WHERE id=?", (grant_id,)).fetchone()
        if not allowed:
            return {"status": "inactive"}
        current = _checkpoint(db, grant_id)
        if revision != current["revision"] or after != current["cursor"]:
            return {"status": "stale_cursor", **current}
        counts = {}
        for record in records:
            status = _ingest_record(db, allowed, record, now)
            if status == "outside_window" and record["observed"] > now:
                raise ValueError("record is in the future; retry the page later")
            counts[status] = counts.get(status, 0) + 1
        db.execute("""INSERT INTO history_checkpoint VALUES(?,?,?) ON CONFLICT(grant_id)
            DO UPDATE SET revision=excluded.revision,source_cursor=excluded.source_cursor""",
            (grant_id, revision + 1, next_cursor))
        return {"status": "advanced", "revision": revision + 1, "cursor": next_cursor, "counts": counts}


def _log_cursor(stream, offset):
    info = os.fstat(stream.fileno())
    if info.st_size < offset:
        raise ValueError("history export was truncated")
    start = max(0, offset - 4096)
    stream.seek(start)
    tail = stream.read(offset - start)
    if len(tail) != offset - start:
        raise ValueError("history export changed during read")
    marker = hashlib.sha256(f"{info.st_dev}:{info.st_ino}:".encode() + tail).hexdigest()
    return f"log1:{offset}:{marker}"


def import_log(db, grant_id, path):
    """Read one page of a local append-only UTF-8 JSONL export."""
    current = checkpoint(db, grant_id)
    if current["status"] != "active":
        return current
    cursor = current["cursor"]
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("expected a regular JSONL export file")
        if cursor is not None:
            parts = cursor.split(":")
            if len(parts) != 3 or parts[0] != "log1" or not parts[1].isascii() or not parts[1].isdigit():
                raise ValueError("checkpoint is not for a local export")
            offset = int(parts[1])
            if _log_cursor(stream, offset) != cursor:
                raise ValueError("history export changed at the checkpoint")
        records = []
        end = stream.tell()
        status = "caught_up"
        for _ in range(queue.BATCH_SIZE):
            line = stream.readline(4097)
            if len(line) > 4096:
                raise ValueError("export record exceeds 4 KiB")
            if not line.endswith(b"\n"):
                status = "partial_line" if line else "caught_up"
                break
            records.append(json.loads(line.decode("utf-8")))
            end = stream.tell()
        if not records:
            return {**current, "status": status}
        next_cursor = _log_cursor(stream, end)
    return ingest_page(db, grant_id, {"revision": current["revision"], "after": cursor,
                                      "next": next_cursor, "records": records})


def forget(db, grant_id, reference, now):
    with _transaction(db, now):
        key = (grant_id, _ref_hash(grant_id, reference))
        db.execute("DELETE FROM conversation_pair WHERE grant_id=? AND ref_hash=?", key)
        return db.execute("""UPDATE conversation_item SET reference=NULL,summary=NULL,product=NULL,
            signal=NULL,public_id=NULL WHERE grant_id=? AND ref_hash=? AND reference IS NOT NULL""",
            key).rowcount == 1


def revoke(db, grant_id, now):
    with _transaction(db, now):
        return db.execute("DELETE FROM evidence_grant WHERE id=?", (grant_id,)).rowcount == 1


def enqueue_pending(db, public_db, grant_id, clock=time.time):
    processed = 0
    for _ in range(queue.BATCH_SIZE):
        # Keep revocation ordered with publication. If the process exits after
        # the public commit, replay the same opaque ID and identical metadata.
        with _transaction(db, int(clock())):
            item = db.execute("""SELECT public_id,product,signal,observed,expires,topic,version FROM conversation_item i
                LEFT JOIN conversation_pair USING (grant_id,ref_hash)
                WHERE grant_id=? AND public_id IS NOT NULL AND queued=0 ORDER BY i.rowid LIMIT 1""",
                (grant_id,)).fetchone()
            if not item:
                break
            topic, version = PUBLIC_PAIRS[item["product"]] if item["product"] else (item["topic"], item["version"])
            try:
                queue.enqueue(public_db, evidence_id=item["public_id"], topic=topic, version=version,
                              signal=item["signal"], observed=item["observed"] // 86400 * 86400,
                              valid_until=item["expires"], clock=clock)
            except TimeoutError:
                continue
            db.execute("UPDATE conversation_item SET queued=1 WHERE public_id=?", (item["public_id"],))
            processed += 1
    return processed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    permit = cmds.add_parser("grant")
    permit.add_argument("scope")
    permit.add_argument("channel")
    for field in ("since", "until", "retention"):
        permit.add_argument("--"+field, required=True, type=int)
    permit.add_argument("--product", choices=PUBLIC_PAIRS, action="append", default=[])
    permit.add_argument("--pair", nargs=2, action="append", default=[], metavar=("PUBLIC_TOPIC", "VERSION"))
    for name in ("ingest", "ingest-page", "import-log", "checkpoint", "show", "forget", "revoke", "queue"):
        p = cmds.add_parser(name)
        p.add_argument("grant_id")
        if name in ("show", "forget"):
            p.add_argument("reference")
        if name == "queue":
            p.add_argument("--knowledge-db", type=Path, required=True)
        if name == "import-log":
            p.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    path = state_path().with_name("conversation.sqlite3")
    try:
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            init(db)
            now = int(time.time())
            if args.action == "grant":
                result = {"grant": grant(db, args.scope, args.channel, since=args.since, until=args.until,
                                         retention=args.retention, products=args.product, pairs=args.pair, now=now)}
            elif args.action in ("ingest", "ingest-page"):
                limit = 4096 if args.action == "ingest" else (queue.BATCH_SIZE + 1) * 4096
                raw = sys.stdin.buffer.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError("evidence input exceeds size limit")
                doc = json.loads(raw)
                result = ({"status": ingest(db, args.grant_id, doc)} if args.action == "ingest"
                          else ingest_page(db, args.grant_id, doc))
            elif args.action == "checkpoint":
                result = checkpoint(db, args.grant_id)
            elif args.action == "import-log":
                result = import_log(db, args.grant_id, args.path)
            elif args.action == "show":
                result = show(db, args.grant_id, args.reference, now)
            elif args.action == "forget":
                result = {"forgotten": forget(db, args.grant_id, args.reference, now)}
            elif args.action == "revoke":
                result = {"revoked": revoke(db, args.grant_id, now)}
            else:
                if args.knowledge_db.exists() and path.samefile(args.knowledge_db):
                    raise ValueError("private evidence and public queue need separate databases")
                with closing(sqlite3.connect(args.knowledge_db, timeout=10)) as public_db:
                    queue.init(public_db)
                    result = {"processed": enqueue_pending(db, public_db, args.grant_id)}
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    if args.action == "ingest" and result["status"] not in {"recorded", "already_recorded"}:
        return 1
    if args.action in ("checkpoint", "ingest-page", "import-log") and result["status"] in ("stale_cursor", "inactive"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
