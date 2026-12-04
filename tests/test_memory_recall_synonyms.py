from contextlib import closing
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from assistant_cli.__main__ import connect
from assistant_cli import agent_runtime, memory_ops, memory_tool, owner_context, qq_chat
from assistant_cli.qq_memory import MemoryReplies
from tests.acp_fixture import install


class MemoryNearSynonymRecallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.sqlite"
        with closing(connect(self.path)) as db:
            facts = (
                ("qa-scope", "owner_fact", "松果测试暗号", "青铜4821", "m1", 100),
                ("qa-scope", "owner_fact", "银杏验收口令", "amber902", "m2", 101),
                ("qa-scope", "owner_fact", "南仓备件货架号", "B3-09", "m3", 102),
                ("qa-scope", "preference", "云杉发布规范", "先跑离线单测再通知", "m4", 103),
                ("qa-scope", "owner_fact", "青石测试账号", "qingshi_qa01", "m5", 104),
                ("qa-scope", "owner_fact", "Orion联调密码", "orion#771", "m6", 105),
                ("other-scope", "owner_fact", "松果测试暗号", "跨作用域秘密9999", "mx", 106),
            )
            for scope, kind, key, value, mid, now in facts:
                memory_ops.write_fact(
                    db,
                    scope=scope,
                    kind=kind,
                    key=key,
                    value=value,
                    source="合成测试陈述",
                    source_message_id=mid,
                    now=now,
                )

    def _ctx_keys(self, question, *, now=500):
        packet = memory_tool.context_path(self.path, "qa-scope", question, now=now)
        return [row["key"] for row in packet["records"]]

    def _tool_keys(self, query, *, now=500):
        raw = json.dumps({"action": "query", "query": query}, ensure_ascii=False)
        res = memory_tool.execute_path(self.path, "s" * 64, "qa-scope", raw, now=now)
        return [row["key"] for row in res["records"]]

    def test_first_hit_across_unseen_near_synonyms_and_scopes(self):
        cases = (
            ("之前存的那个松果验收口令是什么", "松果测试暗号", "松果验收口令"),
            ("我之前留下的松果核验密码是多少", "松果测试暗号", "松果 口令"),
            ("之前存的那个银杏测试暗号是什么", "银杏验收口令", "银杏暗号"),
            ("之前记的南仓备件库位编码是多少", "南仓备件货架号", "南仓库位"),
            ("之前存的南仓编号是多少", "南仓备件货架号", "南仓备件 编号"),
            ("之前定好的云杉上线流程是什么", "云杉发布规范", "云杉规则"),
            ("之前存的青石联调账户名叫什么", "青石测试账号", "青石账户"),
            ("我以前设过的orion测试口令是什么", "Orion联调密码", "orion口令"),
            ("之前存的那个Orion验收密钥是什么", "Orion联调密码", "Orion"),
        )
        for question, expected_key, concise_query in cases:
            with self.subTest(question=question, concise_query=concise_query):
                ctx_hits = self._ctx_keys(question)
                self.assertTrue(ctx_hits, f"context_path missed {question!r}")
                self.assertEqual(ctx_hits[0], expected_key)
                tool_hits = self._tool_keys(concise_query)
                self.assertTrue(tool_hits, f"memory_tool missed {concise_query!r}")
                self.assertEqual(tool_hits[0], expected_key)

        ctx_rows = memory_tool.context_path(self.path, "qa-scope", "之前存的那个松果验收口令是什么", now=500)["records"]
        self.assertEqual([r["value"] for r in ctx_rows], ["青铜4821"])

    def test_same_name_disambiguation_conflicting_facets_and_low_confidence_blocking(self):
        with closing(connect(self.path)) as db:
            memory_ops.write_fact(
                db, scope="qa-scope", kind="owner_fact", key="松果生产暗号", value="白银9901",
                source="合成测试陈述", source_message_id="m-prod", now=200,
            )
            memory_ops.write_fact(
                db, scope="qa-scope", kind="preference", key="松果周会时间", value="每周五上午十点",
                source="合成测试陈述", source_message_id="m-meet", now=201,
            )

        self.assertEqual(self._ctx_keys("之前存的那个松果验收口令是什么")[0], "松果测试暗号")
        self.assertEqual(self._ctx_keys("之前存的那个松果生产口令是什么")[0], "松果生产暗号")
        self.assertNotIn("松果周会时间", self._ctx_keys("之前存的那个松果验收口令是什么"))

        ambiguous_ctx = self._ctx_keys("之前存的那个松果口令是什么")
        self.assertEqual(set(ambiguous_ctx), {"松果测试暗号", "松果生产暗号"})
        ambiguous_tool = self._tool_keys("松果口令")
        self.assertEqual(set(ambiguous_tool), {"松果测试暗号", "松果生产暗号"})
        self.assertEqual(self._tool_keys("松果周会"), ["松果周会时间"])

        for low_conf in ("之前存的测试口令是什么", "口令是什么", "验收口令", "核桃验收口令是什么"):
            with self.subTest(low_conf=low_conf):
                self.assertEqual(self._ctx_keys(low_conf), [])

        with closing(connect(self.path)) as db:
            memory_ops.write_fact(
                db, scope="facet-only", kind="owner_fact", key="验收暗号", value="琥珀6610",
                source="合成测试陈述", now=210,
            )
            matched = memory_ops.search(db, scope="facet-only", query="之前存的测试口令是什么", now=500)
            self.assertEqual([r["key"] for r in matched], ["验收暗号"])
            mismatched = memory_ops.search(db, scope="facet-only", query="核桃测试口令是什么", now=500)
            self.assertEqual(mismatched, [])

    def test_irrelevant_questions_never_recall(self):
        irrelevant = (
            "松果是什么植物",
            "什么是松果",
            "松果怎么种",
            "松果有哪些品种",
            "怎么设计验收口令",
            "南仓今天下雨吗",
            "服务器怎么重装",
            "周二会下雨吗",
            "今天天气怎么样",
        )
        for question in irrelevant:
            with self.subTest(question=question):
                self.assertEqual(self._ctx_keys(question), [])
        self.assertEqual(self._tool_keys("水星"), [])

    def test_superseded_expired_and_forgotten_records_never_resurface(self):
        with closing(connect(self.path)) as db:
            old_id = memory_ops.write_fact(
                db, scope="qa-scope", kind="owner_fact", key="胡桃测试暗号", value="旧版0001",
                source="合成测试陈述", source_message_id="m-old", now=100,
            )
            new_id = memory_ops.write_fact(
                db, scope="qa-scope", kind="owner_fact", key="胡桃测试暗号", value="新版0002",
                source="合成更正", source_message_id="m-new", now=200,
            )
            self.assertNotEqual(old_id, new_id)
            memory_ops.write_fact(
                db, scope="qa-scope", kind="owner_fact", key="胡桃测试暗号", value="临时例外0003",
                source="合成例外", valid_from=1000, valid_to=2000, role="exception",
                source_message_id="m-exc", now=300,
            )

        during_exc = memory_tool.context_path(self.path, "qa-scope", "之前存的胡桃验收口令是什么", now=1500)
        self.assertEqual([r["value"] for r in during_exc["records"]], ["临时例外0003"])

        after_exc = memory_tool.context_path(self.path, "qa-scope", "之前存的胡桃验收口令是什么", now=2500)
        self.assertEqual([r["value"] for r in after_exc["records"]], ["新版0002"])
        self.assertNotIn("旧版0001", json.dumps(after_exc, ensure_ascii=False))

        forgot = json.loads(
            json.dumps(
                memory_tool.execute_path(
                    self.path, "s" * 64, "qa-scope",
                    json.dumps({"action": "forget", "record_ids": [new_id]}),
                    now=2600,
                )
            )
        )
        self.assertEqual(forgot["status"], "forgotten")
        for query in ("之前存的胡桃验收口令是什么", "之前存的胡桃测试暗号是什么", "胡桃验收口令", "胡桃测试暗号"):
            self.assertEqual(self._ctx_keys(query, now=2700), [])
            self.assertEqual(self._tool_keys(query, now=2700), [])
        core = owner_context.core_memory_packet(self.path, "qa-scope", now=2700)
        self.assertNotIn("新版0002", json.dumps(core, ensure_ascii=False))
        self.assertNotIn("旧版0001", json.dumps(core, ensure_ascii=False))
        with closing(connect(self.path)) as db:
            active = db.execute(
                "SELECT count(*) FROM memory WHERE scope='qa-scope' AND key='胡桃测试暗号' AND forgotten IS NULL AND superseded IS NULL"
            ).fetchone()[0]
        self.assertEqual(active, 0)


