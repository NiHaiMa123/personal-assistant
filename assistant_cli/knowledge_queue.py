"""Offline review queue for sanitized, individually identified evidence."""

import argparse
from contextlib import closing
import json
import sqlite3
import time
from uuid import uuid4

from .knowledge_review import SIGNAL_PRIORITY, valid_label
from .backup import GUARD_SCHEMA


BATCH_SIZE = 32
LEASE_SECONDS = 300


def init(db):
    db.executescript(GUARD_SCHEMA + ";\n" + """
        CREATE TABLE IF NOT EXISTS knowledge_job (
            id INTEGER PRIMARY KEY,
            topic TEXT NOT NULL,
            version TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE,
            lease_until INTEGER NOT NULL,
            completed INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_active
            ON knowledge_job(topic, version) WHERE completed IS NULL;
        CREATE INDEX IF NOT EXISTS knowledge_retry
            ON knowledge_job(lease_until) WHERE completed IS NULL;
        CREATE TABLE IF NOT EXISTS knowledge_evidence (
            evidence_id TEXT PRIMARY KEY NOT NULL,
            topic TEXT NOT NULL,
            version TEXT NOT NULL,
            signal TEXT NOT NULL,
            priority INTEGER NOT NULL,
            observed INTEGER NOT NULL,
            manual_review INTEGER NOT NULL DEFAULT 0,
            job_id INTEGER REFERENCES knowledge_job(id)
        );
        CREATE INDEX IF NOT EXISTS knowledge_pending
            ON knowledge_evidence(priority, observed DESC, topic, version, evidence_id)
            WHERE job_id IS NULL;
        CREATE INDEX IF NOT EXISTS knowledge_batch
            ON knowledge_evidence(topic, version, priority, observed DESC, evidence_id)
            WHERE job_id IS NULL;
        CREATE INDEX IF NOT EXISTS knowledge_members
            ON knowledge_evidence(job_id, evidence_id) WHERE job_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS knowledge_submitted_source (
            evidence_id TEXT PRIMARY KEY REFERENCES knowledge_evidence(evidence_id), payload TEXT NOT NULL
        );
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(knowledge_evidence)")}
    if "manual_review" not in columns:
        db.execute("ALTER TABLE knowledge_evidence ADD COLUMN manual_review INTEGER NOT NULL DEFAULT 0")


def enqueue(db, *, evidence_id, topic, version, signal, observed, valid_until=None, clock=time.time, source=None,
            manual_review=False):
    """Import one eligible signal. Replaying a stable ID is a no-op."""
    if not all(valid_label(label) for label in (evidence_id, topic, version)):
        raise ValueError("expected short printable evidence ID, topic and version")
    if not isinstance(signal, str) or signal not in SIGNAL_PRIORITY:
        raise ValueError("invalid review signal")
    if type(observed) is not int:
        raise ValueError("observed must be an integer epoch")
    if type(manual_review) is not bool:
        raise ValueError("manual review flag must be boolean")
    db.execute("BEGIN IMMEDIATE")
    with db:
        if valid_until is not None and clock() >= valid_until:
            raise TimeoutError("evidence permission expired before enqueue")
        if db.execute("SELECT 1 FROM recovery_guard").fetchone():
            raise ValueError("recovered queue is on hold")
        fields = (topic, version, signal, observed, int(manual_review))
        previous = db.execute("""
            SELECT topic, version, signal, observed, manual_review FROM knowledge_evidence
            WHERE evidence_id=?
        """, (evidence_id,)).fetchone()
        if previous is not None:
            if tuple(previous) != fields:
                raise ValueError("evidence ID reused with different metadata")
            return False
        db.execute("""
            INSERT INTO knowledge_evidence(evidence_id, topic, version, signal, observed, priority, manual_review)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (evidence_id, *fields[:4], SIGNAL_PRIORITY[signal], int(manual_review)))
        if source is not None:
            db.execute("INSERT INTO knowledge_submitted_source VALUES(?,?)",
                       (evidence_id, json.dumps(source, ensure_ascii=False)))
        return True


def _members(db, job_id):
    return [row[0] for row in db.execute("""
        SELECT evidence_id FROM knowledge_evidence WHERE job_id=? ORDER BY evidence_id
    """, (job_id,))]


