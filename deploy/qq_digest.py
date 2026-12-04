"""Daily owner-only proactive digest. Distinct from interactive and event routes."""
import asyncio
from contextlib import closing
from datetime import datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")
STATE = Path("/var/lib/pa-qq")
REPORT = Path("/var/lib/pa-qq-report/latest.md")
CLOCK = time(8, 30)
LATEST = time(12, 0)


def read_report(path, now):
    if now.tzinfo is None:
        raise ValueError("time must be timezone-aware")
    now = now.astimezone(ZONE)
    if not CLOCK <= now.time() < LATEST:
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        attrs = os.fstat(f.fileno())
        if not stat.S_ISREG(attrs.st_mode) or not 0 < attrs.st_size <= 65536:
            return None
        created = datetime.fromtimestamp(attrs.st_mtime, ZONE)
        if not (created.date() == now.date() and created.time() >= CLOCK
                and created <= now + timedelta(seconds=5)):
            return None
        body = f.read(65537)
    header = f"{now:%m/%d} AI 早报".encode("utf-8")
    if not body.startswith(header) or len(body) > 65536:
        return None
    message = body.decode("utf-8").strip()
    if len(message.encode("utf-8")) > 3760:
        message = body[:3600].decode("utf-8", "ignore").rsplit("\n", 1)[0]
        message += "\n（长文已截短，发「日报」可再次查看摘要。）"
    return message


def writeback_digest(day, body, receipt, owner, *, chat_socket="/run/pa-qq-chat/chat.sock"):
    if not Path(chat_socket).exists():
        return False
    from assistant_cli import outbound_bus
    import hashlib, time
    oid = hashlib.sha256(("digest:" + str(day)).encode()).hexdigest()
    row = {"id": oid, "kind": "daily_digest", "source_task_id": f"digest-{day}",
           "session": outbound_bus.owner_session(owner), "payload_type": "text",
           "summary": f"{day} AI 早报", "body": body,
           "accepted_at": int(time.time()), "receipt": receipt or "accepted"}
    return outbound_bus.writeback_via_chat(chat_socket, row, timeout=5)


def dispatch(db, now, body, sender, *, writeback=None):
    if not body:
        return "skipped_not_fresh"
    day = now.astimezone(ZONE).date().isoformat()
    # This script is also installed standalone on the sender. Old delivery
    # ledgers can be missing an acceptance that happened after the snapshot.
    guard = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='recovery_guard'").fetchone()
    if guard and db.execute("SELECT 1 FROM recovery_guard").fetchone():
        return "recovery_hold"
    db.execute("""CREATE TABLE IF NOT EXISTS digest_delivery(
        day TEXT PRIMARY KEY, state TEXT NOT NULL, attempted TEXT NOT NULL,
        receipt TEXT)""")
    with db:
        if db.execute("INSERT OR IGNORE INTO digest_delivery VALUES(?, 'unknown', ?, NULL)",
                      (day, now.isoformat())).rowcount != 1:
            state = db.execute("SELECT state FROM digest_delivery WHERE day=?", (day,)).fetchone()[0]
            if state == "not_delivered":
                return "previous_not_delivered"
            if state == "conflict":
                return "receipt_conflict"
            return "skipped_duplicate" if state == "accepted" else "unknown_previous_attempt"
    try:
        received = sender(body)
        if not isinstance(received, str) or not received:
            return "unknown_no_receipt"
    except Exception as e:
        # Don't log server bodies, recipient IDs, URLs or credentials.
        code = re.search(r'["\']?code["\']?\s*[:=]\s*(\d{3,12})\b', str(e))
        http = re.search(r"QQ Bot API error \[(\d{3})\]", str(e))
        labels = {"permission": ("权限","permission","not allowed","未开通"),
                  "active": ("主动","proactive"), "recent_contact": ("24小时","24 小时","24 hours")}
        suffix = "".join(":"+k for k,v in labels.items() if any(a in str(e).lower() for a in v))
        label = type(e).__name__ + (":HTTP"+http.group(1) if http else "") + suffix
        # Never automatically retry: the provider might have accepted before
        # returning an ambiguous response.
        return "not_confirmed:" + label + (":" + code.group(1) if code else "")
    with db:
        changed = db.execute("""UPDATE digest_delivery SET state='accepted',receipt=?
            WHERE day=? AND attempted=? AND state='unknown'""", (received, day, now.isoformat()))
        if not changed.rowcount:
            row = db.execute("SELECT state,receipt FROM digest_delivery WHERE day=? AND attempted=?",
                             (day, now.isoformat())).fetchone()
            if not row:
                return "receipt_conflict"
            if tuple(row) != ("accepted", received):
                db.execute("""CREATE TABLE IF NOT EXISTS digest_receipt_conflict(
                    day TEXT PRIMARY KEY, attempted TEXT NOT NULL, previous_state TEXT NOT NULL,
                    previous_reference TEXT, callback_reference TEXT NOT NULL)""")
                db.execute("INSERT OR IGNORE INTO digest_receipt_conflict VALUES(?,?,?,?,?)",
                           (day, now.isoformat(), row[0], row[1], received))
                db.execute("UPDATE digest_delivery SET state='conflict' WHERE day=? AND attempted=?",
                           (day, now.isoformat()))
                return "receipt_conflict"
    if writeback is not None:
        try:
            writeback(day, body, received)
        except Exception:
            pass
    return "accepted"


async def send(body, owner, cfg):
    import httpx
    from qqbot_agent_sdk import QQApiClient
    logging.disable(logging.CRITICAL)
    a = QQApiClient(cfg["app_id"], cfg["client_secret"])
    async with httpx.AsyncClient() as h:
        a.setup(h)
        message = a.build_text_body(body, markdown=False)
        # No reply-to event ID: this is a true proactive send.
        reply = await asyncio.wait_for(a.post_c2c_message(owner, message), timeout=20)
    return reply.get("id") if isinstance(reply, dict) else None


def main():
    now = datetime.now(ZONE)
    body = read_report(REPORT, now)
    if not body:
        print("QQ digest skipped: no eligible fresh report", flush=True)
        return 0
    owner = (STATE / "owner").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("invalid owner")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    with closing(sqlite3.connect(STATE / "digest-delivery.sqlite", timeout=5)) as db:
        result = dispatch(db, now, body, lambda content: asyncio.run(send(content, owner, cfg)),
                          writeback=lambda d, b, r: writeback_digest(d, b, r, owner))
    print("QQ digest " + result, flush=True)
    return 0 if result in {"accepted","skipped_duplicate","recovery_hold"} else 3


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("QQ digest failed: "+type(exc).__name__,file=sys.stderr)
        sys.exit(4)
