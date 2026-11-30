"""Assemble a dialogue turn with optional fixed, anonymous public release lookup."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime
from functools import partial
from http.client import HTTPException
from pathlib import Path
import sqlite3
import time

from .__main__ import connect, state_path
from .context import build_context, encode
from .backup import on_recovery_hold
from .dialogue_policy import plan_turn
from .profile import packet
from .public_brief import BEIJING, RELEASE_SOURCES, fetch_release, release_evidence
from . import knowledge_queue, knowledge_replay
from .knowledge_public import RELEASE_PAIRS, latest
from .release_followup import pending, supersede


def memory_reply(db, scope, query, context, now, *, compare=False):
    rows = context["evidence"]
    if not rows:
        text = ("这条记录超出了本轮读取长度。" if context["status"] == "budget_exceeded"
                else "这个项目里还没有查到对应的记录。")
        return {"text": text, "citations": []}
    if len(rows) != 1 or context["omitted"]:
        keys = list(dict.fromkeys(r["key"] for r in rows))
        return {"text": "查到了多条记录。你想查哪一条？", "keys": keys, "citations": []}
    current = rows[0]
    cited = [current]
    text = current["value"]
    if compare:
        prior = build_context(db, scope=scope, query=query, now=now, focus=current["key"],
                              prior=True, prior_kind=current["kind"])
        if prior["evidence"]:
            previous = prior["evidence"][0]
            cited.append(previous)
            text = f"之前记的是“{previous['value']}”，现在记的是“{current['value']}”。"
        else:
            text = f"当前记录是“{current['value']}”。我没有查到可对照的上一版。"
    return {"text": text, "citations": [{k: r[k] for k in ("id", "since", "source")} for r in cited]}


def prepare(db, profile_db, *, scope, topic, query, now, release_lookup=None,
            review_db=None, review_id=None, observed=None, release_product="codex", focus=None, **signals):
    if on_recovery_hold(db):
        return {"status": "recovery_hold"}
    plan = plan_turn(**signals)
    result = {
        "plan": plan,
        "memory": build_context(db, scope=scope, query=query, now=now, focus=focus,
                                compare_current=signals["intent"] == "recall_change"),
        "profile": packet(profile_db, scope=scope, topic=topic, now=now,
                          max_bytes=plan["memory_budget_bytes"]),
    }
    if signals["intent"] in ("recall", "recall_change"):
        result["answer"] = memory_reply(db, scope, query, result["memory"], now,
                                        compare=signals["intent"] == "recall_change")
    if review_db is not None:
        knowledge_replay.init(review_db)
    if plan["search"] and release_lookup is not None:
        name, _ = RELEASE_SOURCES[release_product]
        preceding = latest(review_db, release_product) if review_db is not None else None
        # This callable accepts no personal query, memory, topic or profile.
        try:
            tag, url, published = release_evidence(release_lookup(), datetime.fromtimestamp(now, BEIJING), release_product)
            result["public_answer"] = {"status": "confirmed", "source": url,
                "text": f"{name} 最新稳定版是 {tag}，发布于北京时间 {published.astimezone(BEIJING):%Y-%m-%d}。"}
            if preceding and preceding["tag"] != tag:
                supersede(db, scope, topic, release_product, preceding["check_id"])
        except (OSError, ValueError, HTTPException):
            result["public_answer"] = {"status": "unverified", "text": f"这次没能核实 {name} 的最新稳定版。"}
            if review_db is not None and review_id is not None:
                if on_recovery_hold(review_db):
                    result["review"] = "recovery_hold"
                else:
                    review_topic, version = RELEASE_PAIRS[release_product]
                    inserted = knowledge_queue.enqueue(review_db, evidence_id=review_id,
                        topic=review_topic, version=version,
                        signal="missing_source", observed=observed)
                    result["review"] = "queued" if inserted else "already_recorded"
    if (review_db is not None and release_lookup is not None and
            (signals["asks_no_search"] or result.get("public_answer", {}).get("status") == "unverified")):
        previous = latest(review_db, release_product)
        if previous and previous["checked_at"] <= now:
            name, _ = RELEASE_SOURCES[release_product]
            checked = datetime.fromtimestamp(previous["checked_at"], BEIJING)
            result["previous_public_check"] = {
                "text": f"北京时间 {checked:%Y-%m-%d %H:%M} 核验时，{name} 的稳定版是 {previous['tag']}。",
                **previous}
    if review_db is not None:
        updates = pending(db, review_db, scope, topic, now)
        if result.get("public_answer", {}).get("status") == "confirmed":
            # A direct answer takes precedence over a potentially older check.
            for item in updates:
                if item["product"] == release_product and item["citations"][0]["url"] == result["public_answer"]["source"]:
                    result["public_answer"]["followup_token"] = item["token"]
            updates = [item for item in updates if item["product"] != release_product]
        if updates:
            result["release_followups"] = updates
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "topic", "query"):
        parser.add_argument(name)
    parser.add_argument("--intent", default="unknown")
    parser.add_argument("--focus", help="known memory key for an explicit comparison")
    lookups = parser.add_mutually_exclusive_group()
    lookups.add_argument("--lookup-codex-release", dest="release_product", action="store_const", const="codex",
                        help="allow the fixed public release lookup when the turn calls for research")
    lookups.add_argument("--lookup-release", dest="release_product", choices=RELEASE_SOURCES)
    parser.add_argument("--knowledge-db", type=Path, help="queue an unresolved release query in this store")
    parser.add_argument("--review-id", help="stable sanitized ID of the originating evidence")
    parser.add_argument("--observed", type=int, help="original evidence timestamp")
    for name in ("explicit-search", "asks-no-search", "needs-current", "uncertain-fact", "sensitive"):
        parser.add_argument("--" + name, action="store_true")
    args = vars(parser.parse_args(argv))
    product = args.pop("release_product")
    lookup = partial(fetch_release, product) if product else None
    queue_path, review_id, observed = (args.pop(k) for k in ("knowledge_db", "review_id", "observed"))
    if (review_id is not None or observed is not None) and (
            lookup is None or queue_path is None or not review_id or observed is None):
        parser.error("enqueuing needs a release source, --knowledge-db, --review-id and --observed")
    path = state_path()
    with ExitStack() as stack:
        db = stack.enter_context(closing(connect(path)))
        profiles = stack.enter_context(closing(connect(path.with_name("profile.sqlite3"))))
        review_db = stack.enter_context(closing(sqlite3.connect(queue_path))) if queue_path else None
        print(encode(prepare(db, profiles, now=int(time.time()), release_lookup=lookup, review_db=review_db,
                             review_id=review_id, observed=observed, release_product=product or "codex", **args)))


if __name__ == "__main__":
    main()
