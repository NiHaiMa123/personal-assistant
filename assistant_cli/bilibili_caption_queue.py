"""Owner-approved intake and one-at-a-time queueing for public Bilibili caption review."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import knowledge_queue, knowledge_replay
from .backup import on_recovery_hold
from .bilibili_subtitles import valid_input
from .knowledge_public import PUBLIC_PAIRS
from .knowledge_review import valid_label

MAX_INPUT = 4096
MIN_APPROVAL_SECONDS = 300
MAX_APPROVAL_SECONDS = 7 * 86400
APPROVAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{7,63}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bilibili_caption_approval(
    approval_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    version TEXT NOT NULL,
    bvid TEXT NOT NULL,
    part INTEGER NOT NULL,
    observed INTEGER NOT NULL,
    approved_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    enqueued_at INTEGER,
    evidence_id TEXT NOT NULL UNIQUE
)
"""


def init(db):
    knowledge_replay.init(db)
    db.executescript(SCHEMA)


def evidence_id(approval_id):
    digest = hashlib.sha256(("bilibili-caption-approval-v1\0" + approval_id).encode()).hexdigest()
    return "caption-" + digest[:48]


def parse_approval(raw, now):
    if len(raw) > MAX_INPUT:
        raise ValueError("approval entry exceeds 4096 bytes")
    def unique_object(pairs):
        keys = [key for key, value in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate approval field")
        return dict(pairs)
    try:
        doc = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError:
        raise ValueError("expected one approval JSON object") from None
    required = {"approval_id", "topic", "version", "bvid", "part", "observed", "expires"}
    if not isinstance(doc, dict) or set(doc) != required:
        raise ValueError("approval requires exactly approval_id, topic, version, bvid, part, observed and expires")
    approval_id = doc["approval_id"]
    if not isinstance(approval_id, str) or not APPROVAL_ID.fullmatch(approval_id):
        raise ValueError("expected an 8 to 64 character non-private approval ID")
    topic, version = doc["topic"], doc["version"]
    if not valid_label(topic) or not valid_label(version):
        raise ValueError("expected bounded printable topic and version")
    if topic in {pair[0] for pair in PUBLIC_PAIRS.values()}:
        raise ValueError("dedicated official product topics use their own review flow")
    if not valid_input(doc["bvid"], doc["part"]):
        raise ValueError("approval must contain exactly one public BV and one 1-based part")
    observed, expires = doc["observed"], doc["expires"]
    if type(observed) is not int or type(expires) is not int or not 0 <= observed <= now:
        raise ValueError("observed must be an integer epoch no later than approval time")
    if not now + MIN_APPROVAL_SECONDS <= expires <= now + MAX_APPROVAL_SECONDS:
        raise ValueError("expires must be 300 seconds to 7 days after approval time")
    return {"approval_id": approval_id, "topic": topic, "version": version,
            "bvid": doc["bvid"], "part": doc["part"], "observed": observed,
            "expires": expires, "evidence_id": evidence_id(approval_id)}


def approve(db, raw, *, clock=time.time):
    now = int(clock())
    doc = parse_approval(raw, now)
    if on_recovery_hold(db):
        return {"status": "recovery_hold"}
    fields = (doc["topic"], doc["version"], doc["bvid"], doc["part"], doc["observed"], doc["expires"])
    db.execute("BEGIN IMMEDIATE")
    with db:
        if on_recovery_hold(db):
            return {"status": "recovery_hold"}
        row = db.execute("""SELECT topic,version,bvid,part,observed,expires_at,evidence_id
            FROM bilibili_caption_approval WHERE approval_id=?""", (doc["approval_id"],)).fetchone()
        if row is not None:
            if tuple(row[:6]) == fields and row[6] == doc["evidence_id"]:
                return {"status": "already_approved", "evidence_id": doc["evidence_id"], "expires_at": row[5]}
            raise ValueError("approval ID reused with different metadata")
        db.execute("""INSERT INTO bilibili_caption_approval
            (approval_id,topic,version,bvid,part,observed,approved_at,expires_at,evidence_id)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (doc["approval_id"], doc["topic"], doc["version"], doc["bvid"], doc["part"],
             doc["observed"], now, doc["expires"], doc["evidence_id"]))
    return {"status": "approved", "evidence_id": doc["evidence_id"], "expires_at": doc["expires"]}


def expire_unfinished(db, now):
    # Preserve approval metadata for audit, and never remove completed results.
    db.execute("BEGIN IMMEDIATE")
    with db:
        if on_recovery_hold(db):
            return
        rows = db.execute("""
            SELECT e.evidence_id,e.job_id FROM knowledge_evidence e
            JOIN bilibili_caption_approval a USING(evidence_id)
            LEFT JOIN knowledge_job j ON j.id=e.job_id
            WHERE e.manual_review=1 AND a.expires_at<=?
              AND (e.job_id IS NULL OR j.completed IS NULL)
            LIMIT 128
        """, (now,)).fetchall()
        for evidence, job in rows:
            db.execute("DELETE FROM knowledge_evidence WHERE evidence_id=?", (evidence,))
            if job is not None:
                db.execute("""DELETE FROM knowledge_job WHERE id=? AND completed IS NULL
                    AND NOT EXISTS(SELECT 1 FROM knowledge_evidence WHERE job_id=?)""", (job, job))


def unfinished(db, now):
    return db.execute("""
        SELECT a.approval_id,a.topic,a.version,a.bvid,a.part,a.evidence_id,a.enqueued_at
        FROM bilibili_caption_approval a
        JOIN knowledge_evidence e ON e.evidence_id=a.evidence_id
        LEFT JOIN knowledge_job j ON j.id=e.job_id
        WHERE a.expires_at>? AND (e.job_id IS NULL OR j.completed IS NULL)
        ORDER BY a.approved_at,a.approval_id LIMIT 1
    """, (now,)).fetchone()


def public_status(status, row, enqueued=0):
    _, topic, version, bvid, part, evidence, _ = row
    return {"status": status, "enqueued": enqueued, "topic": topic, "version": version,
            "bvid": bvid, "part": part, "evidence_id": evidence}


def mark_enqueued(db, approval_id, now):
    db.execute("BEGIN IMMEDIATE")
    with db:
        if not on_recovery_hold(db):
            db.execute("""UPDATE bilibili_caption_approval SET enqueued_at=?
                WHERE approval_id=? AND enqueued_at IS NULL""", (now, approval_id))


def run_once(db, *, clock=time.time):
    now = int(clock())
    if on_recovery_hold(db):
        return {"status": "recovery_hold", "enqueued": 0}
    expire_unfinished(db, now)
    pending = unfinished(db, now)
    if pending is not None:
        if pending[6] is None:
            mark_enqueued(db, pending[0], now)
        return public_status("caption_review_pending", pending)
    row = db.execute("""
        SELECT approval_id,topic,version,bvid,part,observed,expires_at,evidence_id
        FROM bilibili_caption_approval
        WHERE enqueued_at IS NULL AND expires_at>?
        ORDER BY approved_at,approval_id LIMIT 1
    """, (now,)).fetchone()
    if row is None:
        expired = db.execute("""SELECT 1 FROM bilibili_caption_approval
            WHERE enqueued_at IS NULL AND expires_at<=? LIMIT 1""", (now,)).fetchone()
        return {"status": "approval_expired" if expired else "idle", "enqueued": 0}
    approval_id, topic, version, bvid, part, observed, expires, evidence = row
    try:
        inserted = knowledge_queue.enqueue(db, evidence_id=evidence, topic=topic, version=version,
                                           signal="first_topic", observed=observed,
                                           valid_until=expires, clock=clock, manual_review=True)
    except TimeoutError:
        return {"status": "approval_expired", "enqueued": 0}
    mark_enqueued(db, approval_id, now)
    shape = (approval_id, topic, version, bvid, part, evidence, now)
    return public_status("enqueued" if inserted else "already_enqueued", shape, int(inserted))


def ticket_binding(db, ticket, bvid, part, *, now=None):
    now = int(time.time()) if now is None else now
    present = db.execute("""SELECT 1 FROM sqlite_schema
        WHERE type='table' AND name='bilibili_caption_approval'""").fetchone()
    if not present:
        return "legacy"
    ids = list(ticket["evidence_ids"])
    if len(ids) != 1:
        return "invalid"
    rows = db.execute("""SELECT topic,version,bvid,part,expires_at FROM bilibili_caption_approval
        WHERE evidence_id=?""", ids).fetchall()
    if not rows:
        return "legacy"
    if len(ids) != 1 or len(rows) != 1 or tuple(rows[0][:4]) != (ticket["topic"], ticket["version"], bvid, part):
        return "invalid"
    if rows[0][4] <= now:
        return "expired"
    return "approved"


def connect_existing(path):
    target = path.resolve(strict=True)
    if path.is_symlink() or not target.is_file():
        raise ValueError("expected an existing knowledge database")
    db = sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        init(db)
    except BaseException:
        db.close()
        raise
    return db


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    approve_command = actions.add_parser("approve")
    approve_command.add_argument("--db", type=Path, required=True)
    run = actions.add_parser("run")
    run.add_argument("--db", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with closing(connect_existing(args.db)) as db:
            if args.action == "approve":
                raw = sys.stdin.buffer.read(MAX_INPUT + 1)
                result = approve(db, raw)
            else:
                result = run_once(db)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "invalid caption approval or unavailable knowledge state\n")
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["status"] == "recovery_hold" else 0


if __name__ == "__main__":
    raise SystemExit(main())
