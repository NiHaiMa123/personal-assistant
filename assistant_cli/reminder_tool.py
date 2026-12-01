"""Structured owner reminder operations used by the QQ agent front door.

The agent may translate natural language into this narrow JSON schema, but this
module performs all validation and is the only writer of the local reminder DB.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
import sqlite3
import time

from . import tasks
from .dev_session import contains_secret
from .public_brief import BEIJING

ACTIONS = {"create", "list", "preview", "reschedule", "complete", "cancel", "unknown"}
MAX_TITLE = 160


def connect_tasks(path):
    from pathlib import Path
    path = Path(path).resolve()
    path.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    tasks.init(db)
    return db


def shared_mode(path):
    import os
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o660)
        except OSError:
            pass


def parse_due(value, now):
    if type(value) is int and value > now:
        return value
    if not isinstance(value, str):
        raise ValueError("due must be a future unix time or Beijing 'YYYY-MM-DD HH:MM'")
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            point = datetime.strptime(text, fmt).replace(tzinfo=BEIJING)
            due = int(point.timestamp())
            if due > now:
                return due
            raise ValueError("due must be in the future")
        except ValueError as exc:
            if "due must" in str(exc):
                raise
    raise ValueError("due must be a future unix time or Beijing 'YYYY-MM-DD HH:MM'")


def task_id_for(session, title, due):
    return "qq_" + hashlib.sha256((session + "\0" + title + "\0" + str(due)).encode()).hexdigest()[:32]


def _open_rows(db, now):
    return [dict(row) for row in db.execute("""SELECT t.* FROM task_version t
        WHERE t.status='open' AND NOT EXISTS(
            SELECT 1 FROM task_version newer WHERE newer.task_id=t.task_id AND newer.revision>t.revision)
        ORDER BY t.due,t.task_id LIMIT 20""").fetchall()]


def _public_task(row):
    return {"task_id": row["task_id"], "revision": row["revision"], "title": row["title"],
            "due": row["due"], "opens": row["opens"], "closes": row["closes"], "status": row["status"]}


def _get_open(db, task_id):
    row = tasks.current(db, task_id)
    if not row or row["status"] != "open":
        raise ValueError("no matching open task")
    return row



def _resolve_action_row(db, data):
    task_id = data.get("task_id")
    title = data.get("title")
    if task_id is not None and title is not None:
        raise ValueError("use either task_id or title, not both")
    if task_id is not None:
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
            raise ValueError("valid task_id required")
        row = _get_open(db, task_id)
        expected = data.get("expected")
        if type(expected) is not int or expected != row["revision"]:
            raise ValueError("expected does not match the current revision; list tasks first")
        return row, expected
    if not isinstance(title, str):
        raise ValueError("task_id or exact title required")
    title = " ".join(title.split())
    matches = [row for row in _open_rows(db, int(time.time())) if row["title"] == title]
    if len(matches) != 1:
        raise ValueError("no unique open task matches that title")
    row = matches[0]
    expected = data.get("expected", row["revision"])
    if type(expected) is not int or expected != row["revision"]:
        raise ValueError("the matching task changed; try again")
    return row, expected

def execute(db, session, raw, now=None):
    now = int(time.time()) if now is None else int(now)
    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{8,128}", session):
        raise ValueError("invalid owner session")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("reminder instructions must be one JSON object") from None
    if not isinstance(data, dict) or "action" not in data or data["action"] not in ACTIONS:
        raise ValueError("unsupported reminder action")
    action = data["action"]
    if len(json.dumps(data, ensure_ascii=False)) > 1800 or contains_secret(raw):
        raise ValueError("reminder instruction is too large or sensitive")

    if action in ("list", "preview", "unknown"):
        if action == "list":
            rows = [_public_task(row) for row in _open_rows(db, now)]
            return {"status": "ok", "open": rows}
        if action == "preview":
            rows = [_public_task(row) for row in tasks.sweep(db, now)]
            return {"status": "ok", "eligible": len(rows), "preview": rows}
        rows = [dict(row) for row in db.execute("""SELECT q.task_id,q.revision,q.state,q.changed,q.reason,q.receipt,t.title,t.due
            FROM task_reminder q JOIN task_version t ON t.task_id=q.task_id AND t.revision=q.revision
            WHERE q.state IN ('unknown','not_delivered') ORDER BY q.changed LIMIT 20""").fetchall()]
        return {"status": "ok", "unknown": rows}

    if action == "create":
        title = " ".join(str(data.get("title", "")).split())
        if not title or len(title) > MAX_TITLE or contains_secret(title):
            raise ValueError("invalid reminder title")
        due = parse_due(data.get("due"), now)
        lead = data.get("lead_minutes", 30)
        if type(lead) is not int or not 1 <= lead <= 10080:
            raise ValueError("lead_minutes must be 1..10080")
        opens = max(now, due - lead * 60)
        task_id = task_id_for(session, title, due)
        revision = tasks.set_task(db, task_id=task_id, title=title, due=due, opens=opens, closes=due,
                                  evidence="confirmed", source="qq-owner", now=now,
                                  expected=(tasks.current(db, task_id) or {"revision": 0})["revision"])
        return {"status": "ok", "task_id": task_id, "revision": revision, "title": title, "due": due}

    row, expected = _resolve_action_row(db, data)
    task_id = row["task_id"]
    if action == "reschedule":
        due = parse_due(data.get("due"), now)
        lead = data.get("lead_minutes", max(1, int((row["due"] - row["opens"]) / 60)))
        if type(lead) is not int or not 1 <= lead <= 10080:
            raise ValueError("lead_minutes must be 1..10080")
        revision = tasks.set_task(db, task_id=task_id, title=row["title"], due=due,
                                  opens=max(now, due - lead * 60), closes=due,
                                  evidence=row["evidence"], source=row["source"], now=now, expected=expected)
        return {"status": "ok", "task_id": task_id, "revision": revision, "due": due}
    status = {"complete": "done", "cancel": "canceled"}[action]
    revision = tasks.close_task(db, task_id, expected=expected, status=status, now=now)
    return {"status": "ok", "task_id": task_id, "revision": revision, "state": status}


def execute_path(path, session, raw, now=None):
    with closing(connect_tasks(path)) as db:
        result = execute(db, session, raw, now)
    shared_mode(path)
    return result
