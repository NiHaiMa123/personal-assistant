"""Dynamic subscription watchers for GitHub releases, public webpages, and JSON feeds."""
from contextlib import closing
from datetime import timedelta, timezone
import hashlib
from html.parser import HTMLParser
import ipaddress
import json
from pathlib import Path
import re
import socket
import sqlite3
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from . import ops_broker

DEFAULT_DB = "/var/lib/pa-qq-chat/watchers.sqlite"
BEIJING = timezone(timedelta(hours=8))
KINDS = ("github_release", "webpage_diff", "json_feed")
STATUSES = ("active", "paused")
MAX_FETCH_BYTES = 512 * 1024
MAX_EXCERPT = 500
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}$")


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript", "svg"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip == 0 and data:
            self._parts.append(data)

    def text(self):
        return " ".join(" ".join(self._parts).split())


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    init(db)
    return db


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS watcher(
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('github_release','webpage_diff','json_feed')),
            target TEXT NOT NULL,
            rule TEXT,
            interval_minutes INTEGER NOT NULL CHECK(interval_minutes >= 5 AND interval_minutes <= 10080),
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused')),
            session TEXT NOT NULL DEFAULT '',
            last_fingerprint TEXT,
            last_summary TEXT,
            last_checked_at INTEGER,
            last_changed_at INTEGER,
            next_check_at INTEGER NOT NULL,
            mute_until INTEGER,
            last_error TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_due ON watcher(status, next_check_at);
        CREATE TABLE IF NOT EXISTS watcher_event(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            watcher_id TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            summary TEXT NOT NULL,
            delivery_status TEXT NOT NULL,
            receipt TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_event_wid ON watcher_event(watcher_id, observed_at DESC);
    """)
    db.commit()


def _slugify(value, fallback="watch"):
    raw = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")[:48]
    return raw or fallback


def validate_public_url(url, *, allow_private=False):
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() != "https":
        raise ValueError("only https URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL host required")
    port = parsed.port
    if port is not None and port not in (443,):
        raise ValueError("only standard HTTPS port 443 is allowed")
    if allow_private:
        return parsed.geturl()
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("private or local host rejected")
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("non-public IP address rejected")
    except ValueError as exc:
        if "rejected" in str(exc):
            raise
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError as dns_exc:
            raise ValueError(f"DNS lookup failed for {host}") from dns_exc
        if not infos:
            raise ValueError(f"no DNS results for {host}")
        for _, _, _, _, sockaddr in infos:
            addr = sockaddr[0].split("%", 1)[0]
            ip = ipaddress.ip_address(addr)
            if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                raise ValueError("host resolved to non-public IP address")
    return parsed.geturl()


def validate_target(kind, target, *, allow_private=False):
    if kind not in KINDS:
        raise ValueError(f"unsupported watcher kind: {kind}")
    target = (target or "").strip()
    if kind == "github_release":
        if not REPO_RE.fullmatch(target):
            raise ValueError("github_release target must be owner/repo")
        return target
    return validate_public_url(target, allow_private=allow_private)


def add_watcher(db, *, name, kind, target, interval_minutes=60, rule=None, session="",
                ident=None, now=None, allow_private=False):
    now = int(time.time()) if now is None else int(now)
    target = validate_target(kind, target, allow_private=allow_private)
    interval = max(5, min(10080, int(interval_minutes or 60)))
    name = " ".join(str(name or target).split())[:80]
    if not name:
        raise ValueError("watcher name required")
    base = _slugify(ident or name or target)
    wid = base
    suffix = 1
    while db.execute("SELECT 1 FROM watcher WHERE id=?", (wid,)).fetchone() is not None:
        suffix += 1
        wid = f"{base[:40]}-{suffix}"
    db.execute(
        """INSERT INTO watcher(id, name, kind, target, rule, interval_minutes, status, session,
                               next_check_at, created_at, updated_at)
           VALUES(?,?,?,?,?,?,'active',?,?,?,?)""",
        (wid, name, kind, target, (str(rule).strip()[:200] if rule else None), interval, session or "", now, now, now),
    )
    db.commit()
    return get_watcher(db, wid)


def get_watcher(db, ident):
    row = db.execute("SELECT * FROM watcher WHERE id=?", (ident,)).fetchone()
    return dict(row) if row else None


def list_watchers(db, status=None):
    if status:
        rows = db.execute("SELECT * FROM watcher WHERE status=? ORDER BY created_at, id", (status,)).fetchall()
    else:
        rows = db.execute("SELECT * FROM watcher ORDER BY created_at, id").fetchall()
    return [dict(r) for r in rows]


def summary_readonly(path):
    """Return read-only aggregate active/paused/total counts, never targets or URLs."""
    if not path:
        return {"available": False}
    try:
        target = Path(path)
        if not target.is_file():
            return {"available": False}
        db = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except (OSError, sqlite3.Error, ValueError):
        return {"available": False}
    try:
        counts = {
            str(status): int(count)
            for status, count in db.execute("SELECT status, count(*) FROM watcher GROUP BY status")
        }
        return {
            "available": True,
            "active": counts.get("active", 0),
            "paused": counts.get("paused", 0),
            "total": sum(counts.values()),
        }
    except sqlite3.Error:
        return {"available": False}
    finally:
        db.close()


def update_watcher(db, ident, *, interval_minutes=None, rule=None, name=None, now=None):
    now = int(time.time()) if now is None else int(now)
    row = get_watcher(db, ident)
    if row is None:
        raise ValueError("unknown watcher")
    new_interval = row["interval_minutes"] if interval_minutes is None else max(5, min(10080, int(interval_minutes)))
    new_rule = row["rule"] if rule is None else (str(rule).strip()[:200] or None)
    new_name = row["name"] if name is None else (" ".join(str(name).split())[:80] or row["name"])
    db.execute(
        "UPDATE watcher SET name=?, interval_minutes=?, rule=?, next_check_at=min(next_check_at, ?), updated_at=? WHERE id=?",
        (new_name, new_interval, new_rule, now + new_interval * 60, now, ident),
    )
    db.commit()
    return get_watcher(db, ident)


def set_status(db, ident, status, now=None):
    if status not in STATUSES:
        raise ValueError("status must be active or paused")
    now = int(time.time()) if now is None else int(now)
    if get_watcher(db, ident) is None:
        raise ValueError("unknown watcher")
    db.execute("UPDATE watcher SET status=?, updated_at=? WHERE id=?", (status, now, ident))
    db.commit()
    return get_watcher(db, ident)


def mute_watcher(db, ident, until_ts, now=None):
    now = int(time.time()) if now is None else int(now)
    if get_watcher(db, ident) is None:
        raise ValueError("unknown watcher")
    db.execute("UPDATE watcher SET mute_until=?, updated_at=? WHERE id=?", (int(until_ts), now, ident))
    db.commit()
    return get_watcher(db, ident)


def remove_watcher(db, ident):
    cur = db.execute("DELETE FROM watcher WHERE id=?", (ident,))
    db.execute("DELETE FROM watcher_event WHERE watcher_id=?", (ident,))
    db.commit()
    return cur.rowcount > 0


def _http_get(url, headers=None, timeout=15):
    req = Request(url, headers={"User-Agent": "personal-assistant-watcher/1.0", **(headers or {})})
    with urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_FETCH_BYTES)
        charset = resp.headers.get_content_charset() or "utf-8"
        return data.decode(charset, errors="replace")


def _extract_json_path(obj, path):
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def observe_watcher(row, *, fetcher=None, allow_private=False):
    kind = row["kind"]
    target = validate_target(kind, row["target"], allow_private=allow_private or fetcher is not None)
    rule = (row.get("rule") or "").strip()
    fetch = fetcher or _http_get
    if kind == "github_release":
        url = f"https://api.github.com/repos/{target}/releases/latest"
        raw = fetch(url)
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, list) and data:
            data = data[0]
        if not isinstance(data, dict):
            raise ValueError("invalid github release payload")
        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        if not tag:
            raise ValueError("missing release tag")
        published = str(data.get("published_at") or "")
        body = " ".join(str(data.get("body") or "").split())[:240]
        fp_src = f"{tag}|{published}|{data.get('id') or ''}"
        fp = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
        summary = f"{target} 最新版本 {tag}" + (f"（发布 {published}）" if published else "")
        if body:
            summary = f"{summary}：{body}"
        return fp, summary[:MAX_EXCERPT]

    if kind == "json_feed":
        raw = fetch(target)
        data = json.loads(raw) if isinstance(raw, str) else raw
        selected = _extract_json_path(data, rule) if rule else data
        canonical = json.dumps(selected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fp = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        excerpt = canonical[:MAX_EXCERPT]
        summary = f"{row['name']} 数据更新：{excerpt}"
        return fp, summary[:MAX_EXCERPT]

    raw = str(fetch(target))
    parser = _TextExtractor()
    parser.feed(raw)
    text = parser.text()
    if rule:
        try:
            m = re.search(rule, text, flags=re.IGNORECASE)
            excerpt = m.group(0) if m else ""
        except re.error:
            excerpt = text if rule.lower() in text.lower() else ""
    else:
        excerpt = text[:MAX_EXCERPT]
    fp = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16]
    summary = f"{row['name']} 页面变化：{excerpt[:MAX_EXCERPT] or '(规则暂未命中)'}"
    return fp, summary[:MAX_EXCERPT]


def _is_muted(watcher_row, now, policy_path=None):
    if watcher_row.get("mute_until") and int(watcher_row["mute_until"]) > now:
        return True
    try:
        policy = ops_broker.read_policy(policy_path)
    except Exception:
        policy = {}
    mute = policy.get("mute_until")
    if isinstance(mute, (int, float)) and int(mute) > now:
        return True
    if isinstance(mute, dict):
        for key in ("all", "watchers"):
            val = mute.get(key)
            if isinstance(val, (int, float)) and int(val) > now:
                return True
    return False


def _deliver_change(watcher_row, fp, summary, now, *, sender=None, ledger_path=None, chat_socket=None, gateway=None):
    from . import outbound_bus
    body = f"订阅监控更新【{watcher_row['name']}】：\n{summary}"
    raw_session = watcher_row.get("session") or ""
    session = raw_session if outbound_bus.valid_session(raw_session) else outbound_bus.SERVICE_SESSION
    if ledger_path is not None:
        wb = (lambda row: outbound_bus.writeback_via_chat(chat_socket, row)) if chat_socket else None
        with closing(outbound_bus.connect(ledger_path)) as ldb:
            res = outbound_bus.deliver_text(
                ldb,
                sender=lambda row, phase, _ref: sender(row["body"], watcher_row),
                gateway=gateway,
                writeback=wb,
                now=now,
                kind="watcher",
                source_task_id=f"watcher-{watcher_row['id']}",
                dedupe_key=f"watcher:{watcher_row['id']}:{fp}",
                body=body,
                session=session,
                summary=summary[:200],
                critical=False,
            )
        receipt = outbound_bus.accepted_receipt(res)
        return ("sent" if receipt else "unknown"), receipt
    receipt = sender(body, watcher_row)
    if isinstance(receipt, str) and receipt.strip():
        if chat_socket:
            oid = hashlib.sha256(f"watcher:{watcher_row['id']}:{fp}".encode()).hexdigest()
            try:
                outbound_bus.writeback_via_chat(chat_socket, {
                    "id": oid,
                    "kind": "watcher",
                    "source_task_id": f"watcher-{watcher_row['id']}",
                    "session": session,
                    "payload_type": "text",
                    "summary": summary[:200],
                    "body": body,
                    "accepted_at": now,
                    "receipt": receipt.strip(),
                })
            except Exception:
                pass
        return "sent", receipt.strip()
    return "unknown", None


def check_watcher(db, ident, *, fetcher=None, now=None, sender=None, ledger_path=None,
                  chat_socket=None, gateway=None, policy_path=None, allow_private=False):
    now = int(time.time()) if now is None else int(now)
    row = get_watcher(db, ident)
    if row is None:
        raise ValueError("unknown watcher")
    next_due = now + int(row["interval_minutes"]) * 60
    try:
        fp, summary = observe_watcher(row, fetcher=fetcher, allow_private=allow_private)
    except Exception as exc:
        db.execute(
            "UPDATE watcher SET last_checked_at=?, next_check_at=?, last_error=?, updated_at=? WHERE id=?",
            (now, next_due, type(exc).__name__ + ": " + str(exc)[:180], now, ident),
        )
        db.commit()
        return {"id": ident, "status": "error", "error": type(exc).__name__}

    if row["last_fingerprint"] is None:
        db.execute(
            """UPDATE watcher SET last_fingerprint=?, last_summary=?, last_checked_at=?,
                                  last_changed_at=?, next_check_at=?, last_error=NULL, updated_at=?
               WHERE id=?""",
            (fp, summary, now, now, next_due, now, ident),
        )
        db.execute(
            "INSERT INTO watcher_event(watcher_id, observed_at, fingerprint, summary, delivery_status) VALUES(?,?,?,?,?)",
            (ident, now, fp, summary, "baseline_initialized"),
        )
        db.commit()
        return {"id": ident, "status": "baseline_initialized", "fingerprint": fp, "summary": summary}

    if row["last_fingerprint"] == fp:
        db.execute(
            "UPDATE watcher SET last_checked_at=?, next_check_at=?, last_error=NULL, updated_at=? WHERE id=?",
            (now, next_due, now, ident),
        )
        db.commit()
        return {"id": ident, "status": "unchanged", "fingerprint": fp}

    delivery_status = "changed_no_sender"
    receipt = None
    if _is_muted(row, now, policy_path=policy_path):
        delivery_status = "muted"
    elif sender is not None:
        delivery_status, receipt = _deliver_change(
            row, fp, summary, now, sender=sender, ledger_path=ledger_path,
            chat_socket=chat_socket, gateway=gateway,
        )
    db.execute(
        """UPDATE watcher SET last_fingerprint=?, last_summary=?, last_checked_at=?,
                              last_changed_at=?, next_check_at=?, last_error=NULL, updated_at=?
           WHERE id=?""",
        (fp, summary, now, now, next_due, now, ident),
    )
    db.execute(
        "INSERT INTO watcher_event(watcher_id, observed_at, fingerprint, summary, delivery_status, receipt) VALUES(?,?,?,?,?,?)",
        (ident, now, fp, summary, delivery_status, receipt),
    )
    db.commit()
    return {"id": ident, "status": "changed", "delivery": delivery_status, "fingerprint": fp, "summary": summary}


def check_due(db, *, limit=5, fetcher=None, now=None, sender=None, ledger_path=None,
              chat_socket=None, gateway=None, policy_path=None, allow_private=False):
    now = int(time.time()) if now is None else int(now)
    due_rows = db.execute(
        "SELECT id FROM watcher WHERE status='active' AND next_check_at<=? ORDER BY next_check_at, id LIMIT ?",
        (now, max(1, int(limit))),
    ).fetchall()
    counts = {"due": len(due_rows), "baseline_initialized": 0, "unchanged": 0,
              "changed": 0, "muted": 0, "error": 0, "sent": 0}
    for r in due_rows:
        res = check_watcher(
            db, r["id"], fetcher=fetcher, now=now, sender=sender,
            ledger_path=ledger_path, chat_socket=chat_socket, gateway=gateway,
            policy_path=policy_path, allow_private=allow_private,
        )
        st = res["status"]
        counts[st] = counts.get(st, 0) + 1
        if res.get("delivery") == "sent":
            counts["sent"] += 1
        elif res.get("delivery") == "muted":
            counts["muted"] += 1
    return counts
