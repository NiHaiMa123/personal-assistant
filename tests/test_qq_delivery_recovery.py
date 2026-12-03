import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import UUID

from assistant_cli import backup, qq_delivery, qq_delivery_recovery as recovery, session_ledger


def ident(i):
    return UUID(int=i).hex


class RecoveryAuditTests(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory()
        self.addCleanup(self.holder.cleanup)
        self.current = Path(self.holder.name) / "current"
        self.old = Path(self.holder.name) / "old"

    def quarantine(self, current, old):
        with closing(sqlite3.connect(old)) as db:
            current.backup(db)
            with db:
                db.execute(backup.GUARD_SCHEMA)
                db.execute("INSERT INTO recovery_guard VALUES (1,1002,2000,?)", ("f" * 40,))

    def row(self, db, i, *, when=1000):
        task = session_ledger.open_task(db, session="synthetic", summary="trial",
                                        origin_turn=i, now=when)
        self.assertTrue(session_ledger.register_delivery(
            db, delivery_id=ident(i), task_id=task, revision=1, target="synthetic-owner",
            filename="synthetic-secret.txt", body=b"synthetic-private-body", now=when))

    def advance(self, db, i, *, accept):
        with db:
            db.execute("UPDATE delivery SET state='sending' WHERE id=?", (ident(i),))
        if accept:
            self.assertTrue(session_ledger.mark_sent(db, ident(i), f"synthetic-receipt-{i}", 1020))

    def test_two_disposable_copies_hold_unproven_sends_and_keep_receipt_evidence(self):
        with closing(session_ledger.connect(self.current)) as db:
            session_ledger.init(db)
            for i in (1, 3, 4, 5):
                self.row(db, i)
            self.advance(db, 5, accept=False)
            self.quarantine(db, self.old)
            self.advance(db, 1, accept=True)
            self.row(db, 2, when=1010)
            self.advance(db, 2, accept=True)
            # Same ID plus changed immutable fields must not borrow this receipt.
            with db:
                db.execute("UPDATE delivery SET target='other' WHERE id=?", (ident(4),))
            self.advance(db, 4, accept=True)
        transport_calls = []
        # Verify actual sender entrypoint against a held copy, with a fake transport.
        self.assertEqual(qq_delivery.serve(self.old, dict, lambda: "synthetic",
            sender=lambda *a: transport_calls.append(a), once=True)["sent"], 0)
        self.assertEqual(transport_calls, [])
        snapshots = [hashlib.sha256(p.read_bytes()).digest() for p in (self.old, self.current)]
        rows = []
        result = recovery.audit(self.old, self.current, report=rows.append)
        self.assertEqual(snapshots, [hashlib.sha256(p.read_bytes()).digest()
                                    for p in (self.old, self.current)])
        self.assertEqual(result["status"], "review_only")
        self.assertEqual(result["total_ids"], 5)
        self.assertEqual([(r["reason"], r["evidence"]) for r in rows], [
            ("matched_current_receipt", "recorded_accepted"),
            ("current_only_receipt", "recorded_accepted"),
            ("not_proven", "hold_unproven"),
            ("immutable_conflict", "hold_conflict"),
            ("outcome_unknown", "hold_unknown"),
        ])
        output = json.dumps([result, rows])
        for hidden in ("synthetic-secret", "synthetic-receipt", "synthetic-owner", "private-body"):
            self.assertNotIn(hidden, output)
        with closing(sqlite3.connect(self.old)) as db:
            self.assertTrue(backup.on_recovery_hold(db))

    def test_refuses_same_or_unquarantined_copy_and_quarantined_current(self):
        with closing(session_ledger.connect(self.current)) as db:
            session_ledger.init(db)
            db.execute("VACUUM INTO ?", (str(self.old),))
            self.assertRaises(ValueError, recovery.audit, self.current, self.current)
            self.assertRaises(ValueError, recovery.audit, self.old, self.current)
            db.execute("CREATE TABLE recovery_guard(singleton INTEGER)")
            db.execute("INSERT INTO recovery_guard VALUES (1)")
            db.commit()
            self.assertRaises(ValueError, recovery.audit, self.old, self.current)

    def test_disagreeing_or_missing_receipts_do_not_authorize_release(self):
        self.assertEqual(recovery._assessment("sent", "sent", "old", "new", True)[1], "hold_conflict")
        self.assertEqual(recovery._assessment("sent", "unknown", "old", None, True)[1], "hold_conflict")
        self.assertEqual(recovery._assessment(None, "sent", None, "", False)[1], "hold_conflict")
        self.assertEqual(recovery._assessment("sending", None, None, None, False)[1], "hold_unknown")
