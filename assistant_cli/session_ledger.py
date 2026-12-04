"""Shared task, step, artifact and delivery ledger for the owner assistant.

The owner agent runtime is the only writer of task, step and artifact rows.
The QQ delivery daemon claims registered deliveries and records transport
outcomes.  Revision and delivery-eligibility checks happen in one SQLite
transaction so a supplement arriving mid-flight deterministically strips the
old version of its delivery qualification.

Delivery states:
  registered  artifact bytes stored; never touched by the transport daemon
  claimed     daemon picked it up; no platform interaction finished yet
  uploading   upload RPC in flight or finished without a persisted file_ref
  uploaded    platform returned file_ref; the send RPC has not started
  sending     send RPC started or finished without a persisted receipt
  sent        platform accepted the media message; receipt persisted
  unknown     interrupted in a state that cannot rule out platform acceptance
  superseded  the task revision moved on before this version could go out
  cancelled   the owning task was stopped before transport began
  failed      the platform definitively rejected the upload or send
"""
from contextlib import contextmanager
import hashlib
import json
import sqlite3

from .backup import on_recovery_hold

SCHEMA = """
CREATE TABLE IF NOT EXISTS task(
    id INTEGER PRIMARY KEY, session TEXT NOT NULL, origin_turn INTEGER,
    revision INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL,
    summary TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS task_session_state ON task(session,state);
CREATE TABLE IF NOT EXISTS task_step(
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, detail TEXT NOT NULL, created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS task_step_task ON task_step(task_id,seq);
CREATE TABLE IF NOT EXISTS artifact(
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, revision INTEGER NOT NULL,
    relpath TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL,
    kind TEXT NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS artifact_task ON artifact(task_id,revision);
CREATE TABLE IF NOT EXISTS delivery(
    id TEXT PRIMARY KEY, task_id INTEGER NOT NULL, artifact_id INTEGER,
    revision INTEGER NOT NULL, filename TEXT NOT NULL, file_type INTEGER NOT NULL,
    sha256 TEXT NOT NULL, size INTEGER NOT NULL, body BLOB NOT NULL,
    target TEXT NOT NULL, state TEXT NOT NULL, upload_ref TEXT, send_receipt TEXT,
    detail TEXT, created INTEGER NOT NULL, updated INTEGER NOT NULL, note TEXT, context_written INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS delivery_state ON delivery(state);
CREATE UNIQUE INDEX IF NOT EXISTS delivery_content_once
    ON delivery(task_id,revision,sha256,filename)
    WHERE state NOT IN ('superseded','cancelled','failed');
"""

IN_FLIGHT = ("claimed", "uploading", "uploaded", "sending")
MAX_FILE = 5 * 1024 * 1024
IMAGE_TYPES = {"png", "jpg", "jpeg", "gif", "webp"}


def connect(path):
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    return db


def init(db):
    if on_recovery_hold(db):
        return
    with db:
        db.executescript(SCHEMA)
    delivery_cols = {row[1] for row in db.execute("PRAGMA table_info(delivery)")}
    with db:
        if "note" not in delivery_cols:
            db.execute("ALTER TABLE delivery ADD COLUMN note TEXT")
        if "context_written" not in delivery_cols:
            db.execute("ALTER TABLE delivery ADD COLUMN context_written INTEGER NOT NULL DEFAULT 0")
    try:
        import os
        path = db.execute("PRAGMA database_list").fetchone()[2]
        if path and os.path.isfile(path) and os.stat(path).st_uid == os.geteuid():
            os.chmod(path, 0o660)
    except (OSError, TypeError, IndexError):
        pass


@contextmanager
def atomic(db):
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def open_task(db, *, session, origin_turn, summary, now):
    with atomic(db):
        cur = db.execute(
            "INSERT INTO task(session,origin_turn,revision,state,summary,created,updated) "
            "VALUES(?,?,1,'active',?,?,?)", (session, origin_turn, summary[:300], now, now))
        return cur.lastrowid


