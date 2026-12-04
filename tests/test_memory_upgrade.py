import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from assistant_cli.__main__ import connect
from assistant_cli import memory_ops, memory_tool, qq_chat
from assistant_cli.agent_runtime import Runtime
from assistant_cli.memory_extractor import CliMemoryExtractor, parse_json_object
from assistant_cli.owner_context import core_memory_packet


class CoreMemoryPacketTests(unittest.TestCase):
    def test_packet_contains_active_baseline_and_exception_but_never_forgotten_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "memory.sqlite"
            with connect(path) as db:
                memory_ops.write_fact(db, scope="demo", kind="preference", key="写作时间", value="通常周三上午写东西",
                                      source="本人陈述", now=100, source_message_id="m1")
                memory_ops.write_fact(db, scope="demo", kind="preference", key="整理阳台时间", value="本周例外：周四下午",
                                      source="本人陈述", now=110, valid_from=150, valid_to=300, role="exception",
                                      source_message_id="m2")
                memory_ops.write_fact(db, scope="demo", kind="owner_fact", key="秘密暗号", value="蓝伞",
                                      source="本人陈述", now=120, source_message_id="m3")
                memory_ops.forget(db, scope="demo", now=130, source_message_id="m3")
            packet = core_memory_packet(path, "demo", now=200)
            values = {row["key"]: row["value"] for row in packet["entries"]}
            self.assertEqual(values["写作时间"], "通常周三上午写东西")
            self.assertEqual(values["整理阳台时间"], "本周例外：周四下午")
            self.assertNotIn("秘密暗号", values)
            self.assertLessEqual(packet["bytes"], 2200)


class HistoryRecallTests(unittest.TestCase):
    def runtime(self, root):
        rt = Runtime(root / "agent-state")
        self.addCleanup(rt.close)
        return rt

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = "a" * 64

    def insert_turn(self, runtime, ident, message, answer, created, mid=None):
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            db.execute("INSERT INTO turn(id,session,message,context,state,answer,created,message_id) VALUES(?,?,?,?,?,?,?,?)",
                       (ident, self.session, message, "{}", "done", answer, created, mid))
            db.commit()

    def test_archive_keeps_500_done_turns_and_fts_recalls_original_snippet(self):
        runtime = self.runtime(self.root)
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_schema WHERE name='turn_fts'").fetchone())
            for ident in range(1, 506):
                db.execute("INSERT INTO turn(session,message,context,state,answer,created) VALUES(?,?,?,?,?,?)",
                           (self.session, f"普通问题{ident}", "{}", "done", f"普通回答{ident}", 1000 + ident))
            db.execute("INSERT INTO turn(id,session,message,context,state,answer,created,message_id) VALUES(600,?,?,?,?,?,?,?)",
                       (self.session, "上周我们聊过周三上午写作安排", "{}", "done", "当时说避开周三上午", 2000, "m-history"))
            db.commit()
        result = runtime.search_history(self.session, {"query": "写作安排", "limit": 3, "exclusions": {}})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["turns"][0]["message"], "上周我们聊过周三上午写作安排")
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            row = {"message": " finishing", "context": "{}", "state": "done", "answer": "done", "id": 999, "session": self.session}
            runtime.finish_turn(row, "done")
            count = db.execute("SELECT count(*) FROM turn WHERE session=? AND state='done'", (self.session,)).fetchone()[0]
        self.assertLessEqual(count, 501)  # includes the finishing row; archive is bounded at about 500 per session

    def test_forget_source_and_fragment_filters_apply_to_history(self):
        runtime = self.runtime(self.root)
        self.insert_turn(runtime, 1, "请记住暗号蓝伞7391", "已记住", 1000, "m-secret")
        self.insert_turn(runtime, 2, "之后聊写作", "写作回复", 1100, "m-writing")
        exclusions = {"source_message_ids": [{"message_id": "m-secret", "before": 1200}],
                      "fragments": [{"text": "写作回复", "before": 1200}]}
        result = runtime.search_history(self.session, {"query": "", "limit": 10, "exclusions": exclusions})
        self.assertEqual(result["turns"], [])
        self.assertTrue(result["forget_filtered"])

    def test_owner_tool_history_forwards_fresh_memory_forget_exclusions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            memory = root / "memory.sqlite"
            with connect(memory) as db:
                memory_ops.write_fact(db, scope="demo", kind="owner_fact", key="暗号", value="蓝伞",
                                      source="本人陈述", now=1, source_message_id="m-secret")
                memory_ops.forget(db, scope="demo", now=2, source_message_id="m-secret")
            chat = qq_chat.Conversation("/unused", root / "public.sqlite")
            chat.memory_db = memory; chat.owner_scope = "demo"; chat.agent_socket = "agent"
            calls = []
            def fake_exchange(endpoint, data, timeout=55):
                calls.append(data)
                return {"status": "ok", "turns": []}
            with patch("assistant_cli.qq_chat.exchange", fake_exchange):
                answer = json.loads(chat.tool("b" * 64, "history", '{"query":"蓝伞","limit":2}'))
            self.assertEqual(answer["status"], "ok")
            hist = calls[0]["history"]
            self.assertEqual(hist["exclusions"]["source_message_ids"][0]["message_id"], "m-secret")


