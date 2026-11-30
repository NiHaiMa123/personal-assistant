"""Assemble a dialogue turn with optional fixed, anonymous public release lookup."""

import argparse
from contextlib import closing
from datetime import datetime
from http.client import HTTPException
import time

from .__main__ import connect, state_path
from .context import build_context, encode
from .backup import on_recovery_hold
from .dialogue_policy import plan_turn
from .profile import packet
from .public_brief import BEIJING, fetch_release, release_evidence


def prepare(db, profile_db, *, scope, topic, query, now, release_lookup=None, **signals):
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
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "topic", "query"):
        parser.add_argument(name)
    parser.add_argument("--intent", default="unknown")
    parser.add_argument("--lookup-codex-release", action="store_true",
                        help="allow the fixed public release lookup when the turn calls for research")
    for name in ("explicit-search", "asks-no-search", "needs-current", "uncertain-fact", "sensitive"):
        parser.add_argument("--" + name, action="store_true")
    args = vars(parser.parse_args(argv))
    lookup = fetch_release if args.pop("lookup_codex_release") else None
    path = state_path()
    with closing(connect(path)) as db, closing(connect(path.with_name("profile.sqlite3"))) as profiles:
        print(encode(prepare(db, profiles, now=int(time.time()), release_lookup=lookup, **args)))


if __name__ == "__main__":
    main()
