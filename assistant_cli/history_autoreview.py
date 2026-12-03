"""Automatically transfer authorized history signals and review one public batch."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from . import conversation_evidence, knowledge_replay
from .knowledge_review import review_category


def transfer_pending(private_db, public_db, *, grant_id=None, clock=time.time):
    """Publish all currently eligible opaque IDs without exposing private text."""
    now = int(clock())
    if grant_id is None:
        grants = [row[0] for row in private_db.execute(
            "SELECT id FROM evidence_grant WHERE until>? ORDER BY rowid", (now,))]
    else:
        grants = [grant_id]
    moved = 0
    for ident in grants:
        moved += conversation_evidence.enqueue_pending(private_db, public_db, ident, clock=clock)
    return {"grants": len(grants), "transferred": moved}


def run_once(private_db, public_db, lookup, *, grant_id=None, pair=None, clock=time.time):
    """Transfer pending history signals, then resolve at most one leased batch."""
    conversation_evidence.init(private_db)
    knowledge_replay.init(public_db)
    transferred = transfer_pending(private_db, public_db, grant_id=grant_id, clock=clock)
    try:
        review = knowledge_replay.review_once(public_db, lookup, clock=clock, pair=pair)
    except (OSError, TimeoutError):
        # The immutable evidence membership remains leased and can be retried.
        review = {"status": "retry_pending"}
    category = review_category(review.get("status"))
    if category and "assessment" not in review:
        review["assessment"] = category
    return {**transferred, "review": review}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-db", type=Path, required=True)
    parser.add_argument("--knowledge-db", type=Path, required=True)
    parser.add_argument("--grant", help="process only this authorization; omitted means every active grant")
    parser.add_argument("--catalog", type=Path, help="offline public-source catalog JSON")
    parser.add_argument("--pair", nargs=2, metavar=("TOPIC", "VERSION"), help="review only this topic/version")
    args = parser.parse_args(argv)
    try:
        if args.private_db.exists() and args.knowledge_db.exists() and args.private_db.samefile(args.knowledge_db):
            raise ValueError("private evidence and public queue need separate databases")
        rows = knowledge_replay.read_catalog(args.catalog) if args.catalog else []
        def lookup(topic, version):
            return (row for row in rows if (row["topic"], row["version"]) == (topic, version))
        with closing(sqlite3.connect(args.private_db, timeout=10)) as private_db, \
                closing(sqlite3.connect(args.knowledge_db, timeout=10)) as public_db:
            result = run_once(private_db, public_db, lookup, grant_id=args.grant, pair=args.pair)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return int(result["review"]["status"] in ("lost_claim", "retry_pending"))


if __name__ == "__main__":
    raise SystemExit(main())
