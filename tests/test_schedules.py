from contextlib import closing
from datetime import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from assistant_cli import schedules, schedule_tool
from assistant_cli.public_brief import BEIJING

SESSION = "a" * 64


def ts(year, month, day, hour, minute=0):
    return int(datetime(year, month, day, hour, minute, tzinfo=BEIJING).timestamp())


def memory_db():
    db = sqlite3.connect(":memory:", timeout=5)
    db.row_factory = sqlite3.Row
    schedules.init(db)
    return db


class ScheduleStoreTests(unittest.TestCase):
    def test_create_supports_once_daily_weekly_and_light_cron(self):
        now = ts(2026, 12, 4, 8)  # Friday morning in Beijing.
        with closing(memory_db()) as db:
            once = schedules.create_schedule(db, SESSION, "once", "做一次", {"run_at": "2026-12-05 08:30"}, now=now)
            self.assertEqual(once["next_due"], ts(2026, 12, 5, 8, 30))
            daily = schedules.create_schedule(db, SESSION, "daily", "每天", {"time": "08:30"}, now=now)
            self.assertEqual(daily["next_due"], ts(2026, 12, 4, 8, 30))
            weekly = schedules.create_schedule(db, SESSION, "weekly", "每周", {"weekday": 1, "time": "09:00"}, now=now)
            self.assertEqual(weekly["next_due"], ts(2026, 12, 7, 9))
            cron = schedules.create_schedule(db, SESSION, "cron", "cron", {"expression": "15 9 * * 1-5"}, now=now)
            self.assertEqual(cron["next_due"], ts(2026, 12, 4, 9, 15))
            with self.assertRaisesRegex(ValueError, "range is reversed"):
                schedules.create_schedule(db, SESSION, "cron", "bad", {"expression": "5-1 * * * *"}, now=now)
            with self.assertRaisesRegex(ValueError, "future"):
                schedules.create_schedule(db, SESSION, "once", "bad", {"run_at": "2026-12-03 08:30"}, now=now)

    def test_missed_recurring_occurrences_are_coalesced_and_claimed_once(self):
        start = ts(2026, 12, 4, 8)
        claim_time = ts(2026, 12, 6, 9)
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "daily", "每天检查", {"time": "08:30"}, now=start)
            db.commit()
            claimed, skipped = schedules.claim_due(db, claim_time, lease_seconds=300)
            self.assertEqual(skipped, [])
            self.assertEqual(len(claimed), 1)
            claim = claimed[0]
            self.assertEqual(claim["schedule_id"], row["schedule_id"])
            self.assertEqual(claim["revision"], 1)
            self.assertEqual(claim["due_ts"], ts(2026, 12, 6, 8, 30))
            self.assertEqual(claim["coalesced"], 3)
            again, _ = schedules.claim_due(db, claim_time, lease_seconds=300)
            self.assertEqual(again, [])
            current = db.execute("SELECT next_due FROM schedule WHERE id=?", (row["schedule_id"],)).fetchone()
            self.assertEqual(current["next_due"], ts(2026, 12, 7, 8, 30))
            count = db.execute("SELECT count(*) AS c FROM schedule_claim WHERE schedule_id=?",
                               (row["schedule_id"],)).fetchone()["c"]
            self.assertEqual(count, 1)
            self.assertTrue(schedules.finish_claim(db, claim["claim_token"], "done", "finished", claim_time + 5))

    def test_expired_lease_is_reclaimed_with_same_stable_triple(self):
        start = ts(2026, 12, 4, 8)
        due = start + 600
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "once", "一次", {"run_at": due}, now=start)
            db.commit()
            claimed, _ = schedules.claim_due(db, due + 1, lease_seconds=300)
            self.assertEqual(len(claimed), 1)
            first = claimed[0]
            db.execute("UPDATE schedule_claim SET lease_expires=? WHERE id=?", (due + 10, first["claim_id"]))
            db.commit()
            reclaimed, _ = schedules.claim_due(db, due + 20, lease_seconds=300)
            self.assertEqual(len(reclaimed), 1)
            second = reclaimed[0]
            self.assertEqual(second["claim_id"], first["claim_id"])
            self.assertEqual(second["due_ts"], first["due_ts"])
            self.assertEqual(second["revision"], first["revision"])
            self.assertNotEqual(second["claim_token"], first["claim_token"])
            self.assertFalse(schedules.finish_claim(db, first["claim_token"], "done", "old", due + 21))
            self.assertTrue(schedules.finish_claim(db, second["claim_token"], "done", "new", due + 22))
            inactive = db.execute("SELECT active,next_due FROM schedule WHERE id=?", (row["schedule_id"],)).fetchone()
            self.assertEqual(inactive["active"], 0)
            self.assertIsNone(inactive["next_due"])

    def test_edit_and_cancel_invalidate_old_claims(self):
        start = ts(2026, 12, 4, 8)
        due = ts(2026, 12, 4, 8, 30)
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "daily", "每天", {"time": "08:30"}, now=start)
            db.commit()
            claim = schedules.claim_due(db, due + 1, lease_seconds=300)[0][0]
            edited = schedules.edit_schedule(db, SESSION, row["schedule_id"], {"time": "09:00"},
                                             expected=1, now=due + 2)
            self.assertEqual(edited["revision"], 2)
            db.commit()
            self.assertFalse(schedules.claim_is_current(db, claim))
            self.assertTrue(schedules.finish_claim(db, claim["claim_token"], "superseded", "edited", due + 3))
            self.assertFalse(schedules.finish_claim(db, claim["claim_token"], "done", "too late", due + 4))
            cancelled = schedules.cancel_schedule(db, SESSION, row["schedule_id"], expected=2, now=due + 5)
            self.assertFalse(cancelled["active"])
            self.assertEqual(cancelled["revision"], 3)

    def test_rate_limiter_skips_hot_schedules(self):
        start = ts(2026, 12, 4, 8)
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "cron", "频繁", {"expression": "* * * * *"}, now=start)
            for index in range(schedules.MAX_RUNS_PER_SCHEDULE_HOUR):
                db.execute("""INSERT INTO schedule_claim(
                    schedule_id,revision,due_ts,token,state,coalesced,claimed,lease_expires,finished)
                    VALUES(?,?,?,?, 'done',1,?,?,?)""",
                           (row["schedule_id"], 1, start + index, "old" + str(index), start + index,
                            start + index + 30, start + index + 31))
            db.execute("UPDATE schedule SET next_due=? WHERE id=?", (start + 120, row["schedule_id"]))
            db.commit()
            claimed, skipped = schedules.claim_due(db, start + 120, lease_seconds=300)
            self.assertEqual(claimed, [])
            self.assertEqual(skipped, [{"schedule_id": row["schedule_id"], "reason": "rate_limited"}])
            current = db.execute("SELECT throttled_until,next_due FROM schedule WHERE id=?",
                                 (row["schedule_id"],)).fetchone()
            self.assertIsNotNone(current["throttled_until"])
            self.assertGreater(current["next_due"], start + 120)

    def test_automation_sessions_cannot_create_nested_schedules(self):
        now = ts(2026, 12, 4, 8)
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "daily", "每天", {"time": "08:30"}, now=now)
            runtime_session = db.execute("SELECT runtime_session FROM schedule WHERE id=?",
                                         (row["schedule_id"],)).fetchone()["runtime_session"]
            with self.assertRaisesRegex(ValueError, "nested"):
                schedules.create_schedule(db, runtime_session, "daily", "循环", {"time": "09:00"}, now=now)

    def test_unique_claim_triple_is_enforced(self):
        start = ts(2026, 12, 4, 8)
        with closing(memory_db()) as db:
            row = schedules.create_schedule(db, SESSION, "daily", "每天", {"time": "08:30"}, now=start)
            db.commit()
            claim = schedules.claim_due(db, ts(2026, 12, 4, 8, 31), lease_seconds=300)[0][0]
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("""INSERT INTO schedule_claim(
                    schedule_id,revision,due_ts,token,state,coalesced,claimed,lease_expires)
                    VALUES(?,?,?,?, 'claimed',1,?,?)""",
                           (row["schedule_id"], claim["revision"], claim["due_ts"], "other", start, start + 300))


