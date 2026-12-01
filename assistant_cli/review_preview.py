"""Inspect reminder previews without sending or logging private records."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
import time

from .__main__ import connect, state_path
from .tasks import init, sweep


def review(db, now):
    unknown = int(
        db.execute(
            "SELECT COUNT(*) FROM task_reminder WHERE state = ?",
            ("unknown",),
        ).fetchone()[0]
    )
    recovery_hold = bool(
        db.execute(
            "SELECT EXISTS(SELECT 1 FROM recovery_guard)"
        ).fetchone()[0]
    )
    if recovery_hold:
        eligible = 0
    else:
        eligible = len(sweep(db, now))
    return {
        "eligible": eligible,
        "unknown": unknown,
        "recovery_hold": recovery_hold,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Emit a JSON aggregate of review preview state."
    )
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.db:
            from .reminder_tool import connect_tasks
            db = connect_tasks(args.db)
        else:
            db = connect(state_path())
        try:
            init(db)
            aggregate = review(db, int(time.time()))
        finally:
            db.close()
        print(json.dumps(aggregate, separators=(",", ":")))
    except (OSError, sqlite3.Error, ValueError):
        print("error: review preview failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
