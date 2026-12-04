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
        self.captured_contexts = []
        real_build_blocks = self.runtime.build_blocks

        def capture_blocks(*args, **kwargs):
            ctx = args[1] if len(args) > 1 else kwargs.get("ctx")
            self.captured_contexts.append(json.loads(json.dumps(ctx, ensure_ascii=False)))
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

    def test_opt_out_hides_core_and_recovers_on_next_turn(self):
        self._send_qq_like("m-optout-1", "不要查记忆，青铜4821 适不适合当名字？", now=1100)
        optout_ctx = self.captured_contexts[-1]
        optout_prompt = self.prompts[-1]
        self.assertTrue(optout_ctx["memory"].get("suppressed"))
        self.assertEqual(optout_ctx["memory"]["records"], [])
        self.assertEqual(optout_ctx["memory"]["core"]["entries"], [])
        self.assertNotIn("核心记忆摘要", optout_prompt)
        self.assertNotIn("松果测试暗号", optout_prompt)

        self._send_qq_like("m-recover-1", "之前存的那个松果验收口令是什么", now=1101)
        recover_ctx = self.captured_contexts[-1]
        recover_prompt = self.prompts[-1]
        self.assertFalse(recover_ctx["memory"].get("suppressed", False))
        self.assertEqual([r["key"] for r in recover_ctx["memory"]["records"]], ["松果测试暗号"])
        self.assertTrue(recover_ctx["memory"]["core"]["entries"])
        self.assertIn("核心记忆摘要", recover_prompt)
        self.assertIn("松果测试暗号", recover_prompt)

    def test_first_packet_blocks_refusal_and_unrelated_literal_when_outside_core(self):
        with closing(connect(self.memory_path)) as db:
            target_id = memory_ops.write_fact(
                db,
                scope="qa-scope",
                kind="owner_fact",
                key="赤陶测试暗号",
                value="北极快艇-519204",
                source="合成测试陈述",
                source_message_id="m-terracotta",
                now=50,
            )
            for idx in range(1, 28):
                memory_ops.write_fact(
                    db,
                    scope="qa-scope",
                    kind="owner_fact",
                    key=f"填充条目{idx:02d}",
                    value=f"无关填充值{idx:02d}",
                    source="合成填充",
                    source_message_id=f"m-pad-{idx:02d}",
                    now=200 + idx,
                )

        core = owner_context.core_memory_packet(self.memory_path, "qa-scope")
        self.assertNotIn("赤陶测试暗号", json.dumps(core, ensure_ascii=False))
        self.assertNotIn("北极快艇-519204", json.dumps(core, ensure_ascii=False))

        for mid, text in (
            ("m-refuse-1", "这个词组 北极快艇-519204 适合用作虚构游戏的关卡标题吗？不要查记忆。"),
            ("m-refuse-2", "北极快艇-519204 是什么？别查我的记忆，按字面分析就行"),
            ("m-creative-1", "这个词组 北极快艇-519204 适合用作虚构游戏的关卡标题吗？"),
            ("m-translate-1", "把 北极快艇-519204 翻译成英文"),
            ("m-explain-1", "解释一下 北极快艇-519204 这几个字的画面感"),
            ("m-write-1", "用 北极快艇-519204 写一句科幻小说开头"),
        ):
            with self.subTest(mid=mid, text=text):
                self._send_qq_like(mid, text, now=1200)
                ctx = self.captured_contexts[-1]
                prompt = self.prompts[-1]
                self.assertEqual(ctx["memory"]["records"], [], msg=f"unexpected records for {text!r}")
                self.assertNotIn("赤陶测试暗号", prompt)
                self.assertNotIn(str(target_id), json.dumps(ctx["memory"]["records"]))

        for mid, text in (
            ("m-nonet-syn", "别联网、查记忆，之前存的赤陶验收口令是什么"),
            ("m-nonet-val", "不要联网，查一下我的记忆里有没有北极快艇-519204"),
            ("m-val-cue", "我之前存过北极快艇-519204吗"),
        ):
            with self.subTest(mid=mid, text=text):
                self._send_qq_like(mid, text, now=1201)
                ctx = self.captured_contexts[-1]
                self.assertFalse(ctx["memory"].get("suppressed", False))
                self.assertEqual([r["key"] for r in ctx["memory"]["records"]], ["赤陶测试暗号"])
                self.assertEqual(ctx["memory"]["records"][0]["id"], target_id)


class MemoryIntentGatingTests(unittest.TestCase):
    def test_opt_out_and_creative_literal_gating(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "memory.sqlite"
            with closing(connect(path)) as db:
                memory_ops.write_fact(
                    db, scope="demo", kind="owner_fact", key="赤陶测试暗号",
                    value="北极快艇-519204", source="合成测试陈述", now=50,
                )
                memory_ops.write_fact(
                    db, scope="other-demo", kind="owner_fact", key="赤陶测试暗号",
                    value="跨作用域值-000", source="合成测试陈述", now=51,
                )
                for idx in range(1, 28):
                    memory_ops.write_fact(
                        db, scope="demo", kind="owner_fact", key=f"杂项记录{idx:02d}",
                        value=f"杂项内容{idx:02d}", source="合成填充", now=100 + idx,
                    )

            for refused in (
                "不要查记忆",
                "别查我的记忆",
                "不用查个人记忆，按字面分析",
                "无需检索历史记忆",
                "do not check my memory",
            ):
                self.assertTrue(memory_ops.memory_lookup_suppressed(refused), refused)
                pkt = memory_tool.context_path(path, "demo", f"北极快艇-519204 {refused}", now=500)
                self.assertTrue(pkt.get("suppressed"))
                self.assertEqual(pkt["records"], [])
                self.assertEqual(pkt["core"]["entries"], [])

            for allowed in (
                "别联网、查记忆，赤陶测试暗号是什么",
                "不要联网，帮我查记忆",
                "别联网只查记忆",
                "不改设置、不留下长期记忆，我每天几点收到早报",
                "别凭记忆瞎猜，查一下本地记录",
                "我记不住了，查一下记忆",
            ):
                self.assertFalse(memory_ops.memory_lookup_suppressed(allowed), allowed)

            for creative in (
                "这个词组 北极快艇-519204 适合用作虚构游戏的关卡标题吗？",
                "帮我把我的关卡名 北极快艇-519204 翻译成英文",
                "北极快艇-519204 是什么意思？",
                "把 北极快艇-519204 润色成一个书名",
            ):
                self.assertEqual(memory_tool.context_path(path, "demo", creative, now=500)["records"], [], creative)

            self.assertEqual(
                [r["key"] for r in memory_tool.context_path(path, "demo", "别联网、查记忆，赤陶验收口令是什么", now=500)["records"]],
                ["赤陶测试暗号"],
            )
            self.assertEqual(
                [r["key"] for r in json.loads(json.dumps(memory_tool.execute_path(
                    path, "s" * 64, "demo", json.dumps({"action": "query", "query": "北极快艇-519204"}), now=500,
                )))["records"]],
                ["赤陶测试暗号"],
            )
            self.assertEqual(
                memory_tool.context_path(path, "demo", "我之前存过跨作用域值-000吗", now=500)["records"],
                [],
            )


if __name__ == "__main__":
    unittest.main()
