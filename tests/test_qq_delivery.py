import sqlite3
import unittest

from assistant_cli import qq_delivery, session_ledger


def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    session_ledger.init(db)
    return db


def seeded(db, now=1000, revision=1):
    task = session_ledger.open_task(db, session="s" * 64, origin_turn=1, summary="裁图", now=now)
    for _ in range(revision - 1):
        session_ledger.bump_revision(db, task, "补充", now)
    return task


def register(db, task, revision, filename="crop.png", body=b"\x89PNG\r\n\x1a\n" + b"0" * 40, now=1000):
    return session_ledger.register_delivery(
        db, delivery_id="d-" + filename + str(revision), task_id=task, revision=revision,
        filename=filename, body=body, target="owner", now=now)


class DeliveryTransportTests(unittest.TestCase):
    def test_pending_delivery_after_turn_finishes(self):
        for state, expected in (("done", 1), ("stopped", 0)):
            with self.subTest(state=state):
                db = fresh_db()
                task = seeded(db)
                register(db, task, 1)
                session_ledger.close_task(db, task, state, 1001)
                self.assertEqual(qq_delivery.run_once(db, 1002, lambda *_: "receipt")["sent"], expected)
                self.assertEqual(qq_delivery.run_once(db, 1003, lambda *_: "receipt")["sent"], 0)
                db.close()

    def test_successful_upload_and_send_records_receipt(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        calls = []
        def sender(row, phase, file_ref):
            calls.append(phase)
            return "fileref-1" if phase == "upload" else "msg-1"
        counts = qq_delivery.run_once(db, 1001, sender)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(calls, ["upload", "send"])
        row = session_ledger.delivery_state(db, "d-crop.png1")
        self.assertEqual(row["state"], "sent")
        self.assertEqual(row["upload_ref"], "fileref-1")
        self.assertEqual(row["send_receipt"], "msg-1")

    def test_revision_bump_during_upload_strips_send_qualification(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        def sender(row, phase, file_ref):
            if phase == "upload":
                # A supplement lands between upload and send.
                session_ledger.bump_revision(db, task, "改要求", 1002)
                return "fileref-old"
            raise AssertionError("send must never happen for the stale revision")
        counts = qq_delivery.run_once(db, 1001, sender)
        self.assertEqual(counts["sent"], 0)
        row = session_ledger.delivery_state(db, "d-crop.png1")
        self.assertEqual(row["state"], "superseded")

    def test_send_timeout_marks_unknown_and_never_resends(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        sends = []
        def sender(row, phase, file_ref):
            if phase == "upload":
                return "fileref-1"
            sends.append(1)
            raise TimeoutError("platform timeout after sending")
        counts = qq_delivery.run_once(db, 1001, sender)
        self.assertEqual(counts["unknown"], 1)
        row = session_ledger.delivery_state(db, "d-crop.png1")
        self.assertEqual(row["state"], "unknown")
        again = qq_delivery.run_once(db, 1002, sender)
        self.assertEqual(again["sent"], 0)
        self.assertEqual(len(sends), 1)

    def test_crash_after_send_boundary_recovers_as_unknown(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        session_ledger.claim_deliveries(db, 1001)
        session_ledger.mark_uploading(db, "d-crop.png1", 1001)
        session_ledger.mark_uploaded(db, "d-crop.png1", "fileref-1", 1001)
        session_ledger.begin_send(db, "d-crop.png1", 1001)
        recovered = session_ledger.recover_interrupted(db, 2000)
        self.assertEqual(recovered["unknown"], 1)
        row = session_ledger.delivery_state(db, "d-crop.png1")
        self.assertEqual(row["state"], "unknown")
        calls = []
        def sender(row, phase, file_ref):
            calls.append(phase)
            return "x"
        qq_delivery.run_once(db, 2001, sender)
        self.assertEqual(calls, [])

    def test_interrupted_upload_is_resumable_and_sent_once(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        session_ledger.claim_deliveries(db, 1001)
        session_ledger.mark_uploading(db, "d-crop.png1", 1001)
        calls = []
        def sender(row, phase, file_ref):
            calls.append(phase)
            return "fileref-1" if phase == "upload" else "msg-1"
        counts = qq_delivery.run_once(db, 1500, sender)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(calls, ["upload", "send"])

    def test_same_content_registers_once_across_duplicates(self):
        db = fresh_db()
        task = seeded(db)
        first = register(db, task, 1)
        self.assertEqual(first["status"], "registered")
        dup = session_ledger.register_delivery(
            db, delivery_id="d-other", task_id=task, revision=1,
            filename="crop.png", body=b"\x89PNG\r\n\x1a\n" + b"0" * 40, target="owner", now=1001)
        self.assertEqual(dup["status"], "duplicate")
        calls = []
        def sender(row, phase, file_ref):
            calls.append(phase)
            return "r" if phase == "upload" else "m"
        qq_delivery.run_once(db, 1002, sender)
        self.assertEqual(calls, ["upload", "send"])

    def test_cancelled_task_delivery_is_never_sent(self):
        db = fresh_db()
        task = seeded(db)
        register(db, task, 1)
        session_ledger.close_task(db, task, "stopping", 1001)
        session_ledger.cancel_task_deliveries(db, task, 1001)
        calls = []
        def sender(row, phase, file_ref):
            calls.append(phase)
            return "x"
        qq_delivery.run_once(db, 1002, sender)
        self.assertEqual(calls, [])

    def test_file_type_mapping(self):
        self.assertEqual(session_ledger.delivery_file_type("crop.PNG"), 1)
        self.assertEqual(session_ledger.delivery_file_type("notes.md"), 4)
        self.assertEqual(session_ledger.delivery_file_type("archive.zip"), 4)


if __name__ == "__main__":
    unittest.main()
