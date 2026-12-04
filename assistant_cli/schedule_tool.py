"""Structured owner schedule operations used by the QQ agent front door."""
from contextlib import closing
import json
import re
import time

from . import schedules
from .dev_session import contains_secret

ACTIONS = {"create", "list", "preview", "edit", "cancel"}
SESSION_RE = re.compile(r"[0-9a-f]{8,128}")
SPEC_KEYS = ("run_at", "time", "weekday", "expression")


def _spec_from(data):
    spec = {key: data[key] for key in SPEC_KEYS if key in data}
    if "cron" in data and "expression" not in spec:
        spec["expression"] = data["cron"]
    return spec


def _require_session(session):
    if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
        raise ValueError("invalid owner session")


def _public_with_claims(db, row):
    claims = [dict(item) for item in db.execute("""SELECT revision,due_ts,state,coalesced,claimed,finished
        FROM schedule_claim WHERE schedule_id=? ORDER BY claimed DESC LIMIT 5""",
        (row["schedule_id"],)).fetchall()]
    return {**row, "recent_claims": claims}


def execute(db, session, raw, now=None):
    now = int(time.time()) if now is None else int(now)
    _require_session(session)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("schedule instructions must be one JSON object") from None
    if not isinstance(data, dict) or data.get("action") not in ACTIONS:
        raise ValueError("unsupported schedule action")
    if len(json.dumps(data, ensure_ascii=False)) > 2400 or contains_secret(raw):
        raise ValueError("schedule instruction is too large or sensitive")
    action = data["action"]

    if action == "create":
        allowed = {"action", "kind", "instruction", "condition", "notify_scope", "cron", *SPEC_KEYS}
        if set(data) - allowed:
            raise ValueError("unexpected schedule create fields")
        result = schedules.create_schedule(
            db, session, data.get("kind"), data.get("instruction"), _spec_from(data),
            condition=data.get("condition", {}), notify_scope=data.get("notify_scope", "none"), now=now)
        return {"status": "ok", "schedule": result}

    if action == "list":
        rows = schedules.list_schedules(db, session, include_inactive=True)
        return {"status": "ok", "schedules": rows}

    if action == "preview":
        schedule_id = data.get("schedule_id")
        if schedule_id:
            row = schedules.row_for_owner(db, session, schedule_id)
            if row is None:
                raise ValueError("no matching schedule")
            return {"status": "ok", "schedule": _public_with_claims(db, schedules.public(row))}
        rows = [_public_with_claims(db, row) for row in schedules.list_schedules(db, session, include_inactive=False)]
        due = schedules.preview_due(db, now, session=session)
        return {"status": "ok", "schedules": rows, "due_now": due}

    if action in ("edit", "cancel"):
        allowed = {"action", "schedule_id", "expected", "kind", "instruction", "condition",
                   "notify_scope", "cron", *SPEC_KEYS}
        if set(data) - allowed:
            raise ValueError("unexpected schedule edit fields")
        schedule_id = data.get("schedule_id")
        expected = data.get("expected")
        if action == "cancel":
            if set(data) - {"action", "schedule_id", "expected"}:
                raise ValueError("cancel accepts only schedule_id and expected")
            result = schedules.cancel_schedule(db, session, schedule_id, expected=expected, now=now)
        else:
            updates = {key: data[key] for key in ("kind", "instruction", "condition", "notify_scope", *SPEC_KEYS)
                       if key in data}
            if "cron" in data and "expression" not in updates:
                updates["expression"] = data["cron"]
            result = schedules.edit_schedule(db, session, schedule_id, updates, expected=expected, now=now)
        return {"status": "ok", "schedule": result}

    raise ValueError("unsupported schedule action")


def execute_path(path, session, raw, now=None):
    with closing(schedules.connect(path)) as db:
        with db:
            result = execute(db, session, raw, now)
    schedules.shared_mode(path)
    return result
