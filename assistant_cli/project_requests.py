"""Owner work orders shared by QQ and the ongoing project Goal."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4


def connect(path):
    db = sqlite3.connect(path, timeout=4)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS owner_request(
        id TEXT PRIMARY KEY, session TEXT NOT NULL, original TEXT NOT NULL,
        task TEXT NOT NULL, state TEXT NOT NULL, result TEXT, created INTEGER NOT NULL
    )""")
    return db


def submit(path, session, original, task):
    ident = uuid4().hex
    with closing(connect(path)) as db, db:
        db.execute("INSERT INTO owner_request VALUES(?,?,?,?, 'queued', NULL, ?)",
                   (ident, session, original, task, int(time.time())))
    return ident


def recent(path, session):
    with closing(connect(path)) as db:
        return [dict(row) for row in db.execute("""SELECT id,task,state,result FROM owner_request
            WHERE session=? ORDER BY rowid DESC LIMIT 3""", (session,))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path,
                        default=os.environ.get("PA_GOAL_INBOX") or Path.cwd().parent/"qq-inbox"/"requests.sqlite")
    parser.add_argument("action", choices=("pending", "take", "finish", "failed"))
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    with closing(connect(args.db)) as db, db:
        if args.action == "pending":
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
            state = "done" if args.action == "finish" else "failed"
            if db.execute("""UPDATE owner_request SET state=?,result=?
                    WHERE id=? AND state='claimed'""", (state, result.decode().strip(), args.id)).rowcount != 1:
                parser.exit(1, "No matching claimed task.\n")


if __name__ == "__main__":
    main()