class ScheduleToolTests(unittest.TestCase):
    def test_create_list_preview_edit_and_cancel(self):
        start = ts(2026, 12, 4, 8)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.sqlite"
            raw = json.dumps({"action": "create", "kind": "daily", "time": "08:30",
                              "instruction": "检查合成事项", "notify_scope": "none",
                              "condition": {"source": "fixture"}}, ensure_ascii=False)
            created = schedule_tool.execute_path(path, SESSION, raw, now=start)
            self.assertEqual(created["status"], "ok")
            schedule = created["schedule"]
            listed = schedule_tool.execute_path(path, SESSION, '{"action":"list"}', now=start)
            self.assertEqual(len(listed["schedules"]), 1)
            preview = schedule_tool.execute_path(path, SESSION, '{"action":"preview"}', now=ts(2026, 12, 4, 8, 31))
            self.assertEqual(len(preview["due_now"]), 1)
            edit = json.dumps({"action": "edit", "schedule_id": schedule["schedule_id"], "expected": 1,
                               "time": "09:00"}, ensure_ascii=False)
            edited = schedule_tool.execute_path(path, SESSION, edit, now=start + 10)
            self.assertEqual(edited["schedule"]["revision"], 2)
            self.assertEqual(edited["schedule"]["spec"]["time"], "09:00")
            cancel = json.dumps({"action": "cancel", "schedule_id": schedule["schedule_id"], "expected": 2})
            cancelled = schedule_tool.execute_path(path, SESSION, cancel, now=start + 20)
            self.assertFalse(cancelled["schedule"]["active"])
            with self.assertRaisesRegex(ValueError, "unexpected"):
                schedule_tool.execute_path(path, SESSION, '{"action":"create","kind":"daily","time":"08:30","instruction":"x","evil":true}', now=start)


if __name__ == "__main__":
    unittest.main()