@unittest.skipUnless(hasattr(os, "getuid"), "production uses Unix peer credentials")
class NewConversationIngressRecallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "agent-state").mkdir()
        self.memory_path = self.root / "memory.sqlite"
        with closing(connect(self.memory_path)) as db:
            memory_ops.write_fact(
                db,
                scope="qa-scope",
                kind="owner_fact",
                key="松果测试暗号",
                value="青铜4821",
                source="合成测试陈述",
                source_message_id="m-seed",
                now=100,
            )

        self.runtime = agent_runtime.Runtime(self.root / "agent-state")
        self.addCleanup(self.runtime.close)
        self.native = socketserver.ThreadingUnixStreamServer(str(self.root / "native.sock"), agent_runtime.Handler)
        self.chat_server = socketserver.ThreadingUnixStreamServer(str(self.root / "chat.sock"), qq_chat.Handler)
        self.native.runtime = self.runtime

        self.conv = qq_chat.Conversation(self.root / "missing-cli", self.root / "public.sqlite")
        self.conv.agent_socket = str(self.root / "native.sock")
        self.conv.memory_db = str(self.memory_path)
        self.conv.owner_scope = "qa-scope"
        self.conv.task_db = str(self.root / "tasks.sqlite")
        self.conv.profile_db = str(self.root / "profile.sqlite3")
        self.conv.schedule_db = str(self.root / "schedules.sqlite")
        self.conv.delivery_db = str(self.root / "ledger.sqlite")
        self.conv.watcher_db = str(self.root / "watchers.sqlite")
        self.conv.inbox = str(self.root / "inbox.sqlite")
        self.chat_server.conversation = self.conv
        self.chat_server.gateway_uid = os.getuid()
        self.chat_server.turn_lock = threading.Lock()
        for srv in (self.native, self.chat_server):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.shutdown)
            self.addCleanup(srv.server_close)

        self.bridge = MemoryReplies(
            self.memory_path,
            self.root / "receipts.sqlite",
            scope="qa-scope",
            dialogue_session="owner-c2c",
            chat_socket=str(self.root / "chat.sock"),
        )
        install(self, self.root)
        self.prompts = []
        real_build_blocks = self.runtime.build_blocks

        def capture_blocks(*args, **kwargs):
            blocks = real_build_blocks(*args, **kwargs)
            self.prompts.append(blocks[-1]["text"])
            return blocks

        self.runtime.build_blocks = capture_blocks

    def _send_qq_like(self, mid, content, now=None):
        event = SimpleNamespace(
            chat_scope="c2c",
            chat_id="owner",
            user_id="owner",
            message_id=mid,
            content=content,
        )
        return self.bridge.reply(event, "owner", int(time.time()) if now is None else int(now))

    def test_first_recall_after_new_conversation_and_non_resurrection_after_forget(self):
        self._send_qq_like("m-new-1", "新对话", now=1000)
        self._send_qq_like("m-ask-1", "之前存的那个松果验收口令是什么", now=1001)

        first_ask_prompt = self.prompts[-1]
        self.assertIn("松果测试暗号", first_ask_prompt)
        self.assertIn("青铜4821", first_ask_prompt)

        session_key = self.bridge._session_key("owner")
        direct_tool = json.loads(
            self.conv.tool(session_key, "memory", json.dumps({"action": "query", "query": "松果验收口令"}))
        )
        self.assertEqual([r["key"] for r in direct_tool["records"]], ["松果测试暗号"])
        self.assertEqual(direct_tool["records"][0]["value"], "青铜4821")
        record_id = direct_tool["records"][0]["id"]

        forgot = json.loads(
            self.conv.tool(session_key, "memory", json.dumps({"action": "forget", "record_ids": [record_id]}))
        )
        self.assertEqual(forgot["status"], "forgotten")
        self.assertTrue(forgot["conversation_reset"])

        with closing(connect(self.memory_path)) as db:
            active_count = db.execute(
                "SELECT count(*) FROM memory WHERE scope='qa-scope' AND forgotten IS NULL AND superseded IS NULL"
            ).fetchone()[0]
        self.assertEqual(active_count, 0)
        self.assertEqual(owner_context.core_memory_packet(self.memory_path, "qa-scope")["entries"], [])

        self._send_qq_like("m-new-2", "新对话", now=1002)
        self._send_qq_like("m-ask-2", "之前存的那个松果验收口令是什么", now=1003)

        after_forget_prompt = self.prompts[-1]
        self.assertNotIn("青铜4821", after_forget_prompt)
        self.assertNotIn("松果测试暗号", after_forget_prompt)
        tool_after = json.loads(
            self.conv.tool(session_key, "memory", json.dumps({"action": "query", "query": "松果验收口令"}))
        )
        self.assertEqual(tool_after["records"], [])


if __name__ == "__main__":
    unittest.main()
