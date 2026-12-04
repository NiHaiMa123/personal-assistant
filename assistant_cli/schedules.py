"""SQLite-backed owner schedules with atomic leases and anti-loop limits.

Times are interpreted in Asia/Shanghai.  A due occurrence is claimed under the
stable triple (schedule_id, revision, due_ts); editing or cancelling increments
the revision so an older claim can no longer be executed or confirmed as current.
"""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import re
import sqlite3
import time
from uuid import uuid4

from .dev_session import contains_secret
from .public_brief import BEIJING

KINDS = {"once", "daily", "weekly", "cron"}
NOTIFY_SCOPES = {"none", "owner-c2c"}
SESSION_RE = re.compile(r"[0-9a-f]{8,128}")
MAX_INSTRUCTION = 1200
MAX_CONDITION_JSON = 1200
MAX_RESULT = 800
LEASE_SECONDS = 900
CLAIM_BATCH_LIMIT = 3
MAX_RUNS_PER_SCHEDULE_HOUR = 4
CRON_SCAN_DAYS = 5 * 366


def valid_session(value):
    return isinstance(value, str) and SESSION_RE.fullmatch(value) is not None


def connect(path):
    from pathlib import Path
    path = Path(path).resolve()
    path.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    init(db)
    return db


def shared_mode(path):
    import os
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o660)
        except OSError:
            pass


