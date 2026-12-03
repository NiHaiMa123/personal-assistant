"""Credential-free handoff from verified Gemini capture to the existing quota notifier."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
from zoneinfo import ZoneInfo

UTC = timezone.utc
CST = ZoneInfo("Asia/Shanghai")
SCHEMA = 1
CAP = 16
MAX_BYTES = 8192
SNAPSHOT_AGE = 18 * 60
POST_AGE = 3 * 3600
FUTURE = 180
PUBLIC = re.compile(r"https://x\.com/(_mohansolo|_anshulr)/status/([1-9][0-9]{14,24})")
AUTHOR = {"_mohansolo": "Varun Mohan", "_anshulr": "Anshul Ramachandran"}
TEXT = {
    "hint": ("间接线索 · 未确认", "已核对原帖。它可能指向额度重置，但回复上下文还不能独立确认。"),
    "planned": ("预告 · 尚未生效", "原帖提到计划重置，尚无完成确认。"),
    "confirmed": ("原帖确认", "原帖确认有一轮公开额度重置，不等于你的账号已经到账。"),
    "corrected": ("更正", "原帖更正了之前的重置消息，请以更新后的说法为准。"),
    "cancelled": ("取消", "原帖表示先前所说的重置不进行了。"),
    "delayed": ("推迟", "原帖表示重置推迟，暂不按原计划判断。"),
}
LOW = frozenset(("hint", "planned"))
RANK = {k: i for i, k in enumerate(("hint", "planned", "delayed", "confirmed", "corrected", "cancelled"))}


def _event(row):
    if not isinstance(row, list) or len(row) != 4:
        raise ValueError("invalid reset event")
    kind, url, published, observed = row
    source = PUBLIC.fullmatch(url) if isinstance(url, str) else None
    if (not source or not isinstance(kind, str) or kind not in TEXT
            or type(published) is not int or type(observed) is not int
            or not 0 < published <= observed + FUTURE):
        raise ValueError("invalid reset event metadata")
    return kind, source.group(1), source.group(2), published, observed


def _fresh(now, published, observed):
    return now - POST_AGE <= published <= now + FUTURE and now - POST_AGE <= observed <= now + FUTURE


def _clock(now):
    return int(time.time()) if now is None else now


def export_snapshot(db_path, path, *, now=None):
    """Copy only public identifiers, assessed category, and timestamps."""
    now = _clock(now)
    uri = Path(db_path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        mark = db.execute("SELECT value FROM gemini_monitor_meta WHERE key='last_success'").fetchone()
        if not mark or not -60 <= now - int(mark[0]) <= SNAPSHOT_AGE:
            raise ValueError("no recent successful capture")
        rows = db.execute("""
            SELECT o.assessment, o.source_url, p.published, o.created
            FROM gemini_monitor_outbox o
            JOIN gemini_monitor_post p ON p.url=o.source_url
            JOIN gemini_monitor_story s ON s.story_key=o.story_key
            WHERE o.status='pending' AND o.created>? AND p.published>?
              AND o.assessment=s.assessment AND o.source_url=s.source_url
            ORDER BY o.id DESC LIMIT ?
        """, (now-POST_AGE, now-POST_AGE, CAP)).fetchall()
    doc = {"schema": SCHEMA, "generated": now, "capture": int(mark[0]), "events": [list(r) for r in rows]}
    _parse(doc, now)
    raw = json.dumps(doc, separators=(",", ":")).encode("ascii")
    if len(raw) > MAX_BYTES:
        raise ValueError("oversize snapshot")
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".gemini-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return len(rows)


def _parse(doc, now):
    if (not isinstance(doc, dict) or set(doc) != {"schema", "generated", "capture", "events"}
            or type(doc["schema"]) is not int or doc["schema"] != SCHEMA
            or type(doc["generated"]) is not int or type(doc["capture"]) is not int
            or not -60 <= now - doc["generated"] <= SNAPSHOT_AGE
            or not -60 <= now - doc["capture"] <= SNAPSHOT_AGE
            or doc["capture"] > doc["generated"] + 60
            or not isinstance(doc["events"], list) or len(doc["events"]) > CAP):
        raise ValueError("invalid or stale snapshot")
    items = [_event(r) for r in doc["events"]]
    if any(r[4] > doc["capture"] + 60 for r in items):
        raise ValueError("event beyond capture watermark")
    if len({(r[0], r[2]) for r in items}) != len(items):
        raise ValueError("duplicate snapshot assessment")
    return items


def load_snapshot(path, *, now=None):
    now = _clock(now)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("expected a snapshot file")
        raw = handle.read(MAX_BYTES + 1)
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("invalid snapshot size")
    return _parse(json.loads(raw), now)


def merge(db, existing, events, *, now, activated):
    """Use the legacy single notifier and its pre-send durable alerts table."""
    stamp = int(now.timestamp())
    if type(activated) is not int or not 0 < activated <= stamp:
        return existing
    db.execute("CREATE TABLE IF NOT EXISTS alerts(id text primary key, status text not null, observed text not null)")
    if not db.execute("SELECT 1 FROM alerts WHERE id='baseline'").fetchone():
        return existing  # let the legacy scanner initialize normally; never replay the window
    out = list(existing)
    for kind, author, pid, published, observed in sorted(events, key=lambda r: (r[3], r[4], r[2], RANK[r[0]])):
        if min(published, observed) <= activated or not _fresh(stamp, published, observed):
            continue
        key = "hint:" + pid if kind in LOW else pid if kind == "confirmed" else f"gemini:{kind}:{pid}"
        out = [row for row in out if not (row[1] in ("gemini", "gemini-verified") and row[0] in (pid, "hint:" + pid, key))]
        if kind in LOW and db.execute("SELECT 1 FROM alerts WHERE id=?", (pid,)).fetchone():
            continue  # no lower confidence alert after an attempted confirmation
        out.append((key, "gemini-verified", datetime.fromtimestamp(published, tz=UTC),
                    {"assessment": kind, "author": author}))
    return out


def render(row):
    _, _, published, item = row
    label, meaning = TEXT[item["assessment"]]
    name = AUTHOR[item["author"]]
    return (f"Antigravity 额度 · {label}\n{published.astimezone(CST):%m/%d %H:%M} 北京时间 · {name}\n"
            f"{meaning}\n查看 Antigravity 用量页核对；不外推到 Gemini 网页、CLI 或 API。\n来源：已核对的 X 原帖")


def integrate(db, rows, *, now, activation, path):
    """Fail closed for the supplement without interrupting the existing source."""
    if not activation or not path:
        return rows
    try:
        if not re.fullmatch(r"[1-9][0-9]{9}", activation):
            raise ValueError("invalid activation")
        return merge(db, rows, load_snapshot(path, now=int(now.timestamp())),
                     now=now, activated=int(activation))
    except (ValueError, OSError, TypeError, sqlite3.Error):
        print("Gemini verified supplement unavailable", flush=True)
        return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    a = parser.parse_args(argv)
    try:
        print("Gemini public snapshot rows:", export_snapshot(a.db, a.output))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, "Gemini snapshot unavailable: " + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