def claim(db, *, now=None, pair=None, clock=time.time, submitted_only=False, include_manual=True):
    """Retry an expired batch first, or freeze a homogeneous batch of pending IDs."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(clock())
        if db.execute("SELECT 1 FROM recovery_guard").fetchone():
            return None
        pair_filter = "" if pair is None else " AND topic=? AND version=?"
        args = () if pair is None else pair
        source_filter = " AND evidence_id IN (SELECT evidence_id FROM knowledge_submitted_source)" if submitted_only else ""
        retry_filter = """ AND NOT EXISTS (SELECT 1 FROM knowledge_evidence e
            WHERE e.job_id=knowledge_job.id AND e.evidence_id NOT IN
            (SELECT evidence_id FROM knowledge_submitted_source))""" if submitted_only else ""
        if not include_manual:
            retry_filter += """ AND NOT EXISTS (SELECT 1 FROM knowledge_evidence e
                WHERE e.job_id=knowledge_job.id AND e.manual_review<>0)"""
        retry = db.execute("""
            SELECT id, topic, version FROM knowledge_job
            WHERE completed IS NULL AND lease_until<=?""" + pair_filter + retry_filter +
            " ORDER BY lease_until, id LIMIT 1", (now, *args)).fetchone()
        token = uuid4().hex
        deadline = now + LEASE_SECONDS
        if retry is not None:
            job_id, topic, version = retry
            db.execute("UPDATE knowledge_job SET token=?, lease_until=? WHERE id=?",
                       (token, deadline, job_id))
        else:
            manual_filter = "" if include_manual else " AND e.manual_review=0"
            selected = db.execute("""
                SELECT e.topic, e.version, e.manual_review FROM knowledge_evidence e
                WHERE e.job_id IS NULL AND e.observed<=? AND NOT EXISTS (
                    SELECT 1 FROM knowledge_job j WHERE j.topic=e.topic
                    AND j.version=e.version AND j.completed IS NULL
                  )""" + pair_filter + source_filter + manual_filter + """
                ORDER BY e.priority, e.observed DESC, e.topic, e.version, e.evidence_id LIMIT 1
            """, (now, *args)).fetchone()
            if selected is None:
                return None
            topic, version, manual = selected
            job_id = db.execute("""
                INSERT INTO knowledge_job(topic, version, token, lease_until) VALUES (?, ?, ?, ?)
            """, (topic, version, token, deadline)).lastrowid
            db.execute("""
                UPDATE knowledge_evidence SET job_id=? WHERE evidence_id IN (
                    SELECT evidence_id FROM knowledge_evidence
                    WHERE topic=? AND version=? AND job_id IS NULL AND observed<=?""" +
                    source_filter + """
                    AND manual_review=?
                    ORDER BY priority, observed DESC, evidence_id LIMIT ?
                )
            """, (job_id, topic, version, now, manual, 1 if manual else BATCH_SIZE))
        return {"topic": topic, "version": version, "token": token, "lease_until": deadline,
                "evidence_ids": _members(db, job_id)}


def complete(db, *, token, evidence_ids, now=None, clock=time.time):
    """Acknowledge only the exact batch held by the current, unexpired worker."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(clock())
        return _finish_job(db, token, evidence_ids, now) is not None


def active_claim(db, token, evidence_ids, now):
    """Match an exact current lease without acknowledging any evidence."""

    if not isinstance(evidence_ids, (list, tuple)) or not all(map(valid_label, evidence_ids)):
        return None
    if db.execute("SELECT 1 FROM recovery_guard").fetchone():
        return None
    job = db.execute("""
        SELECT id, topic, version FROM knowledge_job
        WHERE token=? AND completed IS NULL AND lease_until>?
    """, (token, now)).fetchone()
    if job is None or sorted(evidence_ids) != _members(db, job[0]):
        return None
    return job


def _finish_job(db, token, evidence_ids, now):
    """Mark the batch processed inside the caller's write transaction."""
    job = active_claim(db, token, evidence_ids, now)
    if job is not None:
        db.execute("UPDATE knowledge_job SET completed=? WHERE id=?", (now, job[0]))
    return job


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="path to the offline queue database")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("enqueue")
    for name in ("evidence_id", "topic", "version"):
        add.add_argument(name)
    add.add_argument("signal", choices=SIGNAL_PRIORITY)
    add.add_argument("observed", type=int)
    claim_command = commands.add_parser("claim")
    claim_command.add_argument("--pair", nargs=2, metavar=("TOPIC", "VERSION"),
                               help="claim only the requested topic and version")
    ack = commands.add_parser("complete")
    ack.add_argument("token")
    ack.add_argument("evidence_ids", nargs="+")
    args = vars(parser.parse_args(argv))
    with closing(sqlite3.connect(args.pop("db"), timeout=10)) as db:
        init(db)
        command = args.pop("command")
        if command == "enqueue":
            try:
                result = {"inserted": enqueue(db, **args)}
            except ValueError as exc:
                parser.error(str(exc))
        elif command == "claim":
            result = claim(db, pair=args["pair"])
        else:
            result = {"completed": complete(db, **args)}
    print(json.dumps(result, ensure_ascii=False))
    if command == "complete" and not result["completed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
