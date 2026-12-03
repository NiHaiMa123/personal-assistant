"""Owner work orders shared by QQ and the ongoing project Goal."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import uuid4

from . import checkpoint_exec, goal_checkpoint


def connect(path):
    db = sqlite3.connect(path, timeout=4)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS owner_request(
        id TEXT PRIMARY KEY, session TEXT NOT NULL, original TEXT NOT NULL,
        task TEXT NOT NULL, state TEXT NOT NULL, result TEXT, created INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS checkpoint_order_identity(
        request_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, namespace TEXT NOT NULL,
        session_id TEXT NOT NULL, spec_sha256 TEXT NOT NULL, created INTEGER NOT NULL
    )""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS checkpoint_order_identity_no_update
        BEFORE UPDATE ON checkpoint_order_identity
        BEGIN SELECT RAISE(ABORT, 'checkpoint order identity is immutable'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS checkpoint_order_identity_no_delete
        BEFORE DELETE ON checkpoint_order_identity
        BEGIN SELECT RAISE(ABORT, 'checkpoint order identity is immutable'); END""")
    return db


def submit(path, session, original, task, ident=None):
    ident = ident or uuid4().hex
    with closing(connect(path)) as db, db:
        db.execute("INSERT INTO owner_request VALUES(?,?,?,?, 'queued', NULL, ?)",
                   (ident, session, original, task, int(time.time())))
    return ident


def redact_checkpoint_session(text):
    """Keep exact control identity out of owner-visible order readbacks."""
    if not isinstance(text, str) or "quiet-checkpoint-protocol" not in text:
        return text
    text = re.sub(r"(session_id=)[0-9A-Za-z:_.-]{8,128}", r"\1[redacted]", text)
    return re.sub(r"(--session\s+)\S+", r"\1[redacted]", text)


def checkpoint_identity(db, ident):
    row = db.execute("""SELECT request_id,job_id,namespace,session_id,spec_sha256,created
        FROM checkpoint_order_identity WHERE request_id=?""", (ident,)).fetchone()
    return dict(row) if row else None


def queue_checkpoint_binding(identity):
    """Strip queue bookkeeping before exact checkpoint binding validation."""
    return {key: identity[key] for key in ("job_id", "namespace", "session_id", "spec_sha256", "created")}


