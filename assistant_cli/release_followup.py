"""Owner-scoped follow-ups for verified public release changes."""
import argparse
from contextlib import closing, ExitStack
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .__main__ import connect, state_path
from .backup import on_recovery_hold
from .knowledge_public import latest
from .knowledge_replay import init
from .knowledge_review import valid_label
from .public_brief import BEIJING, RELEASE_SOURCES


def _preview(knowledge, watch, now):
    product = watch["product"]
    check = latest(knowledge, product)
    if (check is None or check["checked_at"] > now or check["tag"] == watch["seen_tag"]
            or check["check_id"] <= watch["obsolete_through"]):
        return None
    # Bind the acknowledgement to the subscription and the exact upstream check.
    identity = json.dumps([watch["generation"], check], sort_keys=True).encode()
    token = hashlib.sha256(identity).hexdigest()
    checked = datetime.fromtimestamp(check["checked_at"], BEIJING)
    name = RELEASE_SOURCES[product][0]
    previous = watch["seen_tag"]
    detail = f"上次看的是 {previous}。" if previous is not None else ""
    return {"product": product, "previous_tag": previous, "token": token,
            "text": f"{checked:%Y-%m-%d %H:%M}（北京时间）核验时，{name} 的稳定版是 {check['tag']}。{detail}",
            **check}


def pending(db, knowledge, scope, topic, now):
    if on_recovery_hold(db) or on_recovery_hold(knowledge):
        return []
    watches = db.execute("""SELECT * FROM release_follow WHERE scope=? AND topic=?
        AND (expires IS NULL OR expires>?) ORDER BY product""", (scope, topic, now))
    return [preview for watch in watches if (preview := _preview(knowledge, watch, now))]


def manage(db, knowledge, scope, topic, product, command, now, *, token=None, expires=None):
    if not valid_label(scope) or not valid_label(topic) or product not in RELEASE_SOURCES:
        raise ValueError("expected a project, topic and supported product")
    if command not in ("follow", "unfollow", "seen"):
        raise ValueError("unknown follow-up action")
    if expires is not None and (command != "follow" or expires <= now):
        raise ValueError("expiry must be a future follow deadline")
    key = (scope, topic, product)
    db.execute("BEGIN IMMEDIATE")
    with db:
        if on_recovery_hold(db):
            return {"status": "recovery_hold"}
        if command == "unfollow":
            db.execute("DELETE FROM release_follow WHERE scope=? AND topic=? AND product=?", key)
            return {"status": "unfollowed"}
        if on_recovery_hold(knowledge):
            return {"status": "recovery_hold"}
        watch = db.execute("SELECT * FROM release_follow WHERE scope=? AND topic=? AND product=?", key).fetchone()
        active = watch is not None and (watch["expires"] is None or watch["expires"] > now)
        if command == "follow":
            if active:
                if expires is not None:
                    db.execute("UPDATE release_follow SET expires=? WHERE scope=? AND topic=? AND product=?",
                               (expires, *key))
                return {"status": "following", "baseline": watch["seen_tag"], "expires": expires or watch["expires"]}
            check = latest(knowledge, product)
            tag = check["tag"] if check and check["checked_at"] <= now else None
            db.execute("""INSERT OR REPLACE INTO release_follow
                (scope,topic,product,generation,seen_tag,expires) VALUES(?,?,?,?,?,?)""",
                       (*key, uuid4().hex, tag, expires))
            return {"status": "following", "baseline": tag, "expires": expires}
        preview = _preview(knowledge, watch, now) if active else None
        if not preview or token != preview["token"]:
            return {"status": "stale"}
        db.execute("UPDATE release_follow SET seen_tag=? WHERE scope=? AND topic=? AND product=?",
                   (preview["tag"], *key))
        return {"status": "seen"}


def supersede(db, scope, topic, product, check_id):
    with db:
        db.execute("""UPDATE release_follow SET obsolete_through=max(obsolete_through,?)
            WHERE scope=? AND topic=? AND product=?""", (check_id, scope, topic, product))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope")
    parser.add_argument("topic")
    parser.add_argument("product", choices=RELEASE_SOURCES)
    parser.add_argument("--knowledge-db", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("follow").add_argument("--expires", type=int)
    actions.add_parser("unfollow")
    actions.add_parser("seen").add_argument("token")
    args = parser.parse_args(argv)
    if args.action != "unfollow" and args.knowledge_db is None:
        parser.error("this action requires --knowledge-db")
    try:
        with ExitStack() as stack:
            db = stack.enter_context(closing(connect(state_path())))
            knowledge = None
            if args.action != "unfollow":
                knowledge = stack.enter_context(closing(sqlite3.connect(args.knowledge_db)))
                init(knowledge)
            result = manage(db, knowledge, args.scope, args.topic, args.product, args.action, int(time.time()),
                            token=getattr(args, "token", None), expires=getattr(args, "expires", None))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] in ("stale", "recovery_hold"))


if __name__ == "__main__":
    raise SystemExit(main())
