"""QQ C2C file delivery transport daemon.

Polls the shared session ledger, uploads registered artifacts with
srv_send_msg=false, then sends the media message and records each platform
outcome separately.  Uploads carry no user-visible effect, so ambiguous
uploads are retried; a send whose result is unknown becomes unknown and is
never resent automatically.
"""
import argparse
import asyncio
from contextlib import closing
import base64
import json
import logging
import os
from pathlib import Path
import re
import sys
import time

from . import outbound_bus, session_ledger

STATE = Path("/var/lib/pa-qq")
LEDGER = Path("/var/lib/pa-qq-delivery/ledger.sqlite")
MAX_BATCH = 2


def load_owner(state=STATE):
    owner = (state / "owner").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("invalid owner")
    return owner


async def platform_phase(row, cfg, owner, phase, file_ref=None):
    """Run exactly one platform phase.  phase=upload returns the file_ref;
    phase=send returns the message receipt.  Any raise means the result is
    unknown to the caller."""
    import httpx
    from qqbot_agent_sdk import QQApiClient
    from qqbot_agent_sdk.dto import RichMediaMessage, MessageToCreate, MediaInfo
    logging.disable(logging.CRITICAL)
    client = QQApiClient(cfg["app_id"], cfg["client_secret"])
    async with httpx.AsyncClient() as http:
        client.setup(http)
        await client.ensure_token()
        if phase == "upload":
            media = RichMediaMessage(
                file_type=row["file_type"], srv_send_msg=False,
                file_data=base64.b64encode(row["body"]).decode("ascii"),
                file_name=row["filename"])
            reply = await asyncio.wait_for(client.upload_c2c_file(owner, media), timeout=60)
            ref = (reply or {}).get("file_info")
            if not isinstance(ref, str) or not ref:
                raise RuntimeError("no_file_info")
            return ref
        message = MessageToCreate(msg_type=7, msg_id="", media=MediaInfo(file_info=file_ref))
        sent = await asyncio.wait_for(client.post_c2c_message(owner, message), timeout=20)
        receipt = (sent or {}).get("id")
        if not isinstance(receipt, str) or not receipt:
            raise RuntimeError("no_receipt")
        return receipt


async def platform_outbound_phase(row, cfg, owner, phase, file_ref=None):
    """Platform sender for unified outbound text/file rows."""
    import httpx
    from qqbot_agent_sdk import QQApiClient
    from qqbot_agent_sdk.dto import RichMediaMessage, MessageToCreate, MediaInfo
    logging.disable(logging.CRITICAL)
    client = QQApiClient(cfg["app_id"], cfg["client_secret"])
    async with httpx.AsyncClient() as http:
        client.setup(http)
        await client.ensure_token()
        if row["payload_type"] == "text":
            message = client.build_text_body(row["body"], markdown=False)
            sent = await asyncio.wait_for(client.post_c2c_message(owner, message), timeout=20)
            receipt = (sent or {}).get("id")
            if not isinstance(receipt, str) or not receipt:
                raise RuntimeError("no_receipt")
            return receipt
        if phase == "upload":
            media = RichMediaMessage(
                file_type=row["file_type"], srv_send_msg=False,
                file_data=base64.b64encode(row["payload"]).decode("ascii"),
                file_name=row["filename"])
            reply = await asyncio.wait_for(client.upload_c2c_file(owner, media), timeout=60)
            ref = (reply or {}).get("file_info")
            if not isinstance(ref, str) or not ref:
                raise RuntimeError("no_file_info")
            return ref
        message = MessageToCreate(msg_type=7, msg_id="", media=MediaInfo(file_info=file_ref))
        sent = await asyncio.wait_for(client.post_c2c_message(owner, message), timeout=20)
        receipt = (sent or {}).get("id")
        if not isinstance(receipt, str) or not receipt:
            raise RuntimeError("no_receipt")
        return receipt


def chat_writeback(row, chat_socket="/run/pa-qq-chat/chat.sock"):
    return outbound_bus.writeback_via_chat(chat_socket, row, timeout=8)


def artifact_writeback(db, row, chat_socket="/run/pa-qq-chat/chat.sock"):
    task = db.execute("SELECT session FROM task WHERE id=?", (row["task_id"],)).fetchone()
    if task is None:
        return False
    summary = (row["note"] if "note" in row.keys() and row["note"] else "文件 " + row["filename"])
    import hashlib
    writeback_id = hashlib.sha256(("artifact-delivery:" + row["id"]).encode()).hexdigest()
    payload = {"id": writeback_id, "kind": "file_delivery", "source_task_id": "task-" + str(row["task_id"]),
               "session": task["session"], "payload_type": "file", "summary": summary,
               "body": summary, "filename": row["filename"], "accepted_at": row["updated"],
               "receipt": row["send_receipt"]}
    return outbound_bus.writeback_via_chat(chat_socket, payload, timeout=8)