def checkpoint_pause(path, ident, result, *, checkpoint_path=None, now=None):
    """Mark the same claimed row held only after durable checkpoint proof.

    The queue row is never moved to another ID.  If the checkpoint is still
    active, unknown, unpaused, or bound differently, the row remains claimed so
    the worker cannot reuse a stale pause or hide possible side effects.
    """
    if checkpoint_path is None:
        raise ValueError("checkpointed pause requires the exact checkpoint database")
    with closing(connect(path)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()
            identity = checkpoint_identity(db, ident)
            if identity is None:
                raise ValueError("unbound orders cannot use checkpoint-pause")
            if identity.get("request_id") != ident or identity.get("job_id") != ident:
                raise ValueError("checkpoint queue identity does not match the request row")
            if not row or row["state"] != "claimed":
                raise ValueError("No matching claimed task.")
            with closing(goal_checkpoint.connect_readonly(checkpoint_path)) as checkpoint:
                goal_checkpoint.validate_pause_hold(checkpoint, queue_checkpoint_binding(identity), session_id=identity["session_id"], now=now)
            if db.execute("""UPDATE owner_request SET state='checkpoint_paused',result=?
                    WHERE id=? AND state='claimed'""", (result, ident)).rowcount != 1:
                raise ValueError("No matching claimed task.")
            with closing(goal_checkpoint.connect_readonly(checkpoint_path)) as checkpoint:
                goal_checkpoint.validate_pause_hold(checkpoint, queue_checkpoint_binding(identity), session_id=identity["session_id"], now=now)
            db.commit()
        except Exception:
            db.rollback()
            raise


def checkpoint_instructions(job_id, session, steps=None, checkpoint_path=None, inbox_path=None, checkpoint_code=None):
    if not checkpoint_path or not inbox_path:
        raise ValueError("checkpointed instructions require absolute checkpoint and queue paths")
    code_dir = checkpoint_exec.require_code_dir(checkpoint_code)
    begin = checkpoint_exec.launcher_command(
        code_dir, "checkpoint", "--db", str(checkpoint_path), "--job", job_id,
        "--session", session, "--step", "STEP_ID", "--action", "begin")
    complete = checkpoint_exec.launcher_command(
        code_dir, "checkpoint", "--db", str(checkpoint_path), "--job", job_id,
        "--session", session, "--step", "STEP_ID", "--action", "complete",
        "--result-sha256", "RESULT_SHA256")
    hold = checkpoint_exec.launcher_command(
        code_dir, "requests", "--db", str(inbox_path), "--checkpoint-db", str(checkpoint_path),
        "checkpoint-pause", job_id)
    return ("\n\n[quiet-checkpoint-protocol]\n"
            "This work order is opt-in checkpointed. Use the exact local job identity; do not print checkpoint chatter unless paused or uncertain.\n"
            f"job_id={job_id} session_id={session}\n"
            + ("allowed_steps=" + ",".join(steps) + "\n" if steps else "")
            + "Before each indivisible step run exactly this command line:\n"
            + begin
            + "\nIf begin returns skipped_checkpointed, do not repeat that step. If it returns paused, stop starting additional work; report a concise checkpoint-paused note on stdin using exactly this command line:\n"
            + hold
            + "\nIf it returns ambiguous_active or refused_unknown, stop and report uncertainty; never blind-retry possible effects. "
            + "After the indivisible effect is durably complete, run the same fixed checkpoint launcher using exactly this command line:\n"
            + complete
            + "\nReplace RESULT_SHA256 with the digest of the step result. Use heartbeat only while legitimately inside that same active step. "
            + "If this same request ID is selected after a resume, take that same ID and continue from the next incomplete checkpoint; completed checkpoints are the only resume authority.")


def submit_checkpoint_order(path, checkpoint_path, owner_session, goal_session, original, task, steps, *, checkpoint_code=None):
    """Register an immutable job first, then enqueue an instrumented order with the same ID.

    ``owner_session`` is the QQ/readback conversation stored on owner_request;
    ``goal_session`` is the exact background Devin CLI session used for control.
    The queue row and its structured checkpoint identity are committed in one
    queue transaction.  A crash before that commit can leave an orphan checkpoint
    registration, but no dispatchable row; that is deliberate fail-closed behavior.
    """
    code_dir = checkpoint_exec.require_code_dir(checkpoint_code)
    ident = uuid4().hex
    with closing(goal_checkpoint.connect(checkpoint_path)) as checkpoint:
        goal_checkpoint.register_job(checkpoint, ident, goal_session, steps)
        identity = goal_checkpoint.identity_binding(checkpoint, ident, session_id=goal_session)
    instrumented = task + checkpoint_instructions(
        ident, goal_session, steps, checkpoint_path, path, code_dir)
    with closing(connect(path)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO owner_request VALUES(?,?,?,?, 'queued', NULL, ?)",
                       (ident, owner_session, original, instrumented, int(time.time())))
            db.execute("INSERT INTO checkpoint_order_identity VALUES(?,?,?,?,?,?)",
                       (ident, ident, identity["namespace"], identity["session_id"], identity["spec_sha256"], identity["created"]))
            db.commit()
        except Exception:
            db.rollback()
            raise
    return ident


def validate_checkpoint_claim(identity, checkpoint_path, now=None):
    with closing(goal_checkpoint.connect_readonly(checkpoint_path)) as checkpoint:
        goal_checkpoint.validate_claimable_binding(
            checkpoint, queue_checkpoint_binding(identity), session_id=identity["session_id"], now=now)


def take_request(path, ident, *, checkpoint_path=None, now=None):
    """Atomically claim one exact queue row, with checkpoint validation when bound.

    The queue update itself is serialized by BEGIN IMMEDIATE and cannot be won by
    two workers.  SQLite cannot make the separate checkpoint and queue stores one
    atomic transaction for this process without write coupling, so validation is
    deliberately conservative: any held, active, unknown or mismatched checkpoint
    refuses before the queue update, and begin_step remains the final authority
    before any real side effect.
    """
    with closing(connect(path)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT original,task,state FROM owner_request WHERE id=?", (ident,)).fetchone()
            if not row:
                raise ValueError("Already claimed or unavailable. Inspect the actual outcome before retrying.")
            identity = checkpoint_identity(db, ident)
            if identity is not None and (identity.get("request_id") != ident or identity.get("job_id") != ident):
                raise ValueError("checkpoint queue identity does not match the request row")
            if identity is None:
                if row["state"] != "queued":
                    raise ValueError("Already claimed or unavailable. Inspect the actual outcome before retrying.")
                claimable_from = "queued"
            else:
                if row["state"] not in ("queued", "checkpoint_paused"):
                    raise ValueError("Already claimed or unavailable. Inspect the actual outcome before retrying.")
                if checkpoint_path is None:
                    raise ValueError("checkpointed order claim requires the exact checkpoint database")
                validate_checkpoint_claim(identity, checkpoint_path, now=now)
                claimable_from = row["state"]
            if db.execute("UPDATE owner_request SET state='claimed' WHERE id=? AND state=?",
                          (ident, claimable_from)).rowcount != 1:
                raise ValueError("Already claimed or unavailable. Inspect the actual outcome before retrying.")
            if identity is not None:
                # Close most of the two-store race window before committing the
                # queue claim.  A pause can still land immediately after commit;
                # begin_step remains the mandatory final no-side-effect gate.
                validate_checkpoint_claim(identity, checkpoint_path, now=now)
            db.commit()
            result = {"original": row["original"], "task": row["task"]}
            if identity is not None:
                result["checkpoint_resumed"] = claimable_from == "checkpoint_paused"
            return result
        except Exception:
            db.rollback()
            raise


def recent(path, session):
    with closing(connect(path)) as db:
        rows = [dict(row) for row in db.execute("""SELECT id,task,state,result FROM owner_request
            WHERE session=? ORDER BY rowid DESC LIMIT 3""", (session,))]
        for row in rows:
            row["task"] = redact_checkpoint_session(row.get("task"))
        return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path,
                        default=os.environ.get("PA_GOAL_INBOX") or Path.cwd().parent/"qq-inbox"/"requests.sqlite")
    parser.add_argument("--checkpoint-db", type=Path)
    parser.add_argument("--checkpoint-code")
    parser.add_argument("--owner-session")
    parser.add_argument("--goal-session")
    parser.add_argument("--original")
    parser.add_argument("--task")
    parser.add_argument("--steps", help="comma-separated immutable checkpoint step IDs")
    parser.add_argument("action", choices=("pending", "take", "finish", "failed", "checkpoint-pause", "submit-checkpoint"))
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    if args.action == "submit-checkpoint":
        if not (args.checkpoint_db and args.owner_session and args.goal_session and args.original and args.task and args.steps):
            parser.error("submit-checkpoint requires --checkpoint-db, --owner-session, --goal-session, --original, --task and --steps")
        try:
            ident = submit_checkpoint_order(args.db, args.checkpoint_db, args.owner_session, args.goal_session,
                                            args.original, args.task, args.steps.split(","),
                                            checkpoint_code=args.checkpoint_code)
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.exit(1, "checkpoint submission failed: " + str(exc) + "\n")
        print(json.dumps({"id": ident, "state": "queued"}))
        return
    if args.action == "pending":
        with closing(connect(args.db)) as db:
            rows = db.execute("SELECT id,state FROM owner_request WHERE state IN ('queued','claimed','checkpoint_paused') ORDER BY rowid")
            print(json.dumps([dict(row) for row in rows]))
        return
    if args.action == "take":
        try:
            row = take_request(args.db, args.id, checkpoint_path=args.checkpoint_db)
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.exit(1, str(exc) + "\n")
        print(json.dumps(row, ensure_ascii=False))
        return
    result = sys.stdin.buffer.read(2401)
    if not result.strip() or len(result) > 2400:
        parser.error("provide a concise result on stdin, up to 2400 bytes")
    try:
        if args.action == "checkpoint-pause":
            checkpoint_pause(args.db, args.id, result.decode().strip(), checkpoint_path=args.checkpoint_db)
        else:
            state = "done" if args.action == "finish" else "failed"
            with closing(connect(args.db)) as db, db:
                if db.execute("""UPDATE owner_request SET state=?,result=?
                        WHERE id=? AND state='claimed'""", (state, result.decode().strip(), args.id)).rowcount != 1:
                    parser.exit(1, "No matching claimed task.\n")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
