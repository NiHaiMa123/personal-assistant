import os, sqlite3
from datetime import datetime
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
if os.name == "posix":
    from deploy.qq_digest import ZONE, read_report, dispatch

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