class WorkingNotesAndCoreInjectionTests(unittest.TestCase):
    def test_notes_are_prioritized_and_core_memory_is_separate_from_per_turn_context(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runtime = Runtime(root / "agent-state")
            self.addCleanup(runtime.close)
            session = "c" * 64
            workspace = runtime.workspace(session)
            (workspace / "notes" / "research.md").write_text("# 调研结论\n持续事项：核对了官方来源。", encoding="utf-8")
            (workspace / "scratch.bin").write_bytes(b"x")
            runtime.save_native(session, "exec", "native-1", primed=False)
            row = {"id": 1, "session": session, "message": "继续", "context": "{}"}
            ctx = {"memory": {"revision": 7, "core": {"available": True, "entries": [
                {"kind": "preference", "key": "写作时间", "value": "通常周三上午写东西", "role": "baseline"}]}}}
            native = SimpleNamespace(primed=False, native_id="native-1", client=None)
            blocks = runtime.build_blocks(row, ctx, workspace, native, 1)
            text = blocks[-1]["text"]
            self.assertIn("核心记忆摘要", text)
            self.assertIn("notes/research.md", text)
            self.assertIn("持续事项", text)
            self.assertLess(text.index("notes/research.md"), text.index("scratch.bin"))
            self.assertNotIn('"core"', text.split("本轮观测与已有出处：", 1)[-1])
            stored = runtime.native_row(session, "exec")
            self.assertEqual(stored["memory_revision"], 7)


class SemanticExtractorTests(unittest.TestCase):
    def test_cli_extractor_validates_schema_and_writes_idempotent_traceable_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fake = root / "fake-extractor"
            output = {"writes": [{"kind": "preference", "key": "写作时间", "value": "通常周三上午写东西",
                                  "role": "baseline", "assertion": "owner_statement"}]}
            fake.write_text("#!/usr/bin/python3\nimport sys\nprint(%r)\n" % json.dumps(output, ensure_ascii=False))
            fake.chmod(0o755)
            path = root / "memory.sqlite"
            with connect(path) as db:
                memory_ops.record_event(db, scope="demo", message_id="m1", session="s" * 64,
                                        content="我通常周三上午写东西", attachments=[], now=100)
                result = memory_ops.extract_one(db, scope="demo", worker="test", now=110,
                                                extractor=CliMemoryExtractor(fake))
                self.assertEqual(result["status"], "done")
                row = db.execute("SELECT * FROM memory WHERE key='写作时间'").fetchone()
                self.assertEqual(row["source"], "后台异步整理")
                self.assertEqual(row["source_message_id"], "m1")
                self.assertEqual(row["assertion"], "owner_statement")
                self.assertIsNotNone(row["operation_key"])
                replay = memory_ops.complete_event(db, scope="demo", event_id=1, token="bad",
                                                   expected_forget_version=0, writes=[], now=111)
                self.assertEqual(replay, "lost_claim")

    def test_invalid_cli_output_falls_back_to_deterministic_infer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bad = root / "bad-extractor"
            bad.write_text("#!/usr/bin/python3\nprint('not json')\n")
            bad.chmod(0o755)
            with connect(root / "memory.sqlite") as db:
                memory_ops.record_event(db, scope="demo", message_id="m2", session="s" * 64,
                                        content="我通常周三上午写东西", attachments=[], now=100)
                result = memory_ops.extract_one(db, scope="demo", worker="test", now=110,
                                                extractor=CliMemoryExtractor(bad))
                self.assertEqual(result["status"], "done")
                rows = memory_ops.search(db, scope="demo", query="写作", now=200)
                self.assertEqual(rows[0]["key"], "写作时间")
            with self.assertRaises(ValueError):
                parse_json_object("no object")


if __name__ == "__main__":
    unittest.main()
