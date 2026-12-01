"""Durable, local task reminders. This module never contacts a provider."""
import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import time

from .__main__ import connect, state_path
from .backup import GUARD_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_version (
    task_id TEXT NOT NULL, revision INTEGER NOT NULL, title TEXT NOT NULL,
    due INTEGER NOT NULL, opens INTEGER NOT NULL, closes INTEGER NOT NULL,
    evidence TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
    changed INTEGER NOT NULL, PRIMARY KEY(task_id, revision)
);
CREATE TABLE IF NOT EXISTS task_reminder (
    task_id TEXT NOT NULL, revision INTEGER NOT NULL,
    state TEXT NOT NULL, changed INTEGER NOT NULL,
    reason TEXT, receipt TEXT, PRIMARY KEY(task_id, revision)
);
"""

def init(db):
    db.executescript(SCHEMA+";"+GUARD_SCHEMA)

@contextmanager
def transaction(db):
    if db.in_transaction:
        db.execute("SAVEPOINT task_edit")
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK TO task_edit")
            raise
        finally:
            db.execute("RELEASE task_edit")
        return
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield

def current(db, task_id):
    return db.execute("""SELECT * FROM task_version WHERE task_id=?
        ORDER BY revision DESC LIMIT 1""", (task_id,)).fetchone()

def set_task(db, *, task_id, title, due, opens, closes, evidence, source, now, expected):
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", task_id) or not title.strip()
            or len(title) > 160 or not source.strip() or len(source) > 240):
        raise ValueError("invalid task ID, title or source")
    if not 0 <= opens < closes <= due or evidence not in {"reported", "confirmed"}:
        raise ValueError("requires an action window ending at/before the deadline, with evidence")
    with transaction(db):
        task = current(db, task_id)
        if (task["revision"] if task else 0) != expected:
            raise ValueError("task revision changed; check current state")
        fields = (title, due, opens, closes, evidence, source)
        if task:
            if task["status"] != "open":
                raise ValueError("task closed; record a new task ID for a new obligation")
            if now < task["changed"]:
                raise ValueError("clock moved backwards")
            if fields == tuple(task[f] for f in ("title","due","opens","closes","evidence","source")):
                return expected
        db.execute("""INSERT INTO task_version VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   (task_id, expected + 1, *fields, "open", now))
        if task:
            invalidate(db, task_id, now, "superseded")
    return expected + 1

def invalidate(db, task_id, now, reason):
    db.execute("""UPDATE task_reminder SET state='discarded', changed=?, reason=?
                  WHERE task_id=? AND state='preview'""", (now, reason, task_id))

def close_task(db, task_id, *, expected, status, now):
    if status not in {"done", "canceled"}:
        raise ValueError("task can only be marked done or canceled")
    with transaction(db):
        task = current(db, task_id)
        if not task or expected != task["revision"] or now < task["changed"]:
            raise ValueError("no matching current task revision")
        if task["status"] != "open":
            raise ValueError("task already closed")
        db.execute("INSERT INTO task_version VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (task_id, expected+1, *(task[k] for k in
                    ("title","due","opens","closes","evidence","source")), status, now))
        invalidate(db, task_id, now, status)
    return expected + 1

def sweep(db, now):
    """Replay work still inside its action window, not one item per timer tick."""
    with transaction(db):
        db.execute("""UPDATE task_reminder AS r SET state='discarded',changed=?,reason='not_current_or_expired'
            WHERE state='preview' AND NOT EXISTS(
                SELECT 1 FROM task_version t WHERE t.task_id=r.task_id AND t.revision=r.revision
                AND t.status='open' AND ?<t.closes AND NOT EXISTS(
                    SELECT 1 FROM task_version newer WHERE newer.task_id=t.task_id AND newer.revision>t.revision))""",
                   (now, now))
        db.execute("""INSERT OR IGNORE INTO task_reminder(task_id,revision,state,changed)
            SELECT t.task_id,t.revision,'preview',? FROM task_version t
            WHERE t.status='open' AND t.changed<=? AND t.opens<=? AND ?<t.closes
            AND NOT EXISTS (SELECT 1 FROM task_version newer
                            WHERE newer.task_id=t.task_id AND newer.revision>t.revision)
            AND NOT EXISTS (SELECT 1 FROM task_reminder q
                JOIN task_version sent ON sent.task_id=q.task_id AND sent.revision=q.revision
                WHERE q.task_id=t.task_id AND (q.state='unknown'
                    OR (q.state='accepted' AND sent.due=t.due)))""", (now, now, now, now))
        return [dict(r) for r in db.execute("""SELECT t.* FROM task_reminder q JOIN task_version t
            ON t.task_id=q.task_id AND t.revision=q.revision WHERE q.state='preview'
            AND t.changed<=? AND t.opens<=? AND ?<t.closes AND q.changed<=?
            ORDER BY t.closes,t.task_id""", (now,now,now,now))]