def active_task(db, session):
    return db.execute(
        "SELECT * FROM task WHERE session=? AND state IN ('active','stopping') ORDER BY id DESC LIMIT 1",
        (session,)).fetchone()


def close_task(db, task_id, state, now):
    if state not in ("done", "stopped", "stopping"):
        raise ValueError("invalid task close state")
    with atomic(db):
        db.execute("UPDATE task SET state=?,updated=? WHERE id=?", (state, now, task_id))


def reopen_active(db, task_id, now):
    with atomic(db):
        db.execute("UPDATE task SET state='active',updated=? WHERE id=? AND state='stopping'", (now, task_id))


def bump_revision(db, task_id, note, now):
    """Atomically move the task to its next revision and retire unsent deliveries."""
    with atomic(db):
        row = db.execute("SELECT revision,state FROM task WHERE id=?", (task_id,)).fetchone()
        if row is None or row["state"] not in ("active", "stopping"):
            return None
        revision = row["revision"] + 1
        db.execute("UPDATE task SET revision=?,state='active',updated=? WHERE id=?", (revision, now, task_id))
        db.execute(
            "UPDATE delivery SET state='superseded',updated=?,detail=? "
            "WHERE task_id=? AND state IN ('registered','claimed','uploading','uploaded')",
            (now, "superseded by revision " + str(revision), task_id))
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM task_step WHERE task_id=?", (task_id,)).fetchone()[0]
        db.execute("INSERT INTO task_step(task_id,seq,kind,detail,created) VALUES(?,?,?,?,?)",
                   (task_id, seq, "supplement", note[:600], now))
        return revision


def add_step(db, task_id, kind, detail, now, *, cap=40):
    with atomic(db):
        row = db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM task_step WHERE task_id=?", (task_id,)).fetchone()
        seq = row["seq"] + 1
        db.execute("INSERT INTO task_step(task_id,seq,kind,detail,created) VALUES(?,?,?,?,?)",
                   (task_id, seq, kind[:40], detail[:600], now))
        db.execute("DELETE FROM task_step WHERE task_id=? AND seq<=?", (task_id, seq - cap))
        return seq


def recent_steps(db, task_id, limit=12):
    rows = db.execute("SELECT kind,detail,created,seq FROM task_step WHERE task_id=? ORDER BY seq DESC LIMIT ?",
                      (task_id, limit)).fetchall()
    return [dict(row) for row in reversed(rows)]


def file_kind(filename):
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def delivery_file_type(filename):
    return 1 if file_kind(filename) in IMAGE_TYPES else 4


def register_artifact(db, *, task_id, revision, relpath, sha256, size, now):
    with atomic(db):
        task = db.execute("SELECT revision,state FROM task WHERE id=?", (task_id,)).fetchone()
        if task is None or task["state"] != "active":
            return {"status": "task_not_active"}
        if task["revision"] != revision:
            return {"status": "revision_mismatch", "current_revision": task["revision"]}
        cur = db.execute(
            "INSERT INTO artifact(task_id,revision,relpath,sha256,bytes,kind,state,created) "
            "VALUES(?,?,?,?,?,'file','registered',?)", (task_id, revision, relpath[:300], sha256, size, now))
        return {"status": "ok", "artifact_id": cur.lastrowid, "revision": revision}


