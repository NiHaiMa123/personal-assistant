"""Bounded owner-scoped state that the QQ front door may place in model context."""
import json
from pathlib import Path
import sqlite3
import time


def _connect_readonly(path):
    path = Path(path)
    try:
        if not path.exists():
            return None
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    except (OSError, sqlite3.Error):
        return None
    db.row_factory = sqlite3.Row
    return db


def task_packet(path, now=None, limit=20):
    """Return open task content and revisions needed for scheduling decisions."""
    now = int(time.time()) if now is None else int(now)
    db = _connect_readonly(path)
    if db is None:
        return {"available": False, "open": [], "unknown": []}
    try:
        rows = db.execute("""SELECT t.task_id,t.revision,t.title,t.due,t.opens,t.closes,t.status,t.changed
            FROM task_version t WHERE t.status='open' AND NOT EXISTS(
                SELECT 1 FROM task_version newer WHERE newer.task_id=t.task_id AND newer.revision>t.revision)
            ORDER BY t.due,t.task_id LIMIT ?""", (limit,)).fetchall()
        unknown = db.execute("""SELECT q.task_id,q.revision,q.state,q.changed,q.reason,t.title,t.due
            FROM task_reminder q JOIN task_version t ON t.task_id=q.task_id AND t.revision=q.revision
            WHERE q.state IN ('unknown','not_delivered') ORDER BY q.changed LIMIT 5""").fetchall()
        return {"available": True,
                "open": [dict(row) for row in rows],
                "unknown": [dict(row) for row in unknown]}
    except sqlite3.Error:
        return {"available": False, "open": [], "unknown": []}
    finally:
        db.close()


def _budget(explicit, default):
    if explicit is not None:
        return int(explicit)
    try:
        from . import ops_broker
        return int(ops_broker.read_policy().get("memory_budget_bytes", default))
    except Exception:
        return default


def profile_packet(path, scope, now=None, limit=24, max_bytes=None):
    """Return confirmed owner profile entries; the caller never supplies another scope."""
    now = int(time.time()) if now is None else int(now)
    max_bytes = _budget(max_bytes, 2400)
    db = _connect_readonly(path)
    if db is None:
        return {"available": False, "entries": []}
    try:
        rows = db.execute("""SELECT id,kind,key,value,source,since,expires FROM memory
            WHERE scope=? AND kind LIKE 'confirmed.%' AND superseded IS NULL
            AND since<=? AND (expires IS NULL OR expires>?)
            ORDER BY since DESC,id DESC LIMIT ?""", (scope, now, now, limit * 2)).fetchall()
        entries = []
        for row in rows:
            entries.append({"id": row["id"], "topic": row["key"], "attribute": row["kind"].split(".", 1)[1],
                            "value": row["value"], "source": row["source"], "since": row["since"]})
            packet = {"available": True, "entries": entries}
            if len(entries) >= limit or len(json.dumps(packet, ensure_ascii=False).encode()) > max_bytes:
                if len(entries) > 1 and len(json.dumps(packet, ensure_ascii=False).encode()) > max_bytes:
                    entries.pop()
                break
        return {"available": True, "entries": entries}
    except sqlite3.Error:
        return {"available": False, "entries": []}
    finally:
        db.close()

def core_memory_packet(path, scope, now=None, max_bytes=None):
    """Compact active owner memory for priming; never includes forgotten rows."""
    now = int(time.time()) if now is None else int(now)
    max_bytes = _budget(max_bytes, 2400)
    db = _connect_readonly(path)
    if db is None:
        return {"available": False, "entries": [], "bytes": 0}
    try:
        from .memory_ops import core_memory_rows
        entries = []
        for row in core_memory_rows(db, scope=scope, now=now, limit=24):
            item = {"kind": row["kind"], "key": row["key"], "value": row["value"],
                    "role": row["record_role"] or "baseline"}
            if row["valid_from"] is not None: item["valid_from"] = row["valid_from"]
            if row["valid_to"] is not None: item["valid_to"] = row["valid_to"]
            entries.append(item)
            packet = {"available": True, "entries": entries}
            size = len(json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode())
            if size > max_bytes:
                entries.pop()
                break
        packet = {"available": True, "entries": entries}
        packet["bytes"] = len(json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode())
        return packet
    except sqlite3.Error:
        return {"available": False, "entries": [], "bytes": 0}
    finally:
        db.close()
