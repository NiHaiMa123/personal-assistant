import os, sqlite3
from datetime import datetime
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from assistant_cli.backup import STORE_FILES, restore, snapshot
if os.name == "posix":
    from deploy.qq_digest import ZONE, read_report, dispatch
    from deploy.digest_reconcile import record_result

@unittest.skipUnless(os.name == 'posix', 'QQ production service runs on Linux')
class TestDigest(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,11,29,8,35,tzinfo=ZONE)
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/"d.sqlite"
    def test_current_report_and_window(self):
        path=Path(self.tmp.name)/"report.md"
        path.write_text("11/29 AI 早报（北京时间）\n虚构信息")
        os.utime(path,(self.now.timestamp(),self.now.timestamp()))
        self.assertIn("虚构",read_report(path,self.now))
        self.assertIsNone(read_report(path,self.now.replace(hour=7)))
        self.assertIsNone(read_report(path,self.now.replace(day=30)))
        self.assertIsNone(read_report(path,self.now.replace(hour=12)))
    def test_only_one_send_per_day_across_processes(self):
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db,self.now,"demo",lambda _: "fake-id"),"accepted")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db,self.now,"demo",self.fail),"skipped_duplicate")
            self.assertEqual(db.execute("select state from digest_delivery").fetchone()[0],"accepted")
    def test_timeout_is_not_retried(self):
        def ambiguous(_):
            raise TimeoutError()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db,self.now,"demo",ambiguous),"not_confirmed:TimeoutError")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db,self.now,"demo",self.fail),"unknown_previous_attempt")
            self.assertEqual(db.execute("select state from digest_delivery").fetchone()[0],"unknown")

    def test_reconcile_requires_exact_attempt_and_never_reopens_a_day(self):
        day, attempted = self.now.date().isoformat(), self.now.isoformat()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db, self.now, "fixture", lambda _: None), "unknown_no_receipt")
            self.assertFalse(record_result(db, day, "old", "accepted", "reference"))
            self.assertTrue(record_result(db, day, attempted, "not_delivered", "provider-case"))
            self.assertFalse(record_result(db, day, attempted, "accepted", "stale"))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db, self.now, "fixture", self.fail), "previous_not_delivered")

    def test_conflicting_late_callback_keeps_manual_record(self):
        def late_callback(_):
            with closing(sqlite3.connect(self.db)) as second:
                record_result(second, self.now.date().isoformat(), self.now.isoformat(),
                              "not_delivered", "operator-case")
            return "different-receipt"
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db, self.now, "fixture", late_callback), "receipt_conflict")
            self.assertEqual(db.execute("""SELECT previous_state,previous_reference,callback_reference
                FROM digest_receipt_conflict""").fetchone(), ("not_delivered", "operator-case", "different-receipt"))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(dispatch(db, self.now, "fixture", self.fail), "receipt_conflict")

    def test_restored_ledger_blocks_even_a_day_absent_from_the_snapshot(self):
        root = self.db.parent
        tomorrow = self.now.replace(day=30)
        with closing(sqlite3.connect(self.db)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            self.assertEqual(dispatch(live, self.now, "fixture", lambda _: None), "unknown_no_receipt")
            snapshot(self.db, root / "snapshot", store="digest", revision="a" * 40)
            self.assertEqual(dispatch(live, tomorrow, "fixture", lambda _: "synthetic"), "accepted")
        restore(root / "snapshot", root / "restored")
        for day in (self.now, tomorrow):
            with closing(sqlite3.connect(root / "restored" / STORE_FILES["digest"])) as db:
                self.assertEqual(dispatch(db, day, "fixture", self.fail), "recovery_hold")
                self.assertEqual(db.execute("SELECT day,state FROM digest_delivery").fetchall(),
                                 [(self.now.date().isoformat(), "unknown")])