def register_delivery(db, *, delivery_id, task_id, revision, filename, body, target, now, note=None):
    """Store one artifact version for delivery under a stable content identity.

    The revision check and the send qualification claim share this transaction.
    Re-registering the same content under the same revision returns the existing row.
    """
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_FILE:
        raise ValueError("delivery body must be 1..5 MiB")
    sha256 = hashlib.sha256(body).hexdigest()
    file_type = delivery_file_type(filename)
    if not isinstance(filename, str) or not 1 <= len(filename) <= 120 or any(
            ch in filename for ch in "/\\\x00"):
        raise ValueError("invalid delivery filename")
    with atomic(db):
        task = db.execute("SELECT revision,state FROM task WHERE id=?", (task_id,)).fetchone()
        if task is None or task["state"] != "active":
            return {"status": "task_not_active"}
        if task["revision"] != revision:
            return {"status": "revision_mismatch", "current_revision": task["revision"]}
        existing = db.execute(
            "SELECT id,state FROM delivery WHERE task_id=? AND revision=? AND sha256=? AND filename=? "
            "AND state NOT IN ('superseded','cancelled','failed')",
            (task_id, revision, sha256, filename)).fetchone()
        if existing:
            return {"status": "duplicate", "delivery_id": existing["id"], "delivery_state": existing["state"],
                    "revision": revision}
        db.execute(
            "INSERT INTO delivery(id,task_id,artifact_id,revision,filename,file_type,sha256,size,"
            "body,target,state,upload_ref,send_receipt,detail,created,updated,note) "
            "VALUES(?,?,NULL,?,?,?,?,?,?,?,'registered',NULL,NULL,NULL,?,?,?)",
            (delivery_id, task_id, revision, filename, file_type, sha256, len(body), body, target, now, now,
             (note or "")[:300]))
        return {"status": "registered", "delivery_id": delivery_id, "revision": revision, "sha256": sha256,
                "file_type": file_type, "size": len(body)}


def delivery_state(db, delivery_id):
    row = db.execute(
        "SELECT id,task_id,revision,filename,file_type,sha256,size,state,upload_ref,"
        "send_receipt,detail,created,updated FROM delivery WHERE id=?", (delivery_id,)).fetchone()
    return dict(row) if row else None


def claim_deliveries(db, now, *, limit=2):
    """Atomically claim registered deliveries whose task revision still matches."""
    out = []
    with atomic(db):
        if on_recovery_hold(db):
            return out
        rows = db.execute(
            "SELECT d.* FROM delivery d JOIN task t ON t.id=d.task_id "
            "WHERE d.state='registered' AND t.revision=d.revision AND t.state IN ('active','done') "
            "ORDER BY d.created LIMIT ?", (limit,)).fetchall()
        for row in rows:
            moved = db.execute("UPDATE delivery SET state='claimed',updated=? WHERE id=? AND state='registered'",
                               (now, row["id"])).rowcount
            if moved:
                item = dict(row)
                item["state"] = "claimed"
                out.append(item)
    return out


def resumable_deliveries(db, now, *, limit=2):
    """Pre-send rows interrupted before any user-visible effect; upload may be redone."""
    out = []
    with atomic(db):
        if on_recovery_hold(db):
            return out
        rows = db.execute(
            "SELECT d.* FROM delivery d JOIN task t ON t.id=d.task_id "
            "WHERE d.state IN ('claimed','uploading','uploaded') AND t.revision=d.revision AND t.state IN ('active','done') "
            "ORDER BY d.updated LIMIT ?", (limit,)).fetchall()
        for row in rows:
            if row["state"] in ("claimed", "uploading"):
                out.append(dict(row))
            elif row["state"] == "uploaded" and row["upload_ref"]:
                out.append(dict(row))
    return out


def mark_uploading(db, delivery_id, now):
    with atomic(db):
        if on_recovery_hold(db):
            return False
        return db.execute(
            "UPDATE delivery SET state='uploading',updated=? WHERE id=? AND state IN ('claimed','uploading')",
            (now, delivery_id)).rowcount == 1


def mark_uploaded(db, delivery_id, upload_ref, now):
    with atomic(db):
        return db.execute(
            "UPDATE delivery SET state='uploaded',upload_ref=?,updated=? "
            "WHERE id=? AND state IN ('claimed','uploading')", (upload_ref[:240], now, delivery_id)).rowcount == 1


def begin_send(db, delivery_id, now):
    """Durable boundary before the send RPC; rows stuck here are never auto-resent.

    The task revision is re-checked in the same transaction so a supplement
    that arrived during the upload strips this row's delivery qualification."""
    with atomic(db):
        if on_recovery_hold(db):
            return False
        return db.execute(
            "UPDATE delivery SET state='sending',updated=? WHERE id=? AND state='uploaded' "
            "AND EXISTS(SELECT 1 FROM task WHERE task.id=delivery.task_id "
            "AND task.revision=delivery.revision AND task.state IN ('active','done'))",
            (now, delivery_id)).rowcount == 1


