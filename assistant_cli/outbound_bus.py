"""Unified idempotent outbound bus for owner-facing QQ delivery.

Producers write every proactive text/file intent to the shared delivery ledger
before any platform-visible send.  A process may deliver synchronously through
this module; the long-running QQ delivery daemon uses the same state machine to
finish rows that were interrupted before a user-visible boundary.  Rows whose
send outcome is unknown are never retried automatically.
"""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import subprocess
import time

from . import session_ledger
from .backup import on_recovery_hold
from .owner_tools import exchange

MAX_TEXT_BYTES = 3600
MAX_SUMMARY_BYTES = 420
MAX_KIND = 64
MAX_SOURCE = 180
MAX_DEDUPE = 220
MAX_FILE = session_ledger.MAX_FILE
GATEWAY_WARNING = "\n（提示：当前接收网关离线，回复可能无法送达。）"
SERVICE_SESSION = "f" * 64
TERMINAL = {"accepted", "unknown", "owner_received", "failed", "cancelled"}
RECOVERABLE = {"unsent", "claimed", "uploading", "uploaded"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbound_message(
    id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    payload_type TEXT NOT NULL CHECK(payload_type IN ('text','file')),
    kind TEXT NOT NULL,
    source_task_id TEXT NOT NULL,
    session TEXT NOT NULL,
    target TEXT NOT NULL,
    body TEXT NOT NULL,
    summary TEXT NOT NULL,
    filename TEXT,
    file_type INTEGER,
    sha256 TEXT,
    size INTEGER,
    payload BLOB,
    state TEXT NOT NULL,
    upload_ref TEXT,
    receipt TEXT,
    detail TEXT,
    critical INTEGER NOT NULL DEFAULT 0,
    gateway_attempted INTEGER NOT NULL DEFAULT 0,
    context_written INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    claim_expires INTEGER,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    accepted_at INTEGER,
    owner_received_at INTEGER
);
CREATE INDEX IF NOT EXISTS outbound_message_state ON outbound_message(state,updated);
CREATE INDEX IF NOT EXISTS outbound_message_context ON outbound_message(context_written,state);
CREATE TABLE IF NOT EXISTS outbound_transition(
    id INTEGER PRIMARY KEY,
    outbound_id TEXT NOT NULL,
    state TEXT NOT NULL,
    detail TEXT,
    created INTEGER NOT NULL
);
"""


def init(db):
    if on_recovery_hold(db):
        return
    with db:
        db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(outbound_message)")}
    additions = {
        "critical": "ALTER TABLE outbound_message ADD COLUMN critical INTEGER NOT NULL DEFAULT 0",
        "gateway_attempted": "ALTER TABLE outbound_message ADD COLUMN gateway_attempted INTEGER NOT NULL DEFAULT 0",
        "context_written": "ALTER TABLE outbound_message ADD COLUMN context_written INTEGER NOT NULL DEFAULT 0",
        "claim_token": "ALTER TABLE outbound_message ADD COLUMN claim_token TEXT",
        "claim_expires": "ALTER TABLE outbound_message ADD COLUMN claim_expires INTEGER",
        "accepted_at": "ALTER TABLE outbound_message ADD COLUMN accepted_at INTEGER",
        "owner_received_at": "ALTER TABLE outbound_message ADD COLUMN owner_received_at INTEGER",
    }
    with db:
        for column, statement in additions.items():
            if column not in columns:
                db.execute(statement)


def connect(path):
    db = session_ledger.connect(path)
    session_ledger.init(db)
    init(db)
    return db


def ensure_writeable(db):
    if on_recovery_hold(db):
        raise ValueError("outbound ledger is in recovery review")


def _clean_text(value, label, max_bytes, *, required=True):
    if not isinstance(value, str):
        raise ValueError(label + " must be text")
    value = value.strip()
    if required and not value:
        raise ValueError(label + " is required")
    if len(value.encode("utf-8")) > max_bytes or "\x00" in value:
        raise ValueError(label + " is too large or contains NUL")
    return value


def _clean_slug(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(label + " is missing or too long")
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1," + str(maximum) + r"}", value):
        raise ValueError(label + " contains unsupported characters")
    return value


def valid_session(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def bus_id(kind, source_task_id, dedupe_key):
    material = "\0".join((kind, source_task_id, dedupe_key))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _transition(db, outbound_id, state, detail, now):
    db.execute("INSERT INTO outbound_transition(outbound_id,state,detail,created) VALUES(?,?,?,?)",
               (outbound_id, state, (detail or "")[:240], now))


def _existing_result(row):
    state = row["state"]
    if state in ("accepted", "owner_received"):
        status = "duplicate_accepted"
    elif state == "unknown":
        status = "unknown_no_retry"
    elif state in ("failed", "cancelled"):
        status = state
    else:
        status = "pending"
    return {"status": status, "id": row["id"], "state": state, "receipt": row["receipt"]}


def _clean_target(target):
    if target != "owner":
        raise ValueError("outbound target is limited to the bound owner")
    return target


def _insert_intent(db, *, ident, dedupe_key, payload_type, kind, source_task_id, session,
                   target, body, summary, filename=None, file_type=None, sha256=None,
                   size=None, payload=None, critical=False, now):
    db.execute("""INSERT INTO outbound_message(
        id,dedupe_key,payload_type,kind,source_task_id,session,target,body,summary,
        filename,file_type,sha256,size,payload,state,critical,created,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'unsent',?,?,?)""",
               (ident, dedupe_key, payload_type, kind, source_task_id, session, target,
                body, summary, filename, file_type, sha256, size, payload,
                int(bool(critical)), now, now))
    _transition(db, ident, "unsent", "registered", now)
    return {"status": "registered", "id": ident, "state": "unsent"}


def _validated_common(kind, source_task_id, dedupe_key, session, target):
    kind = _clean_slug(kind, "outbound kind", MAX_KIND)
    source_task_id = _clean_slug(source_task_id, "outbound source", MAX_SOURCE)
    dedupe_key = _clean_slug(dedupe_key, "outbound dedupe key", MAX_DEDUPE)
    if not valid_session(session):
        raise ValueError("outbound session must be the canonical owner session")
    return kind, source_task_id, dedupe_key, _clean_target(target)


def enqueue_text(db, *, kind, source_task_id, dedupe_key, body, session, target="owner",
                 summary=None, critical=False, now=None):
    """Insert one text intent before any platform-visible effect.

    Reusing the same deterministic dedupe key returns the existing row and never
    creates a second user-visible message.
    """
    ensure_writeable(db)
    now = int(time.time()) if now is None else int(now)
    kind, source_task_id, dedupe_key, target = _validated_common(
        kind, source_task_id, dedupe_key, session, target)
    body = _clean_text(body, "outbound body", MAX_TEXT_BYTES)
    summary = _clean_text(summary if summary is not None else body, "outbound summary", MAX_SUMMARY_BYTES)
    ident = bus_id(kind, source_task_id, dedupe_key)
    with session_ledger.atomic(db):
        existing = db.execute("SELECT * FROM outbound_message WHERE id=?", (ident,)).fetchone()
        if existing:
            return _existing_result(existing)
        return _insert_intent(
            db, ident=ident, dedupe_key=dedupe_key, payload_type="text", kind=kind,
            source_task_id=source_task_id, session=session, target=target, body=body,
            summary=summary, size=len(body.encode()), critical=critical, now=now)


def enqueue_file(db, *, kind, source_task_id, dedupe_key, filename, payload, session,
                 target="owner", summary=None, note=None, critical=False, now=None):
    """Register one file/screenshot intent in the same outbound ledger.

    The file row carries a short machine-readable summary for write-back.  If
    ``note`` is supplied, a companion text row is atomically registered under
    ``dedupe_key + ':summary'`` so the owner receives the associated human
    summary exactly once as well.
    """
    ensure_writeable(db)
    now = int(time.time()) if now is None else int(now)
    kind, source_task_id, dedupe_key, target = _validated_common(
        kind, source_task_id, dedupe_key, session, target)
    dedupe_key = _clean_slug(dedupe_key, "outbound dedupe key", MAX_DEDUPE - 8)
    if not isinstance(filename, str) or not 1 <= len(filename) <= 120 or any(ch in filename for ch in "/\\\x00"):
        raise ValueError("invalid outbound filename")
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_FILE:
        raise ValueError("outbound file payload must be 1 byte..5 MiB")
    summary = _clean_text(summary if summary is not None else filename, "outbound summary", MAX_SUMMARY_BYTES)
    if note is not None:
        note = _clean_text(note, "outbound note", MAX_TEXT_BYTES)
    sha256 = hashlib.sha256(payload).hexdigest()
    file_type = session_ledger.delivery_file_type(filename)
    file_key = dedupe_key + ":file"
    file_id = bus_id(kind, source_task_id, file_key)
    note_id = bus_id(kind, source_task_id, dedupe_key + ":summary") if note else None
    with session_ledger.atomic(db):
        existing = db.execute("SELECT * FROM outbound_message WHERE id=?", (file_id,)).fetchone()
        if existing:
            file_result = _existing_result(existing)
        else:
            file_result = _insert_intent(
                db, ident=file_id, dedupe_key=file_key, payload_type="file", kind=kind,
                source_task_id=source_task_id, session=session, target=target, body=note or "",
                summary=summary, filename=filename, file_type=file_type, sha256=sha256,
                size=len(payload), payload=payload, critical=critical, now=now)
            file_result.update({"sha256": sha256, "file_type": file_type, "size": len(payload)})
        note_result = None
        if note:
            existing_note = db.execute("SELECT * FROM outbound_message WHERE id=?", (note_id,)).fetchone()
            if existing_note:
                note_result = _existing_result(existing_note)
            else:
                note_result = _insert_intent(
                    db, ident=note_id, dedupe_key=dedupe_key + ":summary", payload_type="text",
                    kind=kind, source_task_id=source_task_id, session=session, target=target,
                    body=note, summary=summary, size=len(note.encode()), critical=critical, now=now)
    if note_result is None:
        return file_result
    return {"status": file_result["status"], "file": file_result, "summary_message": note_result,
            "id": file_id, "state": file_result.get("state", "unsent")}


def get(db, outbound_id):
    return db.execute("SELECT * FROM outbound_message WHERE id=?", (outbound_id,)).fetchone()


def recover_interrupted(db, now):
    """Restore process-only claims after a daemon restart.

    Rows past the platform send boundary become unknown and are never retried;
    upload-only rows remain recoverable because uploads use srv_send_msg=false.
    """
    if on_recovery_hold(db):
        return {"unknown": 0, "released": 0}
    with session_ledger.atomic(db):
        unknown = db.execute("""UPDATE outbound_message SET state='unknown',updated=?,
            detail='interrupted_after_send_boundary',claim_token=NULL,claim_expires=NULL
            WHERE state='sending'""", (now,)).rowcount
        released = db.execute("""UPDATE outbound_message SET state='claimed',updated=?,
            claim_token=NULL,claim_expires=NULL
            WHERE state IN ('claimed','uploading')""", (now,)).rowcount
    return {"unknown": unknown, "released": released}


def claim_one(db, row, now, token, lease_seconds=180):
    ensure_writeable(db)
    if not 30 <= int(lease_seconds) <= 3600:
        raise ValueError("invalid outbound claim lease")
    with session_ledger.atomic(db):
        return db.execute("""UPDATE outbound_message SET state='claimed',claim_token=?,
            claim_expires=?,updated=? WHERE id=? AND state IN ('unsent','claimed','uploading','uploaded')
            AND (claim_expires IS NULL OR claim_expires<=? OR claim_token=?)""",
            (token, now + int(lease_seconds), now, row["id"], now, token)).rowcount == 1


def claim_pending(db, now, *, limit=2, lease_seconds=180):
    import secrets
    if on_recovery_hold(db):
        return []
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("invalid outbound batch limit")
    rows = []
    with session_ledger.atomic(db):
        candidates = db.execute("""SELECT * FROM outbound_message
            WHERE state IN ('unsent','claimed','uploading','uploaded')
            AND (claim_expires IS NULL OR claim_expires<=?)
            ORDER BY created LIMIT ?""", (now, limit * 3)).fetchall()
        for row in candidates:
            if len(rows) >= limit:
                break
            token = secrets.token_hex(16)
            if row["state"] in ("uploading", "uploaded"):
                moved = db.execute("""UPDATE outbound_message SET claim_token=?,claim_expires=?,updated=?
                    WHERE id=? AND (claim_expires IS NULL OR claim_expires<=? OR claim_token=?)""",
                    (token, now + int(lease_seconds), now, row["id"], now, token)).rowcount == 1
            else:
                moved = claim_one(db, row, now, token, lease_seconds)
            if moved:
                item = dict(row)
                item["state"] = db.execute("SELECT state FROM outbound_message WHERE id=?", (row["id"],)).fetchone()[0]
                item["claim_token"] = token
                rows.append(item)
    return rows


def _mark(db, outbound_id, state, now, *, receipt=None, upload_ref=None, detail=None, release_claim=True):
    ensure_writeable(db)
    fields = ["state=?", "updated=?"]
    args = [state, now]
    if release_claim:
        fields.extend(("claim_token=NULL", "claim_expires=NULL"))
    if receipt is not None:
        fields.append("receipt=?")
        args.append(receipt[:240])
    if upload_ref is not None:
        fields.append("upload_ref=?")
        args.append(upload_ref[:240])
    if detail is not None:
        fields.append("detail=?")
        args.append(detail[:300])
    if state == "accepted":
        fields.append("accepted_at=?")
        args.append(now)
    args.append(outbound_id)
    changed = db.execute(f"UPDATE outbound_message SET {','.join(fields)} WHERE id=?", args).rowcount == 1
    if changed:
        _transition(db, outbound_id, state, detail, now)
    return changed


def mark_uploaded(db, outbound_id, upload_ref, now):
    if not isinstance(upload_ref, str) or not upload_ref.strip():
        raise ValueError("platform upload reference required")
    with session_ledger.atomic(db):
        return _mark(db, outbound_id, "uploaded", now, upload_ref=upload_ref.strip(), release_claim=False)


def begin_send(db, outbound_id, now, claim_token=None):
    if on_recovery_hold(db):
        return False
    with session_ledger.atomic(db):
        return db.execute("""UPDATE outbound_message SET state='sending',updated=?
            WHERE id=? AND state IN ('claimed','uploaded')
            AND (? IS NULL OR claim_token=? OR claim_token IS NULL)""",
            (now, outbound_id, claim_token, claim_token)).rowcount == 1


def mark_accepted(db, outbound_id, receipt, now):
    if not isinstance(receipt, str) or not receipt.strip():
        raise ValueError("platform acceptance requires a receipt")
    with session_ledger.atomic(db):
        return _mark(db, outbound_id, "accepted", now, receipt=receipt.strip())


def mark_unknown(db, outbound_id, detail, now):
    with session_ledger.atomic(db):
        return _mark(db, outbound_id, "unknown", now, detail=detail or "send outcome unknown")


def mark_failed(db, outbound_id, detail, now):
    with session_ledger.atomic(db):
        return _mark(db, outbound_id, "failed", now, detail=detail)


def mark_owner_received(db, outbound_id, now, *, detail="owner confirmed receipt"):
    """Record a separately verified owner receipt; platform acceptance alone never implies it."""
    detail = _clean_text(detail, "owner receipt detail", 240)
    if on_recovery_hold(db):
        return False
    with session_ledger.atomic(db):
        changed = db.execute("""UPDATE outbound_message SET state='owner_received',owner_received_at=?,updated=?,detail=?
            WHERE id=? AND state='accepted'""", (now, now, detail, outbound_id)).rowcount == 1
        if changed:
            _transition(db, outbound_id, "owner_received", detail, now)
        return changed


class OutboundRejected(Exception):
    """The platform definitively rejected the payload; retrying is useless."""


class SystemdGateway:
    """Fixed-unit receive-gateway health probe and one controlled restart attempt."""

    def __init__(self, unit="pa-qq.service", runner=subprocess.run):
        self.unit = unit
        self.runner = runner

    def status(self):
        try:
            result = self.runner(["systemctl", "is-active", self.unit], capture_output=True,
                                 text=True, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        return (result.stdout or "").strip() or ("inactive" if result.returncode else "unknown")

    def recover(self):
        try:
            result = self.runner(["systemctl", "--no-ask-password", "restart", self.unit],
                                 capture_output=True, text=True, timeout=12, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0


def _prepare_gateway(db, row, gateway, now):
    if not row["critical"] or gateway is None:
        return
    state = gateway.status()
    if state == "active":
        return
    if not row["gateway_attempted"]:
        with db:
            db.execute("UPDATE outbound_message SET gateway_attempted=1,updated=? WHERE id=?",
                       (now, row["id"]))
        try:
            gateway.recover()
        except Exception:
            pass
        state = gateway.status()
    if state == "active":
        return
    current = db.execute("SELECT body FROM outbound_message WHERE id=?", (row["id"],)).fetchone()[0]
    if "当前接收网关离线" in current:
        return
    body = current
    if len(body.encode("utf-8")) + len(GATEWAY_WARNING.encode("utf-8")) > MAX_TEXT_BYTES:
        body = body.encode("utf-8")[:MAX_TEXT_BYTES - len(GATEWAY_WARNING.encode("utf-8"))].decode(
            "utf-8", "ignore").rstrip()
    body += GATEWAY_WARNING
    with db:
        db.execute("UPDATE outbound_message SET body=?,updated=? WHERE id=?", (body, now, row["id"]))


def _writeback_once(db, row, writeback, now):
    if row["context_written"] or writeback is None:
        return True
    try:
        result = writeback(dict(row))
    except Exception:
        return False
    ok = result is True
    if isinstance(result, dict):
        ok = result.get("status") in ("recorded", "duplicate", "redacted")
    if not ok:
        return False
    with db:
        db.execute("UPDATE outbound_message SET context_written=1,updated=? WHERE id=?", (now, row["id"]))
    return True


def process_writebacks(db, now, writeback, *, limit=4):
    if writeback is None or on_recovery_hold(db):
        return {"attempted": 0, "written": 0}
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("invalid writeback batch limit")
    rows = db.execute("""SELECT * FROM outbound_message WHERE state IN ('accepted','owner_received')
        AND context_written=0 ORDER BY accepted_at,updated LIMIT ?""", (limit,)).fetchall()
    written = 0
    for row in rows:
        if _writeback_once(db, row, writeback, now):
            written += 1
    return {"attempted": len(rows), "written": written}


def process_row(db, row, now, sender, *, gateway=None, writeback=None):
    """Advance one claimed outbound row; ambiguous sends are terminal unknowns."""
    row = dict(row)
    if row["payload_type"] == "file" and not row.get("upload_ref"):
        with db:
            db.execute("UPDATE outbound_message SET state='uploading',updated=? WHERE id=?",
                       (now, row["id"]))
        try:
            upload_ref = sender(row, "upload", None)
        except OutboundRejected as exc:
            mark_failed(db, row["id"], str(exc) or "platform rejected upload", now)
            return "failed"
        except Exception:
            # srv_send_msg=false means an ambiguous upload has no visible
            # effect and can safely be retried by a later pass.
            return "uploading"
        if not isinstance(upload_ref, str) or not upload_ref.strip():
            return "uploading"
        mark_uploaded(db, row["id"], upload_ref.strip(), now)
        row["upload_ref"] = upload_ref.strip()
    _prepare_gateway(db, row, gateway, now)
    fresh = get(db, row["id"])
    row = dict(fresh) if fresh else row
    if not begin_send(db, row["id"], now, row.get("claim_token")):
        return "stale"
    try:
        receipt = sender(row, "send", row.get("upload_ref"))
    except OutboundRejected as exc:
        mark_failed(db, row["id"], str(exc) or "platform rejected send", now)
        return "failed"
    except Exception:
        mark_unknown(db, row["id"], "send outcome unknown", now)
        return "unknown"
    if not isinstance(receipt, str) or not receipt.strip():
        mark_unknown(db, row["id"], "platform returned no receipt", now)
        return "unknown"
    mark_accepted(db, row["id"], receipt.strip(), now)
    fresh = get(db, row["id"])
    if fresh:
        _writeback_once(db, fresh, writeback, now)
    return "accepted"




def process_pending(db, now, sender, *, gateway=None, writeback=None, limit=2):
    counts = {"claimed": 0, "accepted": 0, "unknown": 0, "failed": 0, "left": 0,
              "writebacks": 0}
    rows = claim_pending(db, now, limit=limit)
    counts["claimed"] = len(rows)
    for row in rows:
        outcome = process_row(db, row, now, sender, gateway=gateway, writeback=writeback)
        if outcome in counts:
            counts[outcome] += 1
        else:
            counts["left"] += 1
    counts["writebacks"] = process_writebacks(db, now, writeback)["written"]
    return counts


def deliver_text(db, *, sender, gateway=None, writeback=None, now=None, lease_seconds=180, **fields):
    """Register and synchronously deliver one text row without weakening idempotence."""
    now = int(time.time()) if now is None else int(now)
    initial = enqueue_text(db, now=now, **fields)
    row = get(db, initial["id"])
    if row["state"] in TERMINAL:
        return _existing_result(row)
    import secrets
    if not claim_one(db, row, now, secrets.token_hex(16), lease_seconds):
        return {"status": "pending", "id": row["id"], "state": row["state"]}
    fresh = get(db, row["id"])
    outcome = process_row(db, fresh, now, sender, gateway=gateway, writeback=writeback)
    final = get(db, row["id"])
    result = {"status": outcome, "id": row["id"], "state": final["state"] if final else outcome,
              "receipt": final["receipt"] if final else None}
    if outcome == "accepted":
        result["status"] = "accepted"
    return result


def accepted_receipt(result):
    if not isinstance(result, dict) or result.get("status") not in ("accepted", "duplicate_accepted"):
        return None
    receipt = result.get("receipt")
    return receipt if isinstance(receipt, str) and receipt.strip() else None


def deliver_text_via_bus(ledger_path, owner, body, *, kind, source_task_id, dedupe_key,
                         platform_sender, summary=None, critical=False, now=None,
                         memory_path="/var/lib/pa-qq-memory/assistant.sqlite",
                         scope="personal-assistant", dialogue_session="owner-c2c",
                         gateway=None, writeback=None):
    """Synchronously advance one text intent in the shared ledger exactly once."""
    def send_row(row, phase, file_ref):
        if phase != "send":
            raise ValueError("text outbound rows do not have an upload phase")
        return platform_sender(row["body"])
    if gateway is None and critical:
        gateway = SystemdGateway()
    with closing(connect(ledger_path)) as db:
        return deliver_text(
            db, sender=send_row, gateway=gateway, writeback=writeback, now=now,
            kind=kind, source_task_id=source_task_id, dedupe_key=dedupe_key,
            body=body, session=owner_session(owner, memory_path=memory_path, scope=scope,
                                             dialogue_session=dialogue_session),
            summary=summary, critical=critical)


def writeback_via_chat(chat_socket, row, timeout=10):
    """Ask the QQ chat broker to filter and archive one accepted outbound row."""
    payload = {
        "outbound_id": row.get("id"),
        "kind": row.get("kind"),
        "source_task_id": row.get("source_task_id"),
        "session": row.get("session"),
        "payload_type": row.get("payload_type", "text"),
        "summary": row.get("summary") or "",
        "body": row.get("body") or "",
        "filename": row.get("filename"),
        "accepted_at": int(row.get("accepted_at") or row.get("updated") or time.time()),
        "receipt_present": bool(row.get("receipt") or row.get("send_receipt")),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    reply = exchange(chat_socket, {"tool": "outbound-feedback", "session": SERVICE_SESSION, "text": raw},
                     timeout=timeout)
    try:
        return json.loads(reply)
    except (TypeError, ValueError):
        return {"status": "error", "error": "invalid writeback reply"}


def owner_session(owner, *, memory_path="/var/lib/pa-qq-memory/assistant.sqlite",
                  scope="personal-assistant", dialogue_session="owner-c2c"):
    from .qq_memory import dialogue_session_key
    return dialogue_session_key(owner, memory_path, scope, dialogue_session)
