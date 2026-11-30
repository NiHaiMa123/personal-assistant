from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import unittest

from assistant_cli.__main__ import connect, remember
from assistant_cli.qq_memory import MemoryReplies
from assistant_cli.backup import STORE_FILES, restore, snapshot


class QQMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.sqlite"
        self.claims = Path(tmp.name) / "claims.sqlite"
        self.owner = "owner_Synthetic_12"

    def put(self, value, now, scope="fiction"):
        with closing(connect(self.path)) as db:
            remember(db, scope=scope, kind="fact", key="日报时间",
                     value=value, source="模拟确认", now=now)

    def reply(self, message_id, content="查记忆 日报时间", **overrides):
        attrs = dict(chat_scope="c2c", user_id=self.owner, chat_id=self.owner,
                     message_id=message_id, content=content)
        attrs.update(overrides)
        fresh = MemoryReplies(self.path, self.claims, scope="fiction")
        return fresh.reply(SimpleNamespace(**attrs), self.owner, 100)

    def test_fresh_workers_see_current_and_previous_committed_value(self):
        self.put("晚上九点", 10)
        self.assertIn("晚上九点", self.reply("1"))
        self.put("早上八点半", 20)
        self.put("不属于此项目的数据", 30, scope="elsewhere")
        found = self.reply("2")
        self.assertIn("早上八点半", found)
        self.assertIn("模拟确认", found)
        self.assertNotIn("晚上九点", found)
        self.assertNotIn("不属于此项目", found)
        prior = self.reply("3", "查旧记忆 日报时间")
        self.assertIn("晚上九点", prior)
        self.assertIn("旧记录", prior)
        self.assertIsNone(self.reply("2"))

    def test_explicit_owner_commands_only_and_unavailable_database(self):
        self.assertIsNone(self.reply("dup", chat_scope="group"))
        self.assertIsNone(self.reply("dup", user_id="somebody_else_1234"))
        self.assertIsNone(self.reply("dup", chat_id="somebody_else_1234"))
        self.assertIsNone(self.reply("dup", "请查记忆 日报时间"))
        self.assertIsNone(self.reply("dup", "日报"))
        self.assertIn("暂时不可用", self.reply("dup"))
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.reply("dup"))

    def test_missed_key_and_oversized_fact_are_not_guessed_or_truncated(self):
        self.put("x" * 4000, 10)
        self.assertIn("太长", self.reply("1"))
        self.assertIn("没找到", self.reply("2", "查记忆 无记录"))

    def test_restored_claims_suppress_new_messages_without_changing_receipts(self):
        self.put("虚构记录", 10)
        self.assertIn("虚构记录", self.reply("before"))
        root = self.path.parent
        snapshot(self.claims, root/"snapshot", store="qq-claims", revision="a"*40)
        self.assertIn("虚构记录", self.reply("after"))
        restore(root/"snapshot", root/"restored")
        self.claims = root/"restored"/STORE_FILES["qq-claims"]
        for message in ("before", "after", "new"):
            self.assertIsNone(self.reply(message))
        with closing(sqlite3.connect(self.claims)) as db:
            self.assertEqual(db.execute("SELECT message_id FROM qq_memory_claim").fetchall(), [("before",)])

    def test_restored_memory_never_replies_with_superseded_or_current_values(self):
        self.put("旧值", 10)
        self.put("快照时的值", 20)
        root = self.path.parent
        snapshot(self.path, root/"snapshot", revision="a"*40)
        self.put("后来的值", 30)
        restore(root/"snapshot", root/"restored")
        self.path = root/"restored"/STORE_FILES["assistant"]
        self.assertIsNone(self.reply("one"))
        self.assertIsNone(self.reply("two", "查旧记忆 日报时间"))