def mark_sent(db, delivery_id, receipt, now):
    with atomic(db):
        return db.execute(
            "UPDATE delivery SET state='sent',send_receipt=?,updated=? WHERE id=? AND state='sending'",
            (receipt[:240], now, delivery_id)).rowcount == 1


def mark_unknown(db, delivery_id, now):
    """The send RPC result is unknowable; the row is never retried automatically."""
    with atomic(db):
        return db.execute(
            "UPDATE delivery SET state='unknown',updated=?,detail='send outcome unknown' "
            "WHERE id=? AND state='sending'", (now, delivery_id)).rowcount == 1


def mark_failed(db, delivery_id, detail, now):
    with atomic(db):
        return db.execute(
            "UPDATE delivery SET state='failed',detail=?,updated=? "
            "WHERE id=? AND state IN ('claimed','uploading','uploaded','sending')",
            (detail[:300], now, delivery_id)).rowcount == 1


def recover_interrupted(db, now):
    """After a transport daemon restart: anything past the send boundary becomes unknown."""
    with atomic(db):
        if on_recovery_hold(db):
            return {"unknown": 0, "released": 0}
        unknown = db.execute(
            "UPDATE delivery SET state='unknown',updated=?,detail='interrupted_after_send_boundary' "
            "WHERE state='sending'", (now,)).rowcount
        released = db.execute("UPDATE delivery SET state='claimed',updated=? WHERE state='uploading'", (now,)).rowcount
    return {"unknown": unknown, "released": released}


def cancel_task_deliveries(db, task_id, now):
    with atomic(db):
        return db.execute(
            "UPDATE delivery SET state='cancelled',updated=?,detail='task stopped' "
            "WHERE task_id=? AND state IN ('registered','claimed','uploading','uploaded')", (now, task_id)).rowcount


def task_summary(db, task_id):
    task = db.execute("SELECT * FROM task WHERE id=?", (task_id,)).fetchone()
    if task is None:
        return None
    steps = recent_steps(db, task_id)
    artifacts = [dict(row) for row in db.execute(
        "SELECT id,revision,relpath,sha256,bytes,state,created FROM artifact WHERE task_id=? ORDER BY id",
        (task_id,))]
    deliveries = [dict(row) for row in db.execute(
        "SELECT id,revision,filename,sha256,size,state,upload_ref,send_receipt,detail,created,updated "
        "FROM delivery WHERE task_id=? ORDER BY created", (task_id,))]
    return {"task": dict(task), "steps": steps, "artifacts": artifacts, "deliveries": deliveries}


def unfinished_briefing(db, session, now, *, max_bytes=1500):
    """Compact verification briefing for continuation after stop or restart."""
    rows = db.execute(
        "SELECT id FROM task WHERE session=? AND (state IN ('active','stopping') "
        "OR (state='stopped' AND updated>?)) ORDER BY id DESC LIMIT 2",
        (session, now - 48 * 3600)).fetchall()
    parts = []
    for row in rows:
        summary = task_summary(db, row["id"])
        if summary is None:
            continue
        compact = {"task_id": row["id"], "revision": summary["task"]["revision"],
                   "state": summary["task"]["state"], "summary": summary["task"]["summary"],
                   "steps": summary["steps"][-8:],
                   "artifacts": [{k: a[k] for k in ("relpath", "sha256", "bytes", "revision")}
                                 for a in summary["artifacts"][-4:]],
                   "deliveries": [{k: d[k] for k in ("id", "filename", "revision", "state", "send_receipt")}
                                  for d in summary["deliveries"][-4:]]}
        parts.append(compact)
    if not parts:
        return ""
    text = json.dumps(parts, ensure_ascii=False)
    if len(text.encode()) > max_bytes:
        text = text.encode()[:max_bytes - 20].decode(errors="ignore") + "…"
    return text
