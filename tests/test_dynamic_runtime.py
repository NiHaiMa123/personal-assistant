from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant_cli import agent_runtime, memory_ops, memory_tool, owner_context


class DynamicRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.session = "c" * 64

    def tearDown(self):
        self.tmp.cleanup()

    def test_heartbeat_extends_on_activity_and_times_out_when_idle(self):
        rt = agent_runtime.Runtime(self.root / "state", self.root / "ledger.sqlite")
        try:
            ns = rt.native(self.session, "exec")
            ns.in_flight = 1
            ns.last_activity = time.monotonic()
            entry = {"cancelled": False, "paused": False, "pause_extension": 0}

            def poker():
                for _ in range(4):
                    time.sleep(0.1)
                    with ns.lock:
                        ns.last_activity = time.monotonic()
                with ns.lock:
                    ns.in_flight = 0
                    ns.cond.notify_all()

            t = threading.Thread(target=poker, daemon=True)
            t.start()
            ok = ns.wait_chain(entry, time.monotonic() + 0.25, idle_timeout=0.25, max_deadline=time.monotonic() + 2.0)
            t.join(timeout=2)
            self.assertTrue(ok)

            ns.in_flight = 1
            ns.last_activity = time.monotonic()
            stalled = ns.wait_chain(entry, time.monotonic() + 0.15, idle_timeout=0.15, max_deadline=time.monotonic() + 2.0)
            self.assertFalse(stalled)
        finally:
            rt.close()

    def test_compaction_and_lightweight_workspace_index(self):
        rt = agent_runtime.Runtime(self.root / "state", self.root / "ledger.sqlite")
        try:
            ws = rt.workspace(self.session)
            (ws / "notes").mkdir(exist_ok=True)
            (ws / "notes" / "todo.md").write_text("# 长期事项\n每周总结", encoding="utf-8")
            (ws / "top.txt").write_text("hi", encoding="utf-8")
            (ws / "deep").mkdir(exist_ok=True)
            (ws / "deep" / "nested.txt").write_text("hidden-deep", encoding="utf-8")

            with closing(rt.db()) as db, db:
                db.execute("INSERT INTO turn(session,message,context,state,answer,created,message_id) VALUES(?,?,?,?,?,?,?)",
                           (self.session, "普通问题", "{}", "done", "普通回答", 100, "m1"))
                db.execute("INSERT INTO turn(session,message,context,state,answer,created,message_id) VALUES(?,?,?,?,?,?,?)",
                           (self.session, "保密暗号42", "{}", "done", "记住暗号42", 101, "m2"))

            rt.save_native(self.session, "exec", "nat-1", primed=True)
            res = rt.compact_session(self.session, ws, exclusions={"source_message_ids": ["m2"], "fragments": []})
            self.assertEqual(res["status"], "compacted")
            handoff = (ws / "notes" / "session-handoff.md").read_text(encoding="utf-8")
            self.assertIn("普通问题", handoff)
            self.assertNotIn("暗号42", handoff)
            row = rt.native_row(self.session, "exec")
            self.assertEqual(row["invalidated"], 1)
            self.assertEqual(row["est_tokens"], 0)

            ns = rt.native(self.session, "exec")
            blocks = rt.build_blocks({"id": 99, "session": self.session, "message": "继续", "context": "{}"}, {}, ws, ns, 1)
            prompt = blocks[-1]["text"]
            self.assertIn("notes/todo.md", prompt)
            self.assertIn("notes/session-handoff.md", prompt)
            self.assertIn("deep/", prompt)
            self.assertNotIn("nested.txt", prompt)
        finally:
            rt.close()

    def test_memory_pagination_and_policy_budget(self):
        mem = self.root / "mem.sqlite"
        with closing(sqlite3.connect(mem)) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS memory(
                id INTEGER PRIMARY KEY, scope TEXT, kind TEXT, key TEXT, value TEXT,
                source TEXT, since INTEGER, superseded INTEGER, expires INTEGER)""")
            memory_ops.ensure(db)
            for i in range(5):
                memory_ops.write_fact(db, scope="owner", kind="fact", key=f"项目{i}",
                                      value=f"说明内容{i}" * 10, source="本人陈述", now=1000 + i * 10)
        page1 = memory_tool.execute_path(mem, self.session, "owner",
                                         json.dumps({"action": "query", "query": "", "limit": 2, "offset": 0}), now=2000)
        page2 = memory_tool.execute_path(mem, self.session, "owner",
                                         json.dumps({"action": "query", "query": "", "limit": 2, "offset": 2}), now=2000)
        ranged = memory_tool.execute_path(mem, self.session, "owner",
                                          json.dumps({"action": "query", "query": "", "since": 1020, "until": 1030, "limit": 10}), now=2000)
        self.assertEqual(len(page1["records"]), 2)
        self.assertEqual(len(page2["records"]), 2)
        self.assertNotEqual(page1["records"][0]["id"], page2["records"][0]["id"])
        self.assertEqual(len(ranged["records"]), 2)

        pol_path = self.root / "policy.json"
        pol_path.write_text(json.dumps({"memory_budget_bytes": 512}), encoding="utf-8")
        old_pol = os.environ.get("PA_POLICY_PATH")
        os.environ["PA_POLICY_PATH"] = str(pol_path)
        try:
            pkt = owner_context.core_memory_packet(mem, "owner", now=2000)
            self.assertLessEqual(pkt["bytes"], 512)
        finally:
            if old_pol is None:
                os.environ.pop("PA_POLICY_PATH", None)
            else:
                os.environ["PA_POLICY_PATH"] = old_pol


if __name__ == "__main__":
    unittest.main()
