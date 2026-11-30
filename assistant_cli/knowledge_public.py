"""Review one queued Codex release question using the anonymous upstream release API."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import sqlite3
import time

from . import knowledge_replay
from .backup import on_recovery_hold
from .public_brief import fetch_release, release_evidence


RELEASE_PAIR = ("codex-stable-release", "latest")


def run_one(db, *, fetch=fetch_release, clock=time.time):
    def lookup(topic, version):
        tag, url, published = release_evidence(fetch(), datetime.fromtimestamp(clock(), timezone.utc))
        return [{"topic": topic, "version": version, "kind": "official", "finding": tag,
                 "url": url, "published": int(published.timestamp())}]
    try:
        return knowledge_replay.review_once(db, lookup, clock=clock, pair=RELEASE_PAIR)
    except (ValueError, OSError, HTTPException):
        # The failed attempt retains its immutable membership for lease recovery.
        return {"status": "retry_pending"}


def latest(db):
    if on_recovery_hold(db):
        return None
    row = db.execute("""SELECT status, finding, citations, completed
        FROM knowledge_result r JOIN knowledge_job j ON j.id=r.job_id
        WHERE r.topic=? AND r.version=? ORDER BY r.job_id DESC LIMIT 1""", RELEASE_PAIR).fetchone()
    if not row or row[0] != "confirmed":
        return None
    return {"tag": row[1], "citations": json.loads(row[2]), "checked_at": row[3]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("command", choices=("review", "show"))
    args = parser.parse_args(argv)
    with closing(sqlite3.connect(args.db, timeout=10)) as db:
        knowledge_replay.init(db)
        if args.command == "show":
            print(json.dumps(latest(db), ensure_ascii=False))
            return 0
        result = run_one(db)
    print(json.dumps({"status": result["status"], "change_preview": result.get("change_preview", False)}))
    return int(result["status"] in ("lost_claim", "retry_pending"))


if __name__ == "__main__":
    raise SystemExit(main())
