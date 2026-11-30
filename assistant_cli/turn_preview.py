"""Assemble an offline dialogue turn using local evidence and search policy."""

import argparse
from contextlib import closing
import time

from .__main__ import connect, state_path
from .context import build_context, encode
from .dialogue_policy import plan_turn
from .profile import packet


def prepare(db, profile_db, *, scope, topic, query, now, **signals):
    plan = plan_turn(**signals)
    return {
        "plan": plan,
        "memory": build_context(db, scope=scope, query=query, now=now),
        "profile": packet(profile_db, scope=scope, topic=topic, now=now,
                          max_bytes=plan["memory_budget_bytes"]),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "topic", "query"):
        parser.add_argument(name)
    parser.add_argument("--intent", default="unknown")
    for name in ("explicit-search", "asks-no-search", "needs-current", "uncertain-fact", "sensitive"):
        parser.add_argument("--" + name, action="store_true")
    args = vars(parser.parse_args(argv))
    path = state_path()
    with closing(connect(path)) as db, closing(connect(path.with_name("profile.sqlite3"))) as profiles:
        print(encode(prepare(db, profiles, now=int(time.time()), **args)))


if __name__ == "__main__":
    main()
