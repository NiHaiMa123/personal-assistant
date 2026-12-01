"""Owner-agent access to reviewed public reset announcements."""
import json
import sqlite3
import time

from .knowledge_review import valid_label
from .reset_replay import PRODUCTS, EVENT_TYPES, STATEMENTS, replay, show
from .reset_sources import GEMINI_PUBLISHER

REGISTRY = {"codex": {"thsottiaux": "publisher"}, "gemini": {GEMINI_PUBLISHER: "publisher"}}
DEFAULT_DB = "/var/lib/pa-qq-chat/reset.sqlite"


def execute(db, raw, now=None):
    now = int(time.time()) if now is None else int(now)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("reset instructions must be one JSON object") from None
    if not isinstance(data, dict) or data.get("action") not in ("record", "query"):
        raise ValueError("unsupported reset action")
    if data["action"] == "query":
        if set(data) - {"action", "product", "cycle", "event_type"}:
            raise ValueError("query accepts product, cycle and optional event_type")
        product, cycle = data.get("product"), data.get("cycle")
        event_type = data.get("event_type", "unspecified")
        if product not in PRODUCTS or not valid_label(cycle) or event_type not in EVENT_TYPES:
            raise ValueError("invalid reset query")
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='reset_intake_mode'").fetchone():
            return {"mode": "empty", "current": None, "context_gaps": 0, "missing_parent_ids": []}
        return show(db, product, cycle, event_type, REGISTRY, clock=lambda: now)
    if set(data) != {"action", "post"} or not isinstance(data["post"], dict):
        raise ValueError("record accepts exactly one post object")
    post = dict(data["post"])
    allowed = {"url", "parent", "product", "cycle", "statement", "summary", "observed", "expires", "event_type"}
    if set(post) - allowed:
        raise ValueError("unexpected reset post fields")
    if (post.get("product") not in PRODUCTS or post.get("statement") not in STATEMENTS
            or not valid_label(post.get("cycle")) or not valid_label(post.get("summary"))
            or type(post.get("observed")) is not int or type(post.get("expires")) is not int
            or not post["observed"] < post["expires"] <= now + 40*86400):
        raise ValueError("invalid reset post metadata")
    if post.get("event_type", "unspecified") not in EVENT_TYPES:
        raise ValueError("invalid reset event type")
    result = replay(db, [post], REGISTRY, now=now, clock=lambda: now)
    result["query"] = {"product": post["product"], "cycle": post["cycle"],
                       "event_type": post.get("event_type", "unspecified")}
    result["current"] = show(db, result["query"]["product"], post["cycle"],
                             result["query"]["event_type"], REGISTRY, clock=lambda: now)["current"]
    return result


def execute_path(path, raw, now=None):
    db = sqlite3.connect(path or DEFAULT_DB, timeout=5)
    try:
        return execute(db, raw, now)
    finally:
        db.close()