def claim(db, task_id, revision, now):
    """For a future transport: reserve once after re-reading current state.
    No network call here. A crash after the reservation leaves it unknown.
    """
    with transaction(db):
        if db.execute("SELECT 1 FROM recovery_guard").fetchone():
            return None
        q = db.execute("""SELECT * FROM task_reminder WHERE task_id=? AND revision=?""",
                       (task_id, revision)).fetchone()
        if not q or q["state"] != "preview":
            return None
        task = current(db, task_id)
        if task["revision"] != revision or task["status"] != "open" or now >= task["closes"]:
            db.execute("""UPDATE task_reminder SET state='discarded',changed=?,reason='last_check'
                          WHERE task_id=? AND revision=?""", (now, task_id, revision))
            return None
        if now < max(task["opens"],task["changed"],q["changed"]):
            return None
        stopped = db.execute("""SELECT 1 FROM task_reminder q
            JOIN task_version old ON old.task_id=q.task_id AND old.revision=q.revision
            WHERE q.task_id=? AND (q.state='unknown' OR (q.state='accepted' AND old.due=?))""",
                             (task_id, task["due"])).fetchone()
        if stopped:
            return None
        db.execute("""UPDATE task_reminder SET state='unknown',changed=?,reason='claimed'
                      WHERE task_id=? AND revision=?""", (now,task_id,revision))
        return dict(task)

def accepted(db, task_id, revision, receipt, now):
    """A provider ID means API acceptance, never human receipt or completion."""
    if not receipt.strip() or len(receipt) > 256:
        raise ValueError("provider receipt ID required")
    with transaction(db):
        return db.execute("""UPDATE task_reminder SET state='accepted',changed=?,receipt=?,reason=NULL
            WHERE task_id=? AND revision=? AND state='unknown' AND changed<=?""",
            (now, receipt, task_id, revision, now)).rowcount == 1

def reconcile(db, *, task_id, revision, outcome, reference, now):
    """Record an operator-verified provider result for a single reservation."""
    if outcome == "accepted":
        return accepted(db, task_id, revision, reference, now)
    if outcome != "not_delivered" or not reference.strip() or len(reference) > 256:
        raise ValueError("verified outcome and provider reference required")
    with transaction(db):
        return db.execute("""UPDATE task_reminder
            SET state='not_delivered', changed=?, receipt=?, reason='operator_verified'
            WHERE task_id=? AND revision=? AND state='unknown' AND changed<=?""",
            (now, reference, task_id, revision, now)).rowcount == 1


def main(argv=None):
    p = argparse.ArgumentParser(description="Local task reminder previews; never sends messages.")
    p.add_argument("--db", type=Path)
    cmd = p.add_subparsers(dest="command", required=True)
    put = cmd.add_parser("set")
    put.add_argument("task_id")
    for name in ("title","evidence","source"):
        put.add_argument("--"+name, required=True)
    for name in ("due","opens","closes","expected"):
        put.add_argument("--"+name, type=int, required=True)
    close = cmd.add_parser("close")
    close.add_argument("task_id")
    close.add_argument("--status", choices=["done","canceled"], required=True)
    close.add_argument("--expected", type=int, required=True)
    show = cmd.add_parser("show")
    show.add_argument("task_id")
    history = cmd.add_parser("history")
    history.add_argument("task_id")
    resolve = cmd.add_parser("reconcile", help="record a verified result for an unknown reservation")
    resolve.add_argument("task_id")
    resolve.add_argument("revision", type=int)
    resolve.add_argument("outcome", choices=["accepted", "not_delivered"])
    resolve.add_argument("--reference", required=True)
    cmd.add_parser("preview")
    args = vars(p.parse_args(argv))
    action = args.pop("command")
    try:
        with closing(connect(args.pop("db") or state_path())) as db:
            init(db)
            now = int(time.time())
            if action == "set":
                result = {"revision": set_task(db, now=now, **args)}
            elif action == "close":
                result = {"revision": close_task(db, now=now, **args)}
            elif action == "show":
                task = current(db,args["task_id"])
                result = dict(task) if task else None
            elif action == "reconcile":
                result = {"updated": reconcile(db, now=now, **args)}
            elif action == "history":
                result = [dict(row) for row in db.execute("""SELECT t.*, q.state AS reminder_state,
                    q.changed AS reminder_changed, q.reason, q.receipt FROM task_version t
                    LEFT JOIN task_reminder q ON q.task_id=t.task_id AND q.revision=t.revision
                    WHERE t.task_id=? ORDER BY t.revision DESC""",(args["task_id"],))]
            else:
                result = sweep(db,now)
    except ValueError as exc:
        p.error(str(exc))
    print(json.dumps(result,ensure_ascii=False))

if __name__ == "__main__":
    main()

