import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from assistant_cli import tasks
from assistant_cli.qq_memory import MemoryReplies
from assistant_cli.qq_chat import Conversation


class ReminderEchoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = int(time.time())
        db = sqlite3.connect(self.root/"tasks.sqlite"); db.row_factory = sqlite3.Row
        tasks.init(db)
        due = self.now + 3600
        tasks.set_task(db, task_id="task1", title="私有标题：给家人回电话", due=due, opens=self.now-60,
                       closes=due, evidence="confirmed", source="test", now=self.now-120, expected=0)
        db.close()
        self.bridge = MemoryReplies(self.root/"memory.sqlite", self.root/"receipts.sqlite", scope="demo",
                                    dialogue_session="s", chat_socket="/missing/chat.sock",
                                    task_path=self.root/"tasks.sqlite")
        self.chat_calls = []
        def chat(receipt, session, text):
            self.chat_calls.append(text); return "模型回答"
        self.bridge._chat = chat

    def event(self, mid, content, **fields):
        data = dict(chat_scope="c2c", chat_id="owner", user_id="owner", message_id=mid, content=content)
        data.update(fields)
        return SimpleNamespace(**data)

    def test_exact_list_is_answered_locally_before_model_and_deduplicated(self):
        reply = self.bridge.reply(self.event("m1", "待办"), "owner", self.now)
        self.assertIn("私有标题：给家人回电话", reply)
        self.assertIn("task1", reply)
        self.assertIn("修订 1", reply)
        self.assertEqual(self.chat_calls, [])
        self.assertIsNone(self.bridge.reply(self.event("m1", "待办"), "owner", self.now))

    def test_preview_is_read_only_and_unknown_receipt_is_echoed(self):
        reply = self.bridge.reply(self.event("m2", "复查待办"), "owner", self.now)
        self.assertIn("复查窗口", reply)
        self.assertIn("私有标题", reply)
        check = sqlite3.connect(self.root/"tasks.sqlite"); check.row_factory=sqlite3.Row
        self.assertEqual(check.execute("SELECT count(*) FROM task_reminder").fetchone()[0], 0)
        rows = tasks.sweep(check, self.now)
        task = tasks.claim(check, rows[0]["task_id"], rows[0]["revision"], self.now)
        self.assertIsNotNone(task)
        check.close()
        reply = self.bridge.reply(self.event("m3", "未知回执"), "owner", self.now)
        self.assertIn("结果未知", reply)
        self.assertIn("私有标题", reply)
        self.assertEqual(self.chat_calls, [])

    def test_chat_service_intercepts_exact_read_before_native_agent(self):
        chat = Conversation(self.root/"no-cli", self.root/"public.sqlite")
        chat.task_db = self.root/"tasks.sqlite"
        def forbidden(*args, **kwargs):
            raise AssertionError("native agent must not receive exact private reminder reads")
        with patch.dict("os.environ", {"PA_OWNER_AGENT_SOCKET":"/unused"}),              patch("assistant_cli.qq_chat.exchange", forbidden):
            reply = chat.reply("a"*64, "待办")
        self.assertIn("私有标题：给家人回电话", reply)

    def test_natural_operation_still_goes_to_native_agent(self):
        reply = self.bridge.reply(self.event("m4", "明早九点提醒我喝水"), "owner", self.now)
        self.assertEqual(reply, "模型回答")
        self.assertEqual(self.chat_calls, ["明早九点提醒我喝水"])

    def test_unbound_or_group_cannot_read_titles(self):
        group = self.event("m5", "待办", chat_scope="group")
        stranger = self.event("m6", "待办", user_id="stranger")
        self.assertIsNone(self.bridge.reply(group, "owner", self.now))
        self.assertIsNone(self.bridge.reply(stranger, "owner", self.now))


if __name__ == "__main__":
    unittest.main()
