"""Owner JSON front door for public-topic follow-ups."""
import json, sqlite3, time
from . import release_followup
from .__main__ import connect, state_path

ACTIONS={"follow","unfollow","seen","pending"}
def execute(db,knowledge,raw,now=None):
    now=int(time.time()) if now is None else int(now)
    try: data=json.loads(raw)
    except Exception: raise ValueError("follow instructions must be one JSON object")
    if not isinstance(data,dict) or data.get("action") not in ACTIONS: raise ValueError("unsupported follow action")
    action=data["action"]
    if action=="pending":
        if set(data)-{"action","scope","topic"}: raise ValueError("pending accepts scope and topic")
        rows=release_followup.pending(db,knowledge,data.get("scope"),data.get("topic"),now)
        return {"status":"pending","items":[{k:r[k] for k in ("product","tag","token","text","citations","checked_at","check_id")} for r in rows]}
    need={"action","scope","topic","product"}
    if not need<=set(data) or set(data)-need-{"token","expires"}: raise ValueError("invalid follow fields")
    return release_followup.manage(db,knowledge,data["scope"],data["topic"],data["product"],action,now,
                                   token=data.get("token"),expires=data.get("expires"))

def pending_all(db, knowledge, scope, now, limit=10):
    topics = [row[0] for row in db.execute("""SELECT DISTINCT topic FROM release_follow
        WHERE scope=? AND (expires IS NULL OR expires>?) ORDER BY topic""", (scope, now))]
    items = []
    for topic in topics:
        for row in release_followup.pending(db, knowledge, scope, topic, now):
            items.append({"topic": topic, **{k: row[k] for k in ("product", "tag", "token", "text", "citations", "checked_at", "check_id")}})
            if len(items) >= limit:
                return items
    return items


def pending_all_paths(state, knowledge, scope="owner-c2c", now=None):
    import sqlite3
    from pathlib import Path
    now = int(time.time()) if now is None else int(now)
    state, knowledge = Path(state), Path(knowledge)
    if not state.exists() or not knowledge.exists():
        return []
    try:
        db = sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        kd = sqlite3.connect(knowledge.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            return pending_all(db, kd, scope, now)
        finally:
            db.close(); kd.close()
    except (OSError, sqlite3.Error):
        return []

def execute_paths(raw,state=None,knowledge=None,now=None):
    state=state or state_path(); db=connect(state); kd=sqlite3.connect(knowledge,timeout=5) if knowledge else None
    try:
        if kd is None: raise ValueError("knowledge database required")
        release_followup.init(kd)
        return execute(db,kd,raw,now)
    finally:
        db.close()
        if kd: kd.close()
