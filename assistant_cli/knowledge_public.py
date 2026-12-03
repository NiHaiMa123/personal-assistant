"""Review queued release and plan questions against fixed anonymous official sources."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from . import knowledge_replay, knowledge_terms
from .backup import on_recovery_hold
from .knowledge_review import SIGNAL_PRIORITY
from .public_brief import fetch_release, release_evidence


RELEASE_PAIR = ("codex-stable-release", "latest")
RELEASE_PAIRS = {"codex": RELEASE_PAIR, "gemini-cli": ("gemini-cli-stable-release", "latest")}
PUBLIC_PAIRS = {**RELEASE_PAIRS, **knowledge_terms.PAIRS}


def enqueue_due(db, product, now, max_age):
    """Seed one release baseline or one age-based verification of known terms."""
    if type(max_age) is not int or max_age < 1:
        raise ValueError("maximum age must be a positive number of seconds")
    pair = PUBLIC_PAIRS[product]
    db.execute("BEGIN IMMEDIATE")
    with db:
        if on_recovery_hold(db):
            return False
        if product in knowledge_terms.PAIRS:
            last = db.execute("SELECT checked_at FROM public_plan_check WHERE product=?", (product,)).fetchone()
        else:
            last = db.execute("""SELECT j.completed FROM knowledge_job j
                JOIN public_release_check c ON c.job_id=j.id WHERE j.topic=? AND j.version=?
                ORDER BY j.id DESC LIMIT 1""", pair).fetchone()
        if last is None and product not in RELEASE_PAIRS:
            return False
        if last is not None and now - last[0] < max_age:
            return False
        # A running lookup, a retryable lease or an eligible normal question
        # already covers this product. Leave its evidence membership intact.
        work = db.execute("""SELECT 1 FROM knowledge_job WHERE topic=? AND version=? AND completed IS NULL
            UNION ALL SELECT 1 FROM knowledge_evidence WHERE topic=? AND version=?
            AND job_id IS NULL AND observed<=? LIMIT 1""", (*pair, *pair, now)).fetchone()
        if work:
            return False
        db.execute("""INSERT INTO knowledge_evidence(evidence_id,topic,version,signal,priority,observed)
            VALUES(?,?,?,'verification_due',?,?)""",
            ("refresh-"+uuid4().hex, *pair, max(SIGNAL_PRIORITY.values())+1, now if last is None else last[0]+max_age))
        return True


def run_one(db, *, fetch=None, clock=time.time, product="codex", max_age=None):
    if max_age is not None:
        enqueue_due(db, product, int(clock()), max_age)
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
        if product in knowledge_terms.PAIRS:
            return knowledge_terms.review(db, clock=clock, fetch=fetch, product=product)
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
    parser.add_argument("--product", choices=PUBLIC_PAIRS, default="codex")
    parser.add_argument("--max-age-seconds", type=int, help="also recheck previously observed sources of this age")
    parser.add_argument("command", choices=("review", "review-all", "show"))
    args = parser.parse_args(argv)
    if args.max_age_seconds is not None and (args.max_age_seconds < 1 or args.command == "show"):
        parser.error("--max-age-seconds needs a positive interval and a review command")
    with closing(sqlite3.connect(args.db, timeout=10)) as db:
        knowledge_replay.init(db)
        if args.command == "show":
            record = (knowledge_terms.latest(db, args.product) if args.product in knowledge_terms.PAIRS
                      else latest(db, args.product))
            print(json.dumps(record, ensure_ascii=False))
            return 0
        products = PUBLIC_PAIRS if args.command == "review-all" else (args.product,)
        failed = False
        for product in products:
            result = run_one(db, product=product, max_age=args.max_age_seconds)
            failed |= result["status"] in ("lost_claim", "retry_pending")
            print(json.dumps({"product": product, "status": result["status"],
                              "change_preview": result.get("change_preview", False)}))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
