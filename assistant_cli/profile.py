"""Topic-scoped personal profile. The profile uses its own versioned memory DB."""

import argparse
from contextlib import closing, contextmanager
import json
from secrets import token_hex
import time
from uuid import uuid4

from .__main__ import connect, forget, remember, state_path, write_memory_version
from .context import encode
from .backup import on_recovery_hold


ATTRIBUTES = ("interest", "preference", "habit", "knowledge_boundary")
STATES = ("confirmed", "candidate")


@contextmanager
def _review_transaction(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS profile_review (
            candidate INTEGER PRIMARY KEY, prior INTEGER, token TEXT NOT NULL UNIQUE,
            session_key TEXT, deadline INTEGER)""")
        if "session_key" not in {r[1] for r in db.execute("PRAGMA table_info(profile_review)")}:
            db.execute("ALTER TABLE profile_review ADD COLUMN session_key TEXT")
            db.execute("ALTER TABLE profile_review ADD COLUMN deadline INTEGER")
        db.execute("""CREATE TRIGGER IF NOT EXISTS forget_profile_review AFTER DELETE ON memory BEGIN
            DELETE FROM profile_review WHERE candidate=old.id OR prior=old.id;
            END""")
        yield


def _current(db, scope, topic, attribute, status, now):
    return db.execute("""SELECT id,value,source,since,expires FROM memory
        WHERE scope=? AND key=? AND kind=? AND superseded IS NULL
        AND since<=? AND (expires IS NULL OR expires>?)""",
        (scope, topic, f"{status}.{attribute}", now, now)).fetchone()


def examine(db, *, scope, topic, attribute, now=None, session_key=None, proposed=None):
    with _review_transaction(db):
        if now is None:
            now = int(time.time())
        if on_recovery_hold(db):
            return {"status": "recovery_hold"}
        if proposed is not None:
            if (not session_key or attribute not in ATTRIBUTES or not scope.strip() or not topic.strip()
                    or not proposed.strip() or len(proposed) > 160 or not proposed.isprintable()):
                raise ValueError("invalid owner proposal")
            write_memory_version(db, scope, f"candidate.{attribute}", topic, proposed,
                                 "本人单聊提议", now, None)
        candidate = _current(db, scope, topic, attribute, "candidate", now)
        if candidate is None:
            return {"status": "no_candidate"}
        prior = _current(db, scope, topic, attribute, "confirmed", now)
        token = token_hex(8) if session_key else uuid4().hex
        deadline = now + 600 if session_key else None
        db.execute("""INSERT OR REPLACE INTO profile_review(candidate,prior,token,session_key,deadline)
                    VALUES(?,?,?,?,?)""", (candidate["id"], prior["id"] if prior else None, token, session_key, deadline))
        return {"status": "awaiting_owner", "candidate": dict(candidate),
                "current": dict(prior) if prior else None, "token": token}


def decide(db, *, scope, token, decision, now=None, topic=None, attribute=None, session_key=None):
    if decision not in ("accept", "reject"):
        raise ValueError("expected accept or reject")
    with _review_transaction(db):
        if now is None:
            now = int(time.time())
        if on_recovery_hold(db):
            return {"status": "recovery_hold"}
        ticket = db.execute("""SELECT r.candidate,r.prior,m.key,m.kind
            FROM profile_review r JOIN memory m ON m.id=r.candidate
            WHERE token=? AND session_key IS ? AND m.scope=? AND (deadline IS NULL OR deadline>?)""",
            (token, session_key, scope, now)).fetchone()
        if not ticket:
            return {"status": "stale"}
        if session_key is not None:
            topic, attribute = ticket[2], ticket[3].removeprefix("candidate.")
        candidate = _current(db, scope, topic, attribute, "candidate", now)
        prior = _current(db, scope, topic, attribute, "confirmed", now)
        if not candidate or tuple(ticket)[:2] != (candidate["id"], prior["id"] if prior else None):
            return {"status": "stale"}
        if decision == "accept":
            write_memory_version(db, scope, f"confirmed.{attribute}", topic, candidate["value"],
                                 "本人确认 · " + candidate["source"], now, candidate["expires"])
        db.execute("UPDATE memory SET superseded=? WHERE id=?", (now, candidate["id"]))
        db.execute("DELETE FROM profile_review WHERE token=?", (token,))
        return {"status": "accepted" if decision == "accept" else "rejected"}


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
    view = commands.add_parser("review", help="owner reviews the current candidate and confirmed value")
    choose = commands.add_parser("decide", help="owner decides the exact reviewed change")
    for cmd in (put, show, drop, view, choose):
        cmd.add_argument("scope")
        cmd.add_argument("topic")
    for cmd in (put, drop, view, choose):
        cmd.add_argument("attribute", choices=ATTRIBUTES)
    for cmd in (put, drop):
        cmd.add_argument("status", choices=STATES)
    choose.add_argument("token")
    choose.add_argument("decision", choices=("accept", "reject"))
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
        elif action == "review":
            result = examine(db, now=int(time.time()), **args)
        elif action == "decide":
            result = decide(db, now=int(time.time()), **args)
        else:
            result = packet(db, now=int(time.time()), **args)
    print(json.dumps(result, ensure_ascii=False))
    return int(result.get("status") in ("stale", "recovery_hold"))


if __name__ == "__main__":
    raise SystemExit(main())
