"""Topic-scoped personal profile. The profile uses its own versioned memory DB."""

import argparse
from contextlib import closing
import json
import time

from .__main__ import connect, forget, remember, state_path
from .context import encode
from .backup import on_recovery_hold


ATTRIBUTES = ("interest", "preference", "habit", "knowledge_boundary")
STATES = ("confirmed", "candidate")


def record(db, *, scope, topic, attribute, status, value, source, now, expires=None):
    if attribute not in ATTRIBUTES or status not in STATES:
        raise ValueError("invalid profile attribute or confirmation status")
    return remember(db, scope=scope, kind=f"{status}.{attribute}", key=topic,
                    value=value, source=source, now=now, expires=expires)


def packet(db, *, scope, topic, now, max_bytes=1200):
    """Only owner-confirmed current rows for the exact requested project and topic."""
    if not 128 <= max_bytes <= 1200:
        raise ValueError("profile budget must be 128 to 1200 UTF-8 bytes")
    if on_recovery_hold(db):
        return {"entries": [], "omitted": 0, "recovery_hold": True}
    rows = db.execute("""SELECT id, kind, value, source, since, expires FROM memory
        WHERE scope=? AND key=? AND kind LIKE 'confirmed.%' AND since<=?
        AND (superseded IS NULL OR superseded>?) AND (expires IS NULL OR expires>?)
        ORDER BY since DESC, id DESC""", (scope, topic, now, now, now))
    result = {"entries": [], "omitted": 0}
    for row in rows:
        entry = dict(row)
        entry["attribute"] = entry.pop("kind").split(".", 1)[1]
        result["entries"].append(entry)
        if len(encode(result).encode("utf-8")) > max_bytes - 8:
            result["entries"].pop()
            result["omitted"] += 1
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    put = commands.add_parser("record")
    show = commands.add_parser("show")
    drop = commands.add_parser("forget")
    for cmd in (put, show, drop):
        cmd.add_argument("scope")
        cmd.add_argument("topic")
    for cmd in (put, drop):
        cmd.add_argument("attribute", choices=ATTRIBUTES)
        cmd.add_argument("status", choices=STATES)
    put.add_argument("value")
    put.add_argument("--source", required=True)
    put.add_argument("--expires", type=int)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    with closing(connect(state_path().with_name("profile.sqlite3"))) as db:
        if action == "record":
            result = {"id": record(db, now=int(time.time()), **args)}
        elif action == "forget":
            result = {"deleted_versions": forget(db, scope=args["scope"], key=args["topic"],
                kind=f"{args['status']}.{args['attribute']}")}
        else:
            result = packet(db, now=int(time.time()), **args)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
