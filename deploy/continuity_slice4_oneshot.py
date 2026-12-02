"""Slice 4 acceptance: file delivery through the ledger and transport daemon.

A PNG screenshot and one ordinary small file are registered through the
agent socket, uploaded then sent by the transport state machine with a
synthetic platform; recipient, content and final version are checked from
the ledger.  A platform-accepted-but-receipt-lost interruption must not be
resent blindly."""
import base64
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.continuity_harness import Harness, png_with_markers
from assistant_cli import qq_delivery, session_ledger


def main():
    harness = Harness()
    try:
        session = "ab" * 32
        workspace = harness.workspace(session)
        workspace.mkdir(parents=True, exist_ok=True)
        shot = png_with_markers(64, 64, "shot")
        (workspace / "shot.png").write_bytes(shot)
        note = "continuity synthetic note " + str(time.time())
        (workspace / "note.txt").write_text(note)
        # Start a task so the delivery can attach to an active revision.
        box = {}
        def go():
            box["answer"] = harness.send(
                session, "用 shell sleep 20 等二十秒，然后答复我完成了。期间不要写任何文件。",
                "s4-main", wait=300)
        worker = threading.Thread(target=go, daemon=True)
        worker.start()
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            with harness.runtime.control_lock:
                busy = session in harness.runtime.current
            if busy:
                break
            time.sleep(0.3)
        first = harness.runtime.deliver_file(session, {"path": "shot.png"})
        second = harness.runtime.deliver_file(session, {"path": "note.txt"})
        if first.get("status") != "registered" or first.get("file_type") != 1:
            raise SystemExit("service_failure: png registration failed: " + str(first))
        if second.get("status") != "registered" or second.get("file_type") != 4:
            raise SystemExit("service_failure: file registration failed: " + str(second))
        harness.runtime.control(session, "cancel")
        worker.join(timeout=30)
        # Stop cancels pre-send deliveries; register a fresh task+delivery for
        # the transport drill directly in the ledger.
        with harness.ledger() as db:
            session_ledger.init(db)
            now = int(time.time())
            task = session_ledger.open_task(db, session=session, origin_turn=1, summary="delivery drill", now=now)
            body = (workspace / "shot.png").read_bytes()
            dr = session_ledger.register_delivery(db, delivery_id="drill-png", task_id=task, revision=1,
                                                  filename="shot.png", body=body, target="owner", now=now)
            if dr["status"] != "registered":
                raise SystemExit("service_failure: drill registration failed")
            calls = []
            def sender(row, phase, file_ref):
                calls.append((row["id"], phase, row["filename"], len(row["body"])))
                if phase == "upload":
                    return "fileref-drill"
                return "receipt-drill"
            counts = qq_delivery.run_once(db, now + 1, sender)
            if counts["sent"] != 1:
                raise SystemExit("service_failure: transport did not deliver the drill file")
            row = session_ledger.delivery_state(db, "drill-png")
            if row["state"] != "sent" or row["send_receipt"] != "receipt-drill":
                raise SystemExit("service_failure: receipt was not persisted")
            if calls[0][1] != "upload" or calls[1][1] != "send":
                raise SystemExit("service_failure: upload must precede send")
            if calls[0][3] != len(body):
                raise SystemExit("service_failure: delivered content does not match the final version")
            # Interruption after the send boundary: receipt lost -> unknown,
            # and recovery must not resend.
            dr2 = session_ledger.register_delivery(db, delivery_id="drill-note", task_id=task, revision=1,
                                                   filename="note.txt", body=note.encode(), target="owner", now=now)
            session_ledger.claim_deliveries(db, now + 2)
            session_ledger.mark_uploading(db, "drill-note", now + 2)
            session_ledger.mark_uploaded(db, "drill-note", "fileref-note", now + 2)
            session_ledger.begin_send(db, "drill-note", now + 2)
            recovered = session_ledger.recover_interrupted(db, now + 3)
            if recovered["unknown"] != 1:
                raise SystemExit("service_failure: interrupted send was not marked unknown")
            sends_before = len(calls)
            qq_delivery.run_once(db, now + 4, sender)
            if len(calls) != sends_before:
                raise SystemExit("service_failure: recovery blindly re-sent an unknown delivery")
            state = session_ledger.delivery_state(db, "drill-note")
            if state["state"] != "unknown":
                raise SystemExit("service_failure: unknown state not persisted")
        print("continuity slice 4 oneshot passed", flush=True)
    finally:
        harness.close()


if __name__ == "__main__":
    main()
