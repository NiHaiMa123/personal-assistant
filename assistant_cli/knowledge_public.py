"""Review queued release questions against fixed anonymous upstream APIs."""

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
from .public_brief import RELEASE_SOURCES, fetch_release, release_evidence


RELEASE_PAIR = ("codex-stable-release", "latest")
RELEASE_PAIRS = {"codex": RELEASE_PAIR, "gemini-cli": ("gemini-cli-stable-release", "latest")}


def run_one(db, *, fetch=None, clock=time.time, product="codex"):
    def lookup(topic, version):
        row = fetch_release(product) if fetch is None else fetch()
        tag, url, published = release_evidence(row, datetime.fromtimestamp(clock(), timezone.utc), product)
        return [{"topic": topic, "version": version, "kind": "official", "finding": tag,
                 "url": url, "published": int(published.timestamp())}]
    def record_check(db, job_id, sources, now):
        # The latest-release endpoint can point back to an older release.
        # Use exactly the release returned by this request.
        row, = sources
        if row["published"] > now:
            raise ValueError("release is in the future")
        db.execute("INSERT INTO public_release_check VALUES(?,?,?,?)",
                   (job_id, row["finding"], row["url"], row["published"]))
        return "confirmed", row["finding"], [{k: row[k] for k in ("url", "kind", "published")}]
    try:
        return knowledge_replay.review_once(db, lookup, clock=clock, pair=RELEASE_PAIRS[product],
                                            resolve_checked=record_check)
    except (ValueError, OSError, HTTPException):
        # The failed attempt retains its immutable membership for lease recovery.
        return {"status": "retry_pending"}


def latest(db, product="codex"):
    if on_recovery_hold(db):
        return None
    row = db.execute("""SELECT c.tag, c.url, c.published, j.completed, j.id
        FROM knowledge_result r JOIN knowledge_job j ON j.id=r.job_id
        LEFT JOIN public_release_check c ON c.job_id=j.id
        WHERE r.topic=? AND r.version=? ORDER BY r.job_id DESC LIMIT 1""", RELEASE_PAIRS[product]).fetchone()
    if not row or row[0] is None:
        return None
    return {"tag": row[0], "citations": [{"url": row[1], "published": row[2], "kind": "official"}],
            "checked_at": row[3], "check_id": row[4]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--product", choices=RELEASE_SOURCES, default="codex")
    parser.add_argument("command", choices=("review", "review-all", "show"))
    args = parser.parse_args(argv)
    with closing(sqlite3.connect(args.db, timeout=10)) as db:
        knowledge_replay.init(db)
        if args.command == "show":
            print(json.dumps(latest(db, args.product), ensure_ascii=False))
            return 0
        products = RELEASE_SOURCES if args.command == "review-all" else (args.product,)
        failed = False
        for product in products:
            result = run_one(db, product=product)
            failed |= result["status"] in ("lost_claim", "retry_pending")
            print(json.dumps({"product": product, "status": result["status"],
                              "change_preview": result.get("change_preview", False)}))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
