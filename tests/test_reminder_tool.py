import json
from pathlib import Path
import tempfile
import unittest

from assistant_cli import tasks
from assistant_cli.reminder_tool import execute_path
from assistant_cli.__main__ import connect
from assistant_cli.qq_chat import Conversation
from assistant_cli.reminder_delivery import deliver_due


class ReminderToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name)/"tasks.sqlite"
        self.session = "a" * 64
        self.now = 1_780_000_000

    def call(self, obj, now=None):
        return execute_path(self.db, self.session, json.dumps(obj, ensure_ascii=False), self.now if now is None else now)

    def test_create_preview_reschedule_complete_and_no_repeat(self):
        due = self.now + 3600
        created = self.call({"action": "create", "title": "给朋友回电话", "due": due, "lead_minutes": 60})
        self.assertEqual(created["revision"], 1)
        self.assertTrue(created["task_id"].startswith("qq_"))
        same = self.call({"action": "create", "title": "给朋友回电话", "due": due, "lead_minutes": 60})
        self.assertEqual((same["task_id"], same["revision"]), (created["task_id"], 1))
        listed = self.call({"action": "list"})
        self.assertEqual([row["title"] for row in listed["open"]], ["给朋友回电话"])

        preview = self.call({"action": "preview"})
        self.assertEqual(preview["eligible"], 1)
        moved = self.call({"action": "reschedule", "task_id": created["task_id"], "expected": 1,
                           "due": due + 7200, "lead_minutes": 30})
        self.assertEqual(moved["revision"], 2)
        self.assertEqual(self.call({"action": "list"})["open"][0]["due"], due + 7200)
        with self.assertRaises(ValueError):
            self.call({"action": "reschedule", "task_id": created["task_id"], "expected": 1, "due": due + 7300})
        done = self.call({"action": "complete", "task_id": created["task_id"], "expected": 2})
        self.assertEqual(done["state"], "done")
        self.assertEqual(self.call({"action": "list"})["open"], [])
        self.assertEqual(self.call({"action": "preview"})["eligible"], 0)

    def test_cancel_unknown_and_validation(self):
        due = self.now + 3600
        created = self.call({"action": "create", "title": "提交表单", "due": "2099-01-02 08:30"}, now=1)
        canceled = self.call({"action": "cancel", "task_id": created["task_id"], "expected": 1}, now=2)
        self.assertEqual(canceled["state"], "canceled")
        self.assertEqual(self.call({"action": "unknown"}, now=3)["unknown"], [])
        for bad in (
                {"action": "create", "title": "", "due": self.now + 100},
                {"action": "create", "title": "x", "due": self.now - 1},
                {"action": "create", "title": "token=abcdef123456", "due": self.now + 100},
                {"action": "create", "title": "x", "due": self.now + 100, "lead_minutes": 0},
                {"action": "explode"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call(bad)
        with self.assertRaises(ValueError):
            execute_path(self.db, self.session, "not json", self.now)

    def test_exact_title_can_close_without_listing_and_ambiguity_stays_generic(self):
        due = self.now + 3600
        first = self.call({"action":"create", "title":"唯一事项", "due":due})
        done = self.call({"action":"complete", "title":"唯一事项"})
        self.assertEqual((done["task_id"], done["state"]), (first["task_id"], "done"))
        self.assertNotIn("唯一事项", json.dumps(done, ensure_ascii=False))
        self.call({"action":"create", "title":"重复事项", "due":due})
        # A separate session hashes to a different task ID, so this is a second open row with the same title.
        execute_path(self.db, "b"*64, json.dumps({"action":"create", "title":"重复事项", "due":due}), self.now)
        with self.assertRaisesRegex(ValueError, "no unique open task"):
            self.call({"action":"cancel", "title":"重复事项"})

    def test_shared_files_are_group_accessible(self):
        self.call({"action": "create", "title": "检查权限", "due": self.now + 100})
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o660)

    def test_qq_frontdoor_executes_schema_and_never_raises_validation_details_away(self):
        chat = Conversation(Path(self.tmp.name)/"no-cli", Path(self.tmp.name)/"public.sqlite")
        chat.task_db = self.db
        created = json.loads(chat.tool(self.session, "reminders", json.dumps(
            {"action": "create", "title": "门口取快递", "due": 2000000000}, ensure_ascii=False)))
        self.assertEqual(created["status"], "ok")
        blocked = chat.tool(self.session, "reminders", '{"action":"list"}')
        self.assertIn("[[qq-view-", blocked)
        self.assertNotIn("门口取快递", blocked)
        self.assertNotIn("门口取快递", chat.render_local("another-session", blocked))
        self.assertIn("门口取快递", chat.render_local(self.session, blocked))
        self.assertNotIn("门口取快递", chat.render_local(self.session, blocked))
        done = json.loads(chat.tool(self.session, "reminders", json.dumps(
            {"action":"complete", "title":"门口取快递"}, ensure_ascii=False)))
        self.assertEqual(done["state"], "done")
        self.assertNotIn("门口取快递", json.dumps(done, ensure_ascii=False))
        bad = chat.tool(self.session, "reminders", '{"action":"create","title":"","due":1}')
        self.assertIn("提醒操作未执行", bad)

    def test_delivery_accepts_once_and_leaves_unknown_without_retry(self):
        first = self.call({"action": "create", "title": "喝水", "due": self.now + 300, "lead_minutes": 10})
        second = self.call({"action": "create", "title": "站起来活动", "due": self.now + 300, "lead_minutes": 10})
        from assistant_cli.reminder_tool import connect_tasks
        sent = []
        with connect_tasks(self.db) as db:
            counts = deliver_due(db, self.now + 1,
                                 lambda text, task: sent.append((text, task)) or "receipt-" + task["task_id"][:6])
            self.assertEqual(counts, {"eligible": 2, "claimed": 2, "accepted": 2, "unknown": 0, "skipped": 0})
            self.assertEqual(len(sent), 2)
            self.assertTrue(all("提醒：" in text and "北京时间" in text for text, _ in sent))
            again = deliver_due(db, self.now + 2, lambda text, task: "duplicate")
            self.assertEqual(again["claimed"], 0)

        failing = self.call({"action": "create", "title": "给手机充电", "due": self.now + 500, "lead_minutes": 20})
        def broken(text, task):
            raise RuntimeError("ambiguous provider result")
        with connect_tasks(self.db) as db:
            counts = deliver_due(db, self.now + 3, broken)
            self.assertEqual(counts["unknown"], 1)
            retry = deliver_due(db, self.now + 4, lambda text, task: "new-receipt")
            self.assertEqual(retry["claimed"], 0)
            unknown = self.call({"action": "unknown"})["unknown"]
            self.assertEqual([row["title"] for row in unknown], ["给手机充电"])


if __name__ == "__main__":
    unittest.main()
