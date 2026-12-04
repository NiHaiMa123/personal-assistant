"""Structured owner tool entrypoint for dynamic subscription watchers."""
from contextlib import closing
import json
import time

from . import watchers


def execute(db, session, raw, *, fetcher=None, now=None):
    now = int(time.time()) if now is None else int(now)
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("watch expects a JSON object")
    action = str(data.get("action") or "list").strip()

    if action == "list":
        status = data.get("status")
        items = watchers.list_watchers(db, status=status)
        return {"status": "ok", "watchers": items}

    if action == "summary":
        counts = {
            str(st): int(cnt)
            for st, cnt in db.execute("SELECT status, count(*) FROM watcher GROUP BY status")
        }
        return {
            "status": "ok",
            "watchers": {
                "available": True,
                "active": counts.get("active", 0),
                "paused": counts.get("paused", 0),
                "total": sum(counts.values()),
            },
        }

    if action == "add":
        item = watchers.add_watcher(
            db,
            name=data.get("name") or data.get("target") or "",
            kind=data.get("kind") or "",
            target=data.get("target") or "",
            interval_minutes=data.get("interval_minutes", 60),
            rule=data.get("rule"),
            session=session or "",
            ident=data.get("id"),
            now=now,
        )
        baseline = watchers.check_watcher(db, item["id"], fetcher=fetcher, now=now)
        return {"status": "added", "watcher": watchers.get_watcher(db, item["id"]), "baseline": baseline}

    ident = str(data.get("id") or "").strip()
    if not ident:
        raise ValueError("watcher id required")

    if action == "update":
        item = watchers.update_watcher(
            db, ident,
            interval_minutes=data.get("interval_minutes"),
            rule=data.get("rule"),
            name=data.get("name"),
            now=now,
        )
        return {"status": "updated", "watcher": item}

    if action in ("pause", "resume"):
        target_status = "paused" if action == "pause" else "active"
        item = watchers.set_status(db, ident, target_status, now=now)
        return {"status": target_status, "watcher": item}

    if action == "mute":
        if data.get("until") is not None:
            until_ts = int(data["until"])
        else:
            minutes = max(1, int(data.get("mute_minutes") or 60))
            until_ts = now + minutes * 60
        item = watchers.mute_watcher(db, ident, until_ts, now=now)
        return {"status": "muted", "watcher": item}

    if action == "remove":
        removed = watchers.remove_watcher(db, ident)
        return {"status": "removed" if removed else "not_found", "id": ident}

    if action == "check":
        if ident == "all":
            return {"status": "ok", "counts": watchers.check_due(db, fetcher=fetcher, now=now)}
        return {"status": "ok", "result": watchers.check_watcher(db, ident, fetcher=fetcher, now=now)}

    raise ValueError("unsupported watch action")


def execute_path(db_path, session, raw, *, fetcher=None, now=None):
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("watch expects a JSON object")
    if str(data.get("action") or "list").strip() == "summary":
        summary = watchers.summary_readonly(db_path)
        return {"status": "ok" if summary.get("available") else "unavailable", "watchers": summary}
    with closing(watchers.connect(db_path)) as db:
        return execute(db, session, raw, fetcher=fetcher, now=now)
