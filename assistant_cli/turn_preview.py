"""Assemble a dialogue turn with optional fixed, anonymous public release lookup."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
import sqlite3
import time

from .__main__ import connect, state_path
from .context import build_context, encode
from .backup import on_recovery_hold
from .dialogue_policy import plan_turn
from .profile import packet
from .public_brief import BEIJING, fetch_release, release_evidence
from . import knowledge_queue, knowledge_replay
from .knowledge_public import RELEASE_PAIR


def prepare(db, profile_db, *, scope, topic, query, now, release_lookup=None,
            review_db=None, review_id=None, observed=None, **signals):
    if on_recovery_hold(db):
        return {"status": "recovery_hold"}
    plan = plan_turn(**signals)
    result = {
        "plan": plan,
        "memory": build_context(db, scope=scope, query=query, now=now),
        "profile": packet(profile_db, scope=scope, topic=topic, now=now,
                          max_bytes=plan["memory_budget_bytes"]),
    }
    if plan["search"] and release_lookup is not None:
        # This callable accepts no personal query, memory, topic or profile.
        try:
            tag, url, published = release_evidence(release_lookup(), datetime.fromtimestamp(now, BEIJING))
            result["public_answer"] = {"status": "confirmed", "source": url,
                "text": f"Codex 最新稳定版是 {tag}，发布于北京时间 {published.astimezone(BEIJING):%Y-%m-%d}。"}
        except (OSError, ValueError, HTTPException):
            result["public_answer"] = {"status": "unverified", "text": "这次没能核实 Codex 的最新稳定版。"}
            if review_db is not None:
                knowledge_replay.init(review_db)
                if on_recovery_hold(review_db):
                    result["review"] = "recovery_hold"
                else:
                    inserted = knowledge_queue.enqueue(review_db, evidence_id=review_id,
                        topic=RELEASE_PAIR[0], version=RELEASE_PAIR[1],
                        signal="missing_source", observed=observed)
                    result["review"] = "queued" if inserted else "already_recorded"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "topic", "query"):
        parser.add_argument(name)
    parser.add_argument("--intent", default="unknown")
    parser.add_argument("--lookup-codex-release", action="store_true",
                        help="allow the fixed public release lookup when the turn calls for research")
    parser.add_argument("--knowledge-db", type=Path, help="queue an unresolved release query in this store")
    parser.add_argument("--review-id", help="stable sanitized ID of the originating evidence")
    parser.add_argument("--observed", type=int, help="original evidence timestamp")
    for name in ("explicit-search", "asks-no-search", "needs-current", "uncertain-fact", "sensitive"):
        parser.add_argument("--" + name, action="store_true")
    args = vars(parser.parse_args(argv))
    lookup = fetch_release if args.pop("lookup_codex_release") else None
    queue_path, review_id, observed = (args.pop(k) for k in ("knowledge_db", "review_id", "observed"))
    if any(v is not None for v in (queue_path, review_id, observed)) and (
            lookup is None or queue_path is None or not review_id or observed is None):
        parser.error("deferred review needs --lookup-codex-release, --knowledge-db, --review-id and --observed")
    path = state_path()
    with ExitStack() as stack:
        db = stack.enter_context(closing(connect(path)))
        profiles = stack.enter_context(closing(connect(path.with_name("profile.sqlite3"))))
        review_db = stack.enter_context(closing(sqlite3.connect(queue_path))) if queue_path else None
        print(encode(prepare(db, profiles, now=int(time.time()), release_lookup=lookup, review_db=review_db,
                             review_id=review_id, observed=observed, **args)))


if __name__ == "__main__":
    main()
