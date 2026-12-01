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


class UnifiedReminderEntryTests(unittest.TestCase):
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
        def request(session, text, endpoint, *, images=None, message_id=None):
            self.chat_calls.append({"text": text, "message_id": message_id, "images": images})
            return "模型回答"
        self.request = request

    def event(self, mid, content, **fields):
        data = dict(chat_scope="c2c", chat_id="owner", user_id="owner", message_id=mid, content=content)
        data.update(fields)
        return SimpleNamespace(**data)

    def test_exact_list_is_forwarded_to_the_same_assistant_and_deduplicated(self):
        with patch("assistant_cli.qq_chat.request", self.request):
            reply = self.bridge.reply(self.event("m1", "待办"), "owner", self.now)
            duplicate = self.bridge.reply(self.event("m1", "待办"), "owner", self.now)
        self.assertEqual(reply, "模型回答")
        self.assertIsNone(duplicate)
        self.assertEqual(self.chat_calls, [{"text": "待办", "message_id": "m1", "images": None}])
        with sqlite3.connect(self.root/"receipts.sqlite") as db:
            row = db.execute("SELECT content,state FROM qq_inbound_event WHERE message_id='m1'").fetchone()
        self.assertEqual(row, ("待办", "answered"))

    def test_exact_preview_and_unknown_receipt_queries_reach_the_assistant(self):
        with patch("assistant_cli.qq_chat.request", self.request):
            first = self.bridge.reply(self.event("m2", "复查待办"), "owner", self.now)
            second = self.bridge.reply(self.event("m3", "未知回执"), "owner", self.now)
        self.assertEqual((first, second), ("模型回答", "模型回答"))
        self.assertEqual([call["text"] for call in self.chat_calls], ["复查待办", "未知回执"])

    def test_chat_service_forwards_exact_read_to_native_agent(self):
        captured = []
        def fake_exchange(endpoint, data, timeout=55):
            captured.append(data)
            return "主脑回答"
        with patch.dict("os.environ", {"PA_OWNER_AGENT_SOCKET": "/unused"}), \
             patch("assistant_cli.qq_chat.exchange", fake_exchange):
            chat = Conversation(self.root/"no-cli", self.root/"public.sqlite")
            reply = chat.reply("a"*64, "待办", message_id="m-list")
        self.assertEqual(reply, "主脑回答")
        self.assertEqual(captured[0]["text"], "待办")
        self.assertNotIn("agent_control", captured[0])

    def test_natural_operation_also_goes_to_native_agent(self):
        with patch("assistant_cli.qq_chat.request", self.request):
            reply = self.bridge.reply(self.event("m4", "明早九点提醒我喝水"), "owner", self.now)
        self.assertEqual(reply, "模型回答")
        self.assertEqual(self.chat_calls[0]["text"], "明早九点提醒我喝水")

    def test_unbound_or_group_cannot_enter_owner_assistant(self):
        group = self.event("m5", "待办", chat_scope="group")
        stranger = self.event("m6", "待办", user_id="stranger")
        with patch("assistant_cli.qq_chat.request", self.request):
            self.assertIsNone(self.bridge.reply(group, "owner", self.now))
            self.assertIsNone(self.bridge.reply(stranger, "owner", self.now))
        self.assertEqual(self.chat_calls, [])


if __name__ == "__main__":
    unittest.main()
