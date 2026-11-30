from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.__main__ import connect
from assistant_cli.tasks import accepted, claim, close_task, current, init, reconcile, set_task, sweep


class DurableTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)

    def put(self, **overrides):
        args = dict(task_id="fictional-plan", title="Check SpruceCloud renewal",
                    due=100, opens=70, closes=95, now=50, expected=0,
                    evidence="reported", source="fictional provider receipt")
        return set_task(self.db, **(args | overrides))

    def preview(self, now, db=None):
        return [(r["task_id"], r["revision"]) for r in sweep(
            self.db if db is None else db, now)]

    def state(self, revision):
        row = self.db.execute("SELECT state FROM task_reminder WHERE revision=?",
                              (revision,)).fetchone()
        return row[0] if row else None

    def test_opening_window_queues_once_and_keeps_source_uncertainty(self):
        self.assertEqual(self.put(), 1)
        self.assertEqual(self.preview(69), [])
        self.assertEqual(self.preview(70), [("fictional-plan",1)])
        self.assertEqual(self.preview(71), [("fictional-plan",1)])
        self.assertEqual(sweep(self.db,72)[0]["evidence"], "reported")
        self.assertEqual(sweep(self.db,72)[0]["source"], "fictional provider receipt")

    def test_queued_ticket_invalid_after_reschedule(self):
        self.put()
        self.preview(70)
        self.put(now=71, due=150, opens=120, closes=145, expected=1)
        self.assertIsNone(claim(self.db,"fictional-plan",1,72))
        self.assertEqual(self.state(1),"discarded")
        self.assertEqual(self.preview(121), [("fictional-plan",2)])

    def test_completion_and_cancellation_drop_queued_items(self):
        self.put()
        self.put(task_id="fictional-trial")
        self.preview(70)
        close_task(self.db,"fictional-plan", expected=1, status="done", now=71)
        close_task(self.db,"fictional-trial", expected=1, status="canceled", now=71)
        self.assertEqual(self.preview(72), [])
        self.assertIsNone(claim(self.db,"fictional-plan",1,72))

    def test_reboot_catches_all_tasks_still_inside_window(self):
        self.put()
        self.put(task_id="fictional-trial")
        with closing(connect(self.path)) as rebooted:
            init(rebooted)
            self.assertEqual(self.preview(94,rebooted),
                             [("fictional-plan",1),("fictional-trial",1)])

    def test_late_restart_does_not_send_even_if_queued(self):
        self.put()
        self.put(task_id="never-queued",opens=75,closes=90)
        self.preview(70)
        with closing(connect(self.path)) as rebooted:
            init(rebooted)
            self.assertEqual(self.preview(95,rebooted), [])
        self.assertEqual(self.state(1),"discarded")
        self.assertIsNone(claim(self.db,"fictional-plan",1,95))

    def test_unknown_outcome_survives_restart_and_suppresses_new_version(self):
        self.put()
        self.preview(70)
        self.assertIsNotNone(claim(self.db,"fictional-plan",1,71))
        self.put(now=72,due=150,opens=120,closes=145,expected=1)
        with closing(connect(self.path)) as rebooted:
            init(rebooted)
            self.assertEqual(self.preview(125,rebooted), [])
            self.assertIsNone(claim(rebooted,"fictional-plan",1,125))
        self.assertEqual(self.state(1),"unknown")

    def test_accepted_send_not_repeated_by_edit_or_claim(self):
        self.put()
        self.preview(70)
        self.assertFalse(accepted(self.db,"fictional-plan",1,"opaque",71))
        self.assertIsNotNone(claim(self.db,"fictional-plan",1,71))
        self.assertTrue(accepted(self.db,"fictional-plan",1,"opaque",72))
        self.assertFalse(accepted(self.db,"fictional-plan",1,"second",73))
        self.put(now=73,evidence="confirmed",expected=1)
        self.assertEqual(self.preview(74), [])
        self.assertEqual(current(self.db,"fictional-plan")["status"],"open")

    def test_stale_edit_rejected_and_repeated_identical_edit_is_idempotent(self):
        self.put()
        with self.assertRaises(ValueError):
            self.put(now=71,expected=0)
        self.assertEqual(self.put(now=71,expected=1), 1)

    def test_confirmed_new_deadline_can_have_new_reminder(self):
        self.put()
        self.preview(70)
        self.assertIsNotNone(claim(self.db,"fictional-plan",1,71))
        self.assertTrue(accepted(self.db,"fictional-plan",1,"opaque",72))
        self.put(now=75,due=150,opens=120,closes=145,expected=1,evidence="confirmed")
        self.assertEqual(self.preview(124), [("fictional-plan",2)])

    def test_verified_negative_is_terminal_and_stale_result_cannot_release_new_claim(self):
        self.put()
        self.preview(70)
        self.assertIsNotNone(claim(self.db, "fictional-plan", 1, 71))
        self.put(now=72, due=150, opens=120, closes=145, expected=1)
        result = dict(task_id="fictional-plan", revision=1, outcome="not_delivered",
                      reference="fixture-provider-case", now=121)
        self.assertEqual(self.preview(120), [])
        self.assertTrue(reconcile(self.db, **result))
        self.assertEqual(self.preview(122), [("fictional-plan", 2)])
        self.assertIsNotNone(claim(self.db, "fictional-plan", 2, 123))
        self.assertFalse(reconcile(self.db, **(result | {"now": 124})))
        self.assertEqual(self.state(2), "unknown")

    def test_matching_acceptance_on_recovered_state_preserves_hold(self):
        self.put()
        self.preview(70)
        self.assertIsNotNone(claim(self.db, "fictional-plan", 1, 71))
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES (1,70,72,?)", ("a" * 40,))
        result = dict(task_id="fictional-plan", revision=1, outcome="accepted",
                      reference="fixture-receipt", now=73)
        self.assertTrue(reconcile(self.db, **result))
        self.assertFalse(reconcile(self.db, **result))
        self.assertEqual(self.state(1), "accepted")
        self.assertEqual(current(self.db, "fictional-plan")["status"], "open")
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM recovery_guard").fetchone())