def init(db):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS schedule(
        id TEXT PRIMARY KEY,
        session TEXT NOT NULL,
        runtime_session TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK(kind IN ('once','daily','weekly','cron')),
        instruction TEXT NOT NULL,
        schedule_spec TEXT NOT NULL,
        condition_json TEXT NOT NULL,
        notify_scope TEXT NOT NULL CHECK(notify_scope IN ('none','owner-c2c')),
        active INTEGER NOT NULL,
        revision INTEGER NOT NULL,
        next_due INTEGER,
        throttled_until INTEGER,
        created INTEGER NOT NULL,
        updated INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS schedule_due ON schedule(active,next_due)")
    db.execute("""CREATE TABLE IF NOT EXISTS schedule_claim(
        id INTEGER PRIMARY KEY,
        schedule_id TEXT NOT NULL REFERENCES schedule(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL,
        due_ts INTEGER NOT NULL,
        token TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK(state IN ('claimed','done','failed','unknown','superseded')),
        coalesced INTEGER NOT NULL,
        claimed INTEGER NOT NULL,
        lease_expires INTEGER NOT NULL,
        finished INTEGER,
        result TEXT,
        UNIQUE(schedule_id,revision,due_ts))""")
    db.execute("CREATE INDEX IF NOT EXISTS schedule_claim_recent ON schedule_claim(schedule_id,claimed)")
    db.execute("""CREATE TABLE IF NOT EXISTS schedule_notification(
        claim_id INTEGER PRIMARY KEY REFERENCES schedule_claim(id) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK(state IN ('not_sent','sent','unknown','dry_run')),
        receipt TEXT,
        updated INTEGER NOT NULL)""")


def canonical_json(value, limit, label):
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be JSON serializable") from None
    if len(text.encode("utf-8")) > limit or contains_secret(text):
        raise ValueError(f"{label} is too large or sensitive")
    return text


def parse_time_of_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", value):
        raise ValueError("time must be Beijing HH:MM")
    hour, minute = (int(part) for part in value.split(":"))
    if hour > 23:
        raise ValueError("time must be Beijing HH:MM")
    return hour, minute


def parse_once_time(value, now):
    if type(value) is int and value > now:
        return value
    if not isinstance(value, str):
        raise ValueError("run_at must be a future unix time or Beijing 'YYYY-MM-DD HH:MM'")
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            point = datetime.strptime(text, fmt).replace(tzinfo=BEIJING)
            due = int(point.timestamp())
            if due > now:
                return due
            raise ValueError("run_at must be in the future")
        except ValueError as exc:
            if "run_at must" in str(exc):
                raise
    raise ValueError("run_at must be a future unix time or Beijing 'YYYY-MM-DD HH:MM'")


def _cron_number(value, minimum, maximum, label):
    try:
        number = int(value, 10)
    except ValueError:
        raise ValueError(f"cron {label} must be numeric") from None
    if not minimum <= number <= maximum:
        raise ValueError(f"cron {label} out of range")
    return number


def parse_cron_field(field, minimum, maximum, label, *, dow=False):
    if not isinstance(field, str) or not field:
        raise ValueError(f"cron {label} is empty")
    values = set()
    for piece in field.split(","):
        piece = piece.strip()
        if not piece:
            raise ValueError(f"cron {label} has an empty list item")
        if "/" in piece:
            base, step_text = piece.rsplit("/", 1)
            try:
                step = int(step_text, 10)
            except ValueError:
                raise ValueError(f"cron {label} step must be numeric") from None
            if step < 1:
                raise ValueError(f"cron {label} step must be positive")
        else:
            base, step = piece, 1
        if base in ("*", ""):
            low, high = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            low = _cron_number(left, minimum, maximum, label)
            high = _cron_number(right, minimum, maximum, label)
            if low > high:
                raise ValueError(f"cron {label} range is reversed")
        else:
            low = high = _cron_number(base, minimum, maximum, label)
        for value in range(low, high + 1, step):
            if dow and value == 7:
                value = 0
            values.add(value)
    if not values:
        raise ValueError(f"cron {label} selects nothing")
    return frozenset(values)


def parse_cron(expression):
    if not isinstance(expression, str) or len(expression) > 120 or contains_secret(expression):
        raise ValueError("cron expression is invalid or sensitive")
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("light cron requires five numeric fields")
    return {
        "minute": parse_cron_field(parts[0], 0, 59, "minute"),
        "hour": parse_cron_field(parts[1], 0, 23, "hour"),
        "dom": parse_cron_field(parts[2], 1, 31, "day-of-month"),
        "month": parse_cron_field(parts[3], 1, 12, "month"),
        "dow": parse_cron_field(parts[4], 0, 7, "day-of-week", dow=True),
    }


def cron_matches(point, fields):
    cron_dow = (point.weekday() + 1) % 7
    return (point.minute in fields["minute"] and point.hour in fields["hour"]
            and point.day in fields["dom"] and point.month in fields["month"]
            and cron_dow in fields["dow"])


def cron_next(expression, after):
    fields = parse_cron(expression)
    point = datetime.fromtimestamp(int(after), BEIJING).replace(second=0, microsecond=0)
    point += timedelta(minutes=1)
    for _ in range(CRON_SCAN_DAYS * 24 * 60):
        if cron_matches(point, fields):
            return int(point.timestamp())
        point += timedelta(minutes=1)
    raise ValueError("cron expression has no occurrence within five years")


def daily_next(time_value, after):
    hour, minute = parse_time_of_day(time_value)
    day = datetime.fromtimestamp(int(after), BEIJING)
    candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if int(candidate.timestamp()) <= int(after):
        candidate += timedelta(days=1)
    return int(candidate.timestamp())


def weekly_next(weekday, time_value, after):
    if type(weekday) is not int or not 1 <= weekday <= 7:
        raise ValueError("weekday must be 1..7 with Monday as 1")
    hour, minute = parse_time_of_day(time_value)
    point = datetime.fromtimestamp(int(after), BEIJING)
    target = weekday - 1
    days = (target - point.weekday()) % 7
    candidate = (point + timedelta(days=days)).replace(hour=hour, minute=minute,
                                                       second=0, microsecond=0)
    if int(candidate.timestamp()) <= int(after):
        candidate += timedelta(days=7)
    return int(candidate.timestamp())


def validate_spec(kind, spec, now):
    if kind not in KINDS:
        raise ValueError("schedule kind must be once, daily, weekly or cron")
    if not isinstance(spec, dict):
        raise ValueError("schedule spec must be an object")
    now = int(now)
    if kind == "once":
        if set(spec) != {"run_at"}:
            raise ValueError("once requires only run_at")
        canonical = {"run_at": parse_once_time(spec.get("run_at"), now)}
    elif kind == "daily":
        if set(spec) != {"time"}:
            raise ValueError("daily requires only time")
        parse_time_of_day(spec.get("time"))
        canonical = {"time": spec["time"]}
    elif kind == "weekly":
        if set(spec) != {"weekday", "time"}:
            raise ValueError("weekly requires only weekday and time")
        weekday = spec.get("weekday")
        if type(weekday) is not int or not 1 <= weekday <= 7:
            raise ValueError("weekday must be 1..7 with Monday as 1")
        parse_time_of_day(spec.get("time"))
        canonical = {"weekday": weekday, "time": spec["time"]}
    else:
        if set(spec) != {"expression"}:
            raise ValueError("cron requires only expression")
        expression = spec.get("expression")
        parse_cron(expression)
        canonical = {"expression": " ".join(expression.split())}
    # Validate that at least one future occurrence exists, and return canonical JSON.
    next_after_now(kind, canonical, now)
    return canonical


def next_after_now(kind, spec, after):
    after = int(after)
    if kind == "once":
        due = spec.get("run_at")
        return due if type(due) is int and due > after else None
    if kind == "daily":
        return daily_next(spec["time"], after)
    if kind == "weekly":
        return weekly_next(spec["weekday"], spec["time"], after)
    if kind == "cron":
        return cron_next(spec["expression"], after)
    raise ValueError("unknown schedule kind")


def clean_instruction(value):
    if not isinstance(value, str):
        raise ValueError("instruction must be text")
    text = " ".join(value.split())
    if not text or len(text) > MAX_INSTRUCTION or contains_secret(text):
        raise ValueError("instruction is empty, too large or sensitive")
    return text


def clean_condition(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("condition metadata must be an object")
    canonical_json(value, MAX_CONDITION_JSON, "condition metadata")
    return value


def clean_notify_scope(value):
    if value == "owner":
        value = "owner-c2c"
    if value not in NOTIFY_SCOPES:
        raise ValueError("notify_scope must be none or owner-c2c")
    return value


def automation_session(db, session):
    if not valid_session(session):
        return False
    row = db.execute("SELECT 1 FROM schedule WHERE runtime_session=? LIMIT 1", (session,)).fetchone()
    return row is not None


def public(row):
    if row is None:
        return None
    return {
        "schedule_id": row["id"], "kind": row["kind"], "instruction": row["instruction"],
        "spec": json.loads(row["schedule_spec"]), "condition": json.loads(row["condition_json"]),
        "notify_scope": row["notify_scope"], "active": bool(row["active"]),
        "revision": row["revision"], "next_due": row["next_due"],
        "throttled_until": row["throttled_until"], "created": row["created"], "updated": row["updated"],
    }


def create_schedule(db, session, kind, instruction, spec, *, condition=None,
                    notify_scope="none", now=None):
    now = int(time.time()) if now is None else int(now)
    if not valid_session(session):
        raise ValueError("invalid owner session")
    if automation_session(db, session):
        raise ValueError("automated schedule sessions cannot create nested schedules")
    instruction = clean_instruction(instruction)
    canonical = validate_spec(kind, spec, now)
    condition = clean_condition(condition)
    notify_scope = clean_notify_scope(notify_scope)
    ident = "sch_" + uuid4().hex[:24]
    runtime_session = hashlib.sha256(("pa-owner-schedule\0" + ident).encode()).hexdigest()
    spec_json = canonical_json(canonical, 800, "schedule spec")
    condition_json = canonical_json(condition, MAX_CONDITION_JSON, "condition metadata")
    db.execute("""INSERT INTO schedule(
        id,session,runtime_session,kind,instruction,schedule_spec,condition_json,notify_scope,
        active,revision,next_due,throttled_until,created,updated)
        VALUES(?,?,?,?,?,?,?,?,1,1,NULL,NULL,?,?)""",
               (ident, session, runtime_session, kind, instruction, spec_json, condition_json,
                notify_scope, now, now))
    first_due = next_after_now(kind, canonical, now - 1)
    db.execute("UPDATE schedule SET next_due=? WHERE id=?", (first_due, ident))
    return public(db.execute("SELECT * FROM schedule WHERE id=?", (ident,)).fetchone())


def row_for_owner(db, session, schedule_id):
    if not valid_session(session) or not isinstance(schedule_id, str):
        return None
    return db.execute("SELECT * FROM schedule WHERE id=? AND session=?", (schedule_id, session)).fetchone()


def list_schedules(db, session, *, include_inactive=True, limit=30):
    if not valid_session(session):
        raise ValueError("invalid owner session")
    sql = "SELECT * FROM schedule WHERE session=?"
    params = [session]
    if not include_inactive:
        sql += " AND active=1"
    sql += " ORDER BY active DESC,next_due IS NULL,next_due,created LIMIT ?"
    params.append(limit)
    return [public(row) for row in db.execute(sql, params).fetchall()]


def edit_schedule(db, session, schedule_id, updates, *, expected=None, now=None):
    now = int(time.time()) if now is None else int(now)
    row = row_for_owner(db, session, schedule_id)
    if row is None or not row["active"]:
        raise ValueError("no matching active schedule")
    if type(expected) is not int or expected != row["revision"]:
        raise ValueError("expected does not match the current revision; list schedules first")
    if not isinstance(updates, dict) or not updates:
        raise ValueError("edit requires at least one changed field")
    kind = updates.get("kind", row["kind"])
    spec = json.loads(row["schedule_spec"])
    for key in ("run_at", "time", "weekday", "expression"):
        if key in updates:
            spec[key] = updates[key]
    if kind != row["kind"]:
        # A changed recurrence kind must supply a complete new spec through the tool.
        spec = {key: updates[key] for key in ("run_at", "time", "weekday", "expression") if key in updates}
    instruction = clean_instruction(updates.get("instruction", row["instruction"]))
    condition = clean_condition(updates.get("condition", json.loads(row["condition_json"])))
    notify_scope = clean_notify_scope(updates.get("notify_scope", row["notify_scope"]))
    canonical = validate_spec(kind, spec, now)
    spec_json = canonical_json(canonical, 800, "schedule spec")
    condition_json = canonical_json(condition, MAX_CONDITION_JSON, "condition metadata")
    revision = row["revision"] + 1
    first_due = next_after_now(kind, canonical, now - 1)
    db.execute("""UPDATE schedule SET kind=?,instruction=?,schedule_spec=?,condition_json=?,
        notify_scope=?,revision=?,next_due=?,throttled_until=NULL,updated=?
        WHERE id=? AND revision=? AND active=1""",
               (kind, instruction, spec_json, condition_json, notify_scope, revision,
                first_due, now, row["id"], row["revision"]))
    return public(db.execute("SELECT * FROM schedule WHERE id=?", (row["id"],)).fetchone())


def cancel_schedule(db, session, schedule_id, *, expected=None, now=None):
    now = int(time.time()) if now is None else int(now)
    row = row_for_owner(db, session, schedule_id)
    if row is None or not row["active"]:
        raise ValueError("no matching active schedule")
    if type(expected) is not int or expected != row["revision"]:
        raise ValueError("expected does not match the current revision; list schedules first")
    revision = row["revision"] + 1
    db.execute("""UPDATE schedule SET active=0,revision=?,next_due=NULL,updated=?
        WHERE id=? AND revision=? AND active=1""", (revision, now, row["id"], row["revision"]))
    return public(db.execute("SELECT * FROM schedule WHERE id=?", (row["id"],)).fetchone())


def decode_row(row):
    data = dict(row)
    data["spec"] = json.loads(row["schedule_spec"])
    return data


def due_occurrence(row, now):
    """Return (latest_due, coalesced_count) for all missed occurrences up to now."""
    now = int(now)
    if row["next_due"] is None or int(row["next_due"]) > now:
        return None
    data = decode_row(row)
    latest = int(row["next_due"])
    count = 1
    if row["kind"] == "once":
        return latest, count
    while True:
        following = next_after_now(row["kind"], data["spec"], latest)
        if following is None or following > now:
            return latest, count
        latest = following
        count += 1


def preview_due(db, now, *, limit=CLAIM_BATCH_LIMIT, session=None):
    now = int(now)
    sql = """SELECT * FROM schedule WHERE active=1 AND next_due IS NOT NULL AND next_due<=?
        AND (throttled_until IS NULL OR throttled_until<=?)"""
    params = [now, now]
    if session is not None:
        sql += " AND session=?"
        params.append(session)
    sql += " ORDER BY next_due,id LIMIT 25"
    rows = db.execute(sql, params).fetchall()
    preview = []
    for row in rows:
        if len(preview) >= limit:
            break
        occurrence = due_occurrence(row, now)
        if occurrence is None:
            continue
        due, coalesced = occurrence
        item = public(row)
        item.update({"due_ts": due, "coalesced": coalesced})
        preview.append(item)
    return preview


def _recent_claim_count(db, schedule_id, now):
    return db.execute("""SELECT count(*) FROM schedule_claim
        WHERE schedule_id=? AND claimed>=? AND state!='superseded'""",
                      (schedule_id, int(now) - 3600)).fetchone()[0]


def _advance_after_claim(db, row, due):
    data = decode_row(row)
    following = None if row["kind"] == "once" else next_after_now(row["kind"], data["spec"], due)
    db.execute("UPDATE schedule SET next_due=? WHERE id=? AND revision=?",
               (following, row["id"], row["revision"]))


def claim_due(db, now, *, limit=CLAIM_BATCH_LIMIT, lease_seconds=LEASE_SECONDS):
    """Atomically claim due rows under (schedule_id, revision, due_ts).

    Expired claimed leases can be reclaimed exactly once by a new token; completed,
    failed, unknown or superseded rows are never re-executed automatically.
    """
    now = int(now)
    if not 1 <= int(limit) <= 10 or not 30 <= int(lease_seconds) <= 7200:
        raise ValueError("invalid claim limit or lease")
    claimed = []
    skipped = []
    db.execute("BEGIN IMMEDIATE")
    try:
        expired = db.execute("""SELECT * FROM schedule_claim
            WHERE state='claimed' AND lease_expires<=? ORDER BY claimed,id LIMIT ?""",
                             (now, int(limit))).fetchall()
        for lease in expired:
            if len(claimed) >= int(limit):
                break
            schedule = db.execute("SELECT * FROM schedule WHERE id=?", (lease["schedule_id"],)).fetchone()
            if schedule is None or not schedule["active"] or int(schedule["revision"]) != int(lease["revision"]):
                db.execute("""UPDATE schedule_claim SET state='superseded',finished=?,result=?
                    WHERE id=? AND state='claimed'""",
                           (now, "schedule edited or cancelled", lease["id"]))
                skipped.append({"schedule_id": lease["schedule_id"], "reason": "superseded"})
                continue
            token = uuid4().hex
            cursor = db.execute("""UPDATE schedule_claim SET token=?,claimed=?,lease_expires=?,finished=NULL,result=NULL
                WHERE id=? AND state='claimed' AND lease_expires<=?""",
                                (token, now, now + int(lease_seconds), lease["id"], now))
            if cursor.rowcount != 1:
                continue
            item = public(schedule)
            item.update({
                "claim_id": lease["id"], "claim_token": token, "due_ts": lease["due_ts"],
                "coalesced": lease["coalesced"], "revision": lease["revision"],
                "runtime_session": schedule["runtime_session"], "owner_session": schedule["session"],
            })
            claimed.append(item)
        rows = db.execute("""SELECT * FROM schedule WHERE active=1 AND next_due IS NOT NULL AND next_due<=?
            AND (throttled_until IS NULL OR throttled_until<=?) ORDER BY next_due,id LIMIT 25""",
                          (now, now)).fetchall()
        for row in rows:
            if len(claimed) >= int(limit):
                break
            occurrence = due_occurrence(row, now)
            if occurrence is None:
                continue
            due, coalesced = occurrence
            if _recent_claim_count(db, row["id"], now) >= MAX_RUNS_PER_SCHEDULE_HOUR:
                data = decode_row(row)
                following = None if row["kind"] == "once" else next_after_now(row["kind"], data["spec"], now)
                active = 0 if row["kind"] == "once" or following is None else 1
                db.execute("""UPDATE schedule SET throttled_until=?,next_due=?,active=?,updated=?
                    WHERE id=? AND revision=?""", (now + 3600, following, active, now, row["id"], row["revision"]))
                skipped.append({"schedule_id": row["id"], "reason": "rate_limited"})
                continue
            token = uuid4().hex
            existing = db.execute("""SELECT * FROM schedule_claim WHERE schedule_id=? AND revision=? AND due_ts=?""",
                                  (row["id"], row["revision"], due)).fetchone()
            claim_id = None
            if existing is None:
                cursor = db.execute("""INSERT OR IGNORE INTO schedule_claim(
                    schedule_id,revision,due_ts,token,state,coalesced,claimed,lease_expires)
                    VALUES(?,?,?,?, 'claimed',?,?,?)""",
                                    (row["id"], row["revision"], due, token, coalesced, now, now + int(lease_seconds)))
                if cursor.rowcount == 1:
                    claim_id = cursor.lastrowid
            elif existing["state"] == "claimed" and int(existing["lease_expires"]) <= now:
                cursor = db.execute("""UPDATE schedule_claim SET token=?,state='claimed',coalesced=?,
                    claimed=?,lease_expires=?,finished=NULL,result=NULL
                    WHERE id=? AND state='claimed' AND lease_expires<=?""",
                                    (token, coalesced, now, now + int(lease_seconds),
                                     existing["id"], now))
                if cursor.rowcount == 1:
                    claim_id = existing["id"]
            if claim_id is None:
                skipped.append({"schedule_id": row["id"], "reason": "already_claimed_or_finished"})
                _advance_after_claim(db, row, due)
                continue
            _advance_after_claim(db, row, due)
            item = public(db.execute("SELECT * FROM schedule WHERE id=?", (row["id"],)).fetchone())
            item.update({
                "claim_id": claim_id, "claim_token": token, "due_ts": due,
                "coalesced": coalesced, "revision": row["revision"],
                "runtime_session": row["runtime_session"], "owner_session": row["session"],
            })
            claimed.append(item)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return claimed, skipped


def claim_is_current(db, claim):
    row = db.execute("SELECT active,revision FROM schedule WHERE id=?", (claim["schedule_id"],)).fetchone()
    return row is not None and row["active"] == 1 and int(row["revision"]) == int(claim["revision"])


def finish_claim(db, token, state, result=None, now=None):
    now = int(time.time()) if now is None else int(now)
    if state not in {"done", "failed", "unknown", "superseded"}:
        raise ValueError("invalid claim finish state")
    if result is not None:
        result = str(result)[:MAX_RESULT]
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT * FROM schedule_claim WHERE token=?", (token,)).fetchone()
        if row is None or row["state"] != "claimed":
            db.execute("ROLLBACK")
            return False
        db.execute("""UPDATE schedule_claim SET state=?,finished=?,result=? WHERE id=? AND state='claimed'""",
                   (state, now, result, row["id"]))
        schedule = db.execute("SELECT kind,active FROM schedule WHERE id=?", (row["schedule_id"],)).fetchone()
        if schedule is not None and schedule["kind"] == "once":
            db.execute("UPDATE schedule SET active=0,next_due=NULL,updated=? WHERE id=?",
                       (now, row["schedule_id"]))
        db.execute("COMMIT")
        return True
    except Exception:
        db.execute("ROLLBACK")
        raise


def record_notification(db, claim_id, state, receipt=None, now=None):
    now = int(time.time()) if now is None else int(now)
    if state not in {"not_sent", "sent", "unknown", "dry_run"}:
        raise ValueError("invalid notification state")
    if receipt is not None:
        receipt = str(receipt)[:200]
    with db:
        db.execute("""INSERT INTO schedule_notification(claim_id,state,receipt,updated) VALUES(?,?,?,?)
            ON CONFLICT(claim_id) DO UPDATE SET state=excluded.state,receipt=excluded.receipt,updated=excluded.updated""",
                   (claim_id, state, receipt, now))


def counts(db):
    schedules = db.execute("""SELECT
        sum(CASE WHEN active=1 THEN 1 ELSE 0 END) AS active,
        sum(CASE WHEN active=0 THEN 1 ELSE 0 END) AS inactive,
        count(*) AS total FROM schedule""").fetchone()
    claims = {row["state"]: row["count"] for row in db.execute(
        "SELECT state,count(*) AS count FROM schedule_claim GROUP BY state")}
    notifications = {row["state"]: row["count"] for row in db.execute(
        "SELECT state,count(*) AS count FROM schedule_notification GROUP BY state")}
    return {"active": schedules["active"] or 0, "inactive": schedules["inactive"] or 0,
            "total": schedules["total"] or 0, "claims": claims, "notifications": notifications}


def execute_counts_path(path):
    with closing(connect(path)) as db:
        return counts(db)
