"""Inspect or reconcile one daily digest attempt against operator-verified evidence."""

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3


def record_result(db, day, attempted, outcome, reference):
    if outcome not in {"accepted", "not_delivered"} or not isinstance(reference, str) or not (
        1 <= len(reference.strip()) <= 256 and len(reference) <= 256 and reference.isprintable()
    ):
        raise ValueError("expected a verified outcome and a short provider reference")
    with db:
        return db.execute("""UPDATE digest_delivery SET state=?, receipt=?
            WHERE day=? AND attempted=? AND state='unknown'""",
            (outcome, reference, day, attempted)).rowcount == 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("day", type=date.fromisoformat)
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("status")
    mark = cmd.add_parser("record")
    mark.add_argument("attempted", help="exact timestamp returned by status")
    mark.add_argument("outcome", choices=("accepted", "not_delivered"))
    mark.add_argument("--reference", required=True)
    args = parser.parse_args(argv)
    day = args.day.isoformat()
    try:
        mode = "ro" if args.command == "status" else "rw"
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=" + mode, uri=True)) as db:
            if args.command == "status":
                row = db.execute("SELECT state, attempted FROM digest_delivery WHERE day=?", (day,)).fetchone()
                result = {"state": row[0], "attempted": row[1]} if row else {"state": "missing"}
            else:
                result = {"updated": record_result(db, day, args.attempted, args.outcome, args.reference)}
    except (ValueError, sqlite3.Error):
        parser.exit(2, "digest reconciliation failed\n")
    print(json.dumps(result))
    return int(result.get("updated") is False)


if __name__ == "__main__":
    raise SystemExit(main())
