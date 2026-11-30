from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import unittest

from assistant_cli.__main__ import connect, forget, remember
from assistant_cli.qq_memory import FOCUS_SECONDS, MemoryReplies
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

    def reply(self, message_id, content="查记忆 日报时间", *, session=None, scope="fiction", owner=None, now=100, **overrides):
        owner = owner or self.owner
        attrs = dict(chat_scope="c2c", user_id=owner, chat_id=owner,
                     message_id=message_id, content=content)
        attrs.update(overrides)
        fresh = MemoryReplies(self.path, self.claims, scope=scope, dialogue_session=session)
        return fresh.reply(SimpleNamespace(**attrs), owner, now)

    def test_plain_question_and_followup_across_cli_processes_keep_evidence_and_deduplicate(self):
        args = [sys.executable, "-X", "utf8", "-m", "assistant_cli.qq_memory", "--owner", self.owner,
                "--scope", "fiction", "--memory", str(self.path), "--receipts", str(self.claims),
                "--dialogue-session", "fixture-session"]
        def run(mid, question, **overrides):
            event = dict(chat_scope="c2c", user_id=self.owner, chat_id=self.owner, message_id=mid, content=question)
            got = subprocess.run(args, input=json.dumps(event | overrides), encoding="utf-8", capture_output=True, check=True)
            return json.loads(got.stdout)["preview"]
        def put(value, when):
            with closing(connect(self.path)) as db:
                return remember(db, scope="fiction", kind="fact", key="集合时间", value=value,
                                source="虚构日程", now=when)
        old = put("08:30，暂定", 10)
        for overrides in ({"chat_scope": "group"}, {"chat_id": "other"}, {"user_id": "other"}):
            self.assertIsNone(run("one", "集合时间？", **overrides))
        self.assertEqual(run("one", "集合时间？"), f"暂定 08:30 集合。\n记录 {old} · 虚构日程")
        new = put("09:00，已确认", 20)
        follow = "跟之前有变化吗？"
        self.assertEqual(run("two", follow),
                         f"现在是 09:00，已确认。原先暂定 08:30。\n记录 {new} · 虚构日程\n记录 {old} · 虚构日程")
        self.assertIsNone(run("two", follow))
        self.assertIsNone(run("unused", "日报"))
        self.assertIsNone(run("unused", "Gemini CLI 最新稳定版是多少？"))
        with closing(sqlite3.connect(self.claims)) as db:
            dump = "\n".join(db.iterdump())
            for private in (self.owner, "集合时间", "虚构日程", follow, "08:30", "09:00", "unused"):
                self.assertNotIn(private, dump)
            self.assertEqual(db.execute("SELECT count(*) FROM qq_memory_claim").fetchone()[0], 2)

    def test_followup_reference_is_scoped_expires_and_detects_deleted_rowid_reuse(self):
        self.put("原始日程", 10)
        question, follow = "日报时间？", "跟之前有变化吗？"
        def ask(mid, content, **fields):
            return self.reply(mid, content, **({"session": "s"} | fields))
        self.assertIsNone(self.reply("legacy", question))
        self.assertIn("原始日程", ask("one", question))
        for i, fields in enumerate(({"owner": "other-owner"}, {"scope": "other"}, {"session": "other"})):
            self.assertIn("告诉我名称", ask(f"other-{i}", follow, **fields))
        self.assertIn("告诉我名称", ask("expired", follow, now=100 + FOCUS_SECONDS))
        self.assertIn("原始日程", ask("again", question, now=800))
        with closing(connect(self.path)) as db:
            old = db.execute("SELECT id FROM memory").fetchone()[0]
            forget(db, scope="fiction", kind="fact", key="日报时间")
            new = remember(db, scope="fiction", kind="fact", key="无关时间", value="私有新事项", source="fixture", now=801)
            self.assertEqual(old, new)
        self.assertIn("告诉我名称", ask("reused", follow, now=802))
        self.assertIn("私有新事项", ask("named", "无关时间？", now=803))
        self.assertIn("没有查到", ask("missing", "培训时间？", now=804))
        self.assertIn("告诉我名称", ask("after-miss", follow, now=805))
        self.assertIn("私有新事项", ask("new-topic", "无关时间？", now=806))
        self.assertIsNone(ask("routed-elsewhere", "换个话题", now=807))
        self.assertIn("告诉我名称", ask("after-topic-change", follow, now=808))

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
