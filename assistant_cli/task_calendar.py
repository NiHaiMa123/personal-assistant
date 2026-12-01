"""Import a bounded iCalendar VTODO export into the local reminder database."""
import argparse
from pathlib import Path
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
import time

from . import tasks
from .__main__ import connect, state_path

LIMIT = 1024 * 1024
FIELDS = {"UID", "SUMMARY", "DUE", "SEQUENCE", "STATUS", "COMPLETED"}
LEDGER = """CREATE TABLE IF NOT EXISTS calendar_task_import (
    task_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL, fingerprint TEXT NOT NULL,
    local_revision INTEGER NOT NULL, status TEXT NOT NULL
)"""


def text_value(raw):
    def unescape(match):
        ch = match[1]
        if ch in ("N", "n"):
            return "\n"
        if ch in ("\\", ",", ";"):
            return ch
        raise ValueError("invalid calendar text escape")
    return re.sub(r"\\(.|$)", unescape, raw)


def utc_seconds(raw):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", raw):
        raise ValueError("use a UTC date-time ending in Z")
    try:
        return int(datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError("invalid UTC date-time") from None


@dataclass(frozen=True)
class Todo:
    uid: str
    sequence: int
    status: str
    title: str
    due: int

    @classmethod
    def parse(cls, fields):
        uid = text_value(fields.get("UID", ""))
        sequence = fields.get("SEQUENCE", "0")
        status = fields.get("STATUS", "COMPLETED" if "COMPLETED" in fields else "NEEDS-ACTION").upper()
        statuses = {"NEEDS-ACTION": "open", "IN-PROCESS": "open", "COMPLETED": "done", "CANCELLED": "canceled"}
        if not uid.strip() or len(uid) > 1024 or not re.fullmatch(r"[0-9]{1,10}", sequence) or int(sequence) > 2147483647:
            raise ValueError("invalid VTODO UID or SEQUENCE")
        if status not in statuses or ("COMPLETED" in fields and status != "COMPLETED"):
            raise ValueError("invalid VTODO completion status")
        if "COMPLETED" in fields:
            utc_seconds(fields["COMPLETED"])
        if statuses[status] != "open":
            return cls(uid, int(sequence), statuses[status], "", 0)
        title = " ".join(text_value(fields.get("SUMMARY", "")).split())
        if not title or len(title) > 160:
            raise ValueError("open VTODO needs a SUMMARY of at most 160 characters")
        return cls(uid, int(sequence), "open", title, utc_seconds(fields.get("DUE", "")))


def read_calendar(data):
    if len(data) > LIMIT:
        raise ValueError("calendar exceeds 1 MiB")
    # Unfold bytes first because exporters can fold inside a UTF-8 character.
    unfolded = re.sub(b"\r?\n[ \t]", b"", data).replace(b"\r\n", b"\n")
    if b"\r" in unfolded or b"\0" in unfolded:
        raise ValueError("invalid control character in calendar")
    lines = unfolded.decode("utf-8-sig").split("\n")
    stack, items, fields = [], [], {}
    seen_calendar = False
    for line in filter(None, lines):
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError("invalid calendar content line")
        name, _, params = key.upper().partition(";")
        if name == "BEGIN":
            component = value.upper()
            if not stack:
                if seen_calendar or component != "VCALENDAR":
                    raise ValueError("expected one VCALENDAR")
                seen_calendar = True
            if component == "VTODO":
                if stack != ["VCALENDAR"]:
                    raise ValueError("unexpected nested VTODO")
                fields = {}
            stack.append(component)
        elif name == "END":
            if not stack or value.upper() != stack.pop():
                raise ValueError("unbalanced calendar components")
            if value.upper() == "VTODO":
                items.append(Todo.parse(fields))
        elif not stack:
            raise ValueError("property outside calendar")
        elif stack == ["VCALENDAR"] and name == "METHOD":
            raise ValueError("use a calendar export without a scheduling METHOD")
        elif stack == ["VCALENDAR", "VTODO"]:
            if name in {"RRULE", "RDATE", "EXDATE", "RECURRENCE-ID"}:
                raise ValueError("recurring tasks require explicit occurrences")
            if name in FIELDS:
                if name in fields:
                    raise ValueError("duplicate VTODO property")
                if params and not ((name in {"DUE", "COMPLETED"} and params == "VALUE=DATE-TIME")
                                   or (name == "SUMMARY" and re.fullmatch(r"LANGUAGE=[A-Z0-9-]+", params))):
                    raise ValueError("unsupported VTODO property parameters")
                fields[name] = value
    if stack or not seen_calendar:
        raise ValueError("incomplete calendar")
    return items


def apply(db, item, source, lead, now):
    task_id = "cal_" + hashlib.sha256((source + "\0" + item.uid).encode()).hexdigest()[:48]
    digest = hashlib.sha256(json.dumps([item.status, item.title, item.due]).encode()).hexdigest()
    previous = db.execute("SELECT * FROM calendar_task_import WHERE task_id=?", (task_id,)).fetchone()
    revision = previous["local_revision"] if previous else 0
    if previous:
        if item.sequence < previous["sequence"]:
            return "stale"
        if item.sequence == previous["sequence"]:
            if digest != previous["fingerprint"]:
                raise ValueError("conflicting content for the same calendar sequence")
            return "unchanged"
    task = tasks.current(db, task_id)
    if (task["revision"] if task else 0) != revision:
        raise ValueError("task was independently edited; review the local revision")
    if previous and previous["status"] != "open" and item.status != previous["status"]:
        raise ValueError("closed calendar task changed status; use a new UID for a new obligation")
    if item.status == "open":
        revision = tasks.set_task(db, task_id=task_id, title=item.title, due=item.due,
                                  opens=item.due-lead*60, closes=item.due, evidence="reported",
                                  source="calendar/" + source, expected=revision, now=now)
    elif task and task["status"] == "open":
        revision = tasks.close_task(db, task_id, expected=revision, status=item.status, now=now)
    # Retain a tombstone even if the first export we see contains a closure.
    db.execute("INSERT OR REPLACE INTO calendar_task_import VALUES (?,?,?,?,?)",
               (task_id, item.sequence, digest, revision, item.status))
    if item.status != "open":
        return item.status
    return "updated" if previous else "created"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path)
    p.add_argument("--source", required=True, help="stable local name for this calendar")
    p.add_argument("--lead-minutes", type=int, default=30)
    args = p.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.source) or not 1 <= args.lead_minutes <= 10080:
        p.error("use a short source ID and a lead time between 1 minute and 7 days")
    try:
        items = read_calendar(sys.stdin.buffer.read(LIMIT + 1))
        counts = dict.fromkeys(("created", "updated", "done", "canceled", "unchanged", "stale"), 0)
        with closing(connect(args.db or state_path())) as db:
            tasks.init(db)
            with tasks.transaction(db):
                if db.execute("SELECT 1 FROM recovery_guard").fetchone():
                    raise ValueError("restored database is on hold")
                db.execute(LEDGER)
                now = int(time.time())
                for item in sorted(items, key=lambda row: (row.uid, row.sequence)):
                    counts[apply(db, item, args.source, args.lead_minutes, now)] += 1
    except ValueError as exc:
        p.error(str(exc))
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