def process_artifact_writebacks(db, now, chat_socket="/run/pa-qq-chat/chat.sock", *, limit=3):
    from assistant_cli.backup import on_recovery_hold
    if on_recovery_hold(db):
        return {"attempted": 0, "written": 0}
    rows = db.execute("""SELECT * FROM delivery WHERE state='sent' AND context_written=0
        ORDER BY updated LIMIT ?""", (int(limit),)).fetchall()
    written = 0
    for row in rows:
        try:
            result = artifact_writeback(db, row, chat_socket)
        except Exception:
            continue
        if isinstance(result, dict) and result.get("status") in ("recorded", "duplicate", "redacted"):
            with db:
                db.execute("UPDATE delivery SET context_written=1,updated=? WHERE id=?", (now, row["id"]))
            written += 1
    return {"attempted": len(rows), "written": written}


def process_row(db, row, now, sender):
    """Move one delivery forward across its persisted boundary.

    sender(row, phase, file_ref) performs exactly one platform phase.
    Uploads are idempotent; sends are not.  Returns the resulting state."""
    delivery_id = row["id"]
    file_ref = row["upload_ref"]
    if not file_ref:
        if not session_ledger.mark_uploading(db, delivery_id, now):
            return "stale"
        try:
            file_ref = sender(row, "upload", None)
        except Exception as exc:
            if str(exc) == "rejected":
                session_ledger.mark_failed(db, delivery_id, "platform rejected the upload", now)
                return "failed"
            # Ambiguous uploads are harmless and retried on a later pass.
            return "uploading"
        if not session_ledger.mark_uploaded(db, delivery_id, file_ref, now):
            return "stale"
    if not session_ledger.begin_send(db, delivery_id, now):
        return "stale"
    try:
        receipt = sender(row, "send", file_ref)
    except Exception:
        # The platform may or may not have delivered the message; this row
        # is never retried automatically.
        session_ledger.mark_unknown(db, delivery_id, now)
        return "unknown"
    if not session_ledger.mark_sent(db, delivery_id, receipt, now):
        return "receipt_conflict"
    return "sent"


def run_once(db, now, sender, *, limit=MAX_BATCH):
    counts = {"claimed": 0, "sent": 0, "failed": 0, "unknown": 0, "left": 0}
    rows = session_ledger.claim_deliveries(db, now, limit=limit)
    counts["claimed"] = len(rows)
    rows.extend(session_ledger.resumable_deliveries(db, now, limit=limit))
    for row in rows:
        outcome = process_row(db, row, now, sender)
        if outcome in counts:
            counts[outcome] += 1
        else:
            counts["left"] += 1
    return counts


def serve(db_path, cfg_provider, owner_provider, *, interval=2.0, sender=None, once=False, limit=MAX_BATCH):
    with closing(session_ledger.connect(db_path)) as db:
        session_ledger.init(db)
        outbound_bus.init(db)
        recovered = session_ledger.recover_interrupted(db, int(time.time()))
        outbound_recovered = outbound_bus.recover_interrupted(db, int(time.time()))
        if recovered["unknown"] or outbound_recovered["unknown"]:
            print("QQ delivery recovered unknown sends: " + str(recovered["unknown"] + outbound_recovered["unknown"]), flush=True)
        while True:
            now = int(time.time())
            cfg = cfg_provider()
            owner = owner_provider()
            use = sender
            if use is None:
                def use(row, phase, file_ref):
                    return asyncio.run(platform_phase(row, cfg, owner, phase, file_ref))
            counts = run_once(db, now, use, limit=limit)
            if sender is None:
                def outbound_sender(row, phase, file_ref):
                    return asyncio.run(platform_outbound_phase(row, cfg, owner, phase, file_ref))
            else:
                outbound_sender = sender
            gateway = outbound_bus.SystemdGateway()
            outbound_counts = outbound_bus.process_pending(
                db, now, outbound_sender, gateway=gateway,
                writeback=lambda row: chat_writeback(row), limit=limit)
            artifact_writebacks = process_artifact_writebacks(db, now)
            counts["outbound_claimed"] = outbound_counts["claimed"]
            counts["outbound_accepted"] = outbound_counts["accepted"]
            counts["outbound_unknown"] = outbound_counts["unknown"]
            counts["context_written"] = outbound_counts["writebacks"] + artifact_writebacks["written"]
            if once:
                return counts
            if any(counts[key] for key in ("claimed", "sent", "failed", "unknown")):
                print("QQ file deliveries " + json.dumps(counts, separators=(",", ":")), flush=True)
            time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=LEDGER)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error("run under the QQ service account")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    return serve(args.ledger, lambda: cfg, lambda: load_owner(), once=args.once)


if __name__ == "__main__":
    try:
        sys.exit(0 if main() is not False else 4)
    except Exception as exc:
        print("QQ file delivery failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(4)
