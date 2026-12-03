"""Owner work orders shared by QQ and the ongoing project Goal."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import shlex
import sys
import time
from uuid import uuid4

from . import goal_checkpoint


def connect(path):
    db = sqlite3.connect(path, timeout=4)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS owner_request(
        id TEXT PRIMARY KEY, session TEXT NOT NULL, original TEXT NOT NULL,
        task TEXT NOT NULL, state TEXT NOT NULL, result TEXT, created INTEGER NOT NULL
    )""")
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


def checkpoint_pause(path, ident, result):
    with closing(connect(path)) as db, db:
        if db.execute("""UPDATE owner_request SET state='checkpoint_paused',result=?
                WHERE id=? AND state='claimed'""", (result, ident)).rowcount != 1:
            raise ValueError("No matching claimed task.")


def requeue_checkpoint(path, ident):
    """Return one checkpoint-paused opt-in order to the same queue identity."""
    with closing(connect(path)) as db, db:
        return db.execute("""UPDATE owner_request SET state='queued'
            WHERE id=? AND state='checkpoint_paused'""", (ident,)).rowcount


def checkpoint_instructions(job_id, session, steps=None, checkpoint_path=None, inbox_path=None):
    database = (" --db " + shlex.quote(str(checkpoint_path))) if checkpoint_path else ""
    inbox = (" --db " + shlex.quote(str(inbox_path))) if inbox_path else ""
    return ("\n\n[quiet-checkpoint-protocol]\n"
            "This work order is opt-in checkpointed. Use the exact local job identity; do not print checkpoint chatter unless paused or uncertain.\n"
            f"job_id={job_id} session_id={session}\n"
            + ("allowed_steps=" + ",".join(steps) + "\n" if steps else "")
            + "Before each indivisible step run: python3 -m assistant_cli.goal_checkpoint"
            + database
            + f" --job {job_id} --session {shlex.quote(session)} --step STEP_ID --action begin. "
            + "If begin returns skipped_checkpointed, do not repeat that step. If it returns paused, stop starting additional work; report a concise checkpoint-paused note on stdin to python3 -m assistant_cli.project_requests"
            + inbox
            + " checkpoint-pause "
            + job_id
            + ". If it returns ambiguous_active or refused_unknown, stop and report uncertainty; never blind-retry possible effects. "
            + "After the indivisible effect is durably complete, run the same module with --action complete and a SHA-256 digest of the step result. Use heartbeat only while legitimately inside that same active step. "
            + "If this same request ID is requeued after a resume, take that same ID and continue from the next incomplete checkpoint; completed checkpoints are the only resume authority.")


def submit_checkpoint_order(path, checkpoint_path, owner_session, goal_session, original, task, steps):
    """Register an immutable job first, then enqueue an instrumented order with the same ID.

    ``owner_session`` is the QQ/readback conversation stored on owner_request;
    ``goal_session`` is the exact background Devin CLI session used for control.
    """
    ident = uuid4().hex
    with closing(goal_checkpoint.connect(checkpoint_path)) as checkpoint:
        goal_checkpoint.register_job(checkpoint, ident, goal_session, steps)
    return submit(path, owner_session, original,
                  task + checkpoint_instructions(ident, goal_session, steps, checkpoint_path, path), ident=ident)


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
    parser.add_argument("--owner-session")
    parser.add_argument("--goal-session")
    parser.add_argument("--original")
    parser.add_argument("--task")
    parser.add_argument("--steps", help="comma-separated immutable checkpoint step IDs")
    parser.add_argument("action", choices=("pending", "take", "finish", "failed", "checkpoint-pause", "submit-checkpoint"))
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    with closing(connect(args.db)) as db, db:
        if args.action == "submit-checkpoint":
            if not (args.checkpoint_db and args.owner_session and args.goal_session and args.original and args.task and args.steps):
                parser.error("submit-checkpoint requires --checkpoint-db, --owner-session, --goal-session, --original, --task and --steps")
            ident = submit_checkpoint_order(args.db, args.checkpoint_db, args.owner_session, args.goal_session, args.original,
                                            args.task, args.steps.split(","))
            print(json.dumps({"id": ident, "state": "queued"}))
        elif args.action == "pending":
            rows = db.execute("SELECT id,state FROM owner_request WHERE state IN ('queued','claimed') ORDER BY rowid")
            print(json.dumps([dict(row) for row in rows]))
        elif args.action == "take":
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE owner_request SET state='claimed' WHERE id=? AND state='queued'", (args.id,)).rowcount != 1:
                parser.exit(1, "Already claimed or unavailable. Inspect the actual outcome before retrying.\n")
            row = db.execute("SELECT original,task FROM owner_request WHERE id=?", (args.id,)).fetchone()
            print(json.dumps(dict(row), ensure_ascii=False))
        else:
            result = sys.stdin.buffer.read(2401)
            if not result.strip() or len(result) > 2400:
                parser.error("provide a concise result on stdin, up to 2400 bytes")
            if args.action == "checkpoint-pause":
                if db.execute("""UPDATE owner_request SET state='checkpoint_paused',result=?
                        WHERE id=? AND state='claimed'""", (result.decode().strip(), args.id)).rowcount != 1:
                    parser.exit(1, "No matching claimed task.\n")
            else:
                state = "done" if args.action == "finish" else "failed"
                if db.execute("""UPDATE owner_request SET state=?,result=?
                        WHERE id=? AND state='claimed'""", (state, result.decode().strip(), args.id)).rowcount != 1:
                    parser.exit(1, "No matching claimed task.\n")


if __name__ == "__main__":
    main()
