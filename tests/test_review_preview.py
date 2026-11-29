import io
import json
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assistant_cli.__main__ import connect
from assistant_cli.tasks import init, set_task, sweep, claim, close_task
from assistant_cli import review_preview

class ReviewPreviewTests(unittest.TestCase):
    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path=Path(folder.name)/"fixture.sqlite"
        self.db=connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)

    def set_task(self,key, opens=70):
        set_task(self.db,task_id=key,title="private title",due=150,opens=opens,
                 closes=145,evidence="reported",source="private source",now=50,expected=0)

    def test_empty_new_state(self):
        self.assertEqual(review_preview.review(self.db,71),
                         {"eligible":0,"unknown":0,"recovery_hold":False})

    def test_review_counts_open_window_and_excludes_unknown(self):
        for k in ("visible","ambiguous"):
            self.set_task(k)
        self.set_task("not-yet",90)
        sweep(self.db,70)
        self.assertIsNotNone(claim(self.db,"ambiguous",1,71))
        result=review_preview.review(self.db,72)
        self.assertEqual(result,{"eligible":1,"unknown":1,"recovery_hold":False})

    def test_recovery_never_sweeps_or_creates_rows(self):
        self.set_task("candidate")
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES (1,60,65,?)",("a"*40,))
        before=self.db.total_changes
        with patch.object(review_preview,"sweep",side_effect=AssertionError):
            self.assertEqual(review_preview.review(self.db,71),
                             {"eligible":0,"unknown":0,"recovery_hold":True})
        self.assertEqual(self.db.total_changes,before)
        self.assertFalse(self.db.execute("SELECT * FROM task_reminder").fetchone())

    def test_cli_output_only_aggregate_and_generic_error(self):
        self.set_task("hidden-id")
        buf=io.StringIO()
        with patch.object(review_preview,"state_path",return_value=self.path), \
                patch.object(review_preview.time,"time",return_value=72), redirect_stdout(buf):
            self.assertEqual(review_preview.main([]),0)
        self.assertEqual(json.loads(buf.getvalue()),{"eligible":1,"unknown":0,"recovery_hold":False})
        errors=io.StringIO()
        with patch.object(review_preview,"state_path",side_effect=OSError("secret path")), redirect_stderr(errors):
            self.assertNotEqual(review_preview.main([]),0)
        self.assertNotIn("secret",errors.getvalue())

    def test_closed_and_expired_tasks_are_not_candidates(self):
        self.set_task("closed")
        self.set_task("expired")
        sweep(self.db,70)
        close_task(self.db,"closed",expected=1,status="done",now=71)
        self.assertEqual(review_preview.review(self.db,145)["eligible"],0)
        with closing(connect(self.path)) as restarted:
            init(restarted)
            self.assertEqual(review_preview.review(restarted,146)["eligible"],0)
