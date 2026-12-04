from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant_cli import (
    agent_runtime,
    memory_ops,
    outbound_bus,
    qq_delivery,
    reminder_delivery,
    schedule_runner,
    schedule_tool,
    schedules,
    tasks,
)
from deploy import qq_digest, qq_follow_send


class FakeGateway:
    def __init__(self, states):
        self.states = list(states)
        self.recover_calls = 0

    def status(self):
        return self.states[0] if len(self.states) == 1 else self.states.pop(0)

    def recover(self):
        self.recover_calls += 1
        return self.states[0] == "active"


class OutboundBusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.session = "a" * 64

    def tearDown(self):
        self.tmp.cleanup()

    def test_text_and_file_enqueue_idempotency_and_recovery(self):
        ledger = self.root / "ledger.sqlite"
        with closing(outbound_bus.connect(ledger)) as db:
            first = outbound_bus.enqueue_text(
                db,
                kind="schedule",
                source_task_id="sched-1",
                dedupe_key="sched-1-100",
                body="预约结果好了",
                session=self.session,
                now=100,
            )
            self.assertEqual(first["status"], "registered")
            dup = outbound_bus.enqueue_text(
                db,
                kind="schedule",
                source_task_id="sched-1",
                dedupe_key="sched-1-100",
                body="预约结果好了",
                session=self.session,
                now=101,
            )
            self.assertEqual(dup["id"], first["id"])
            self.assertEqual(dup["status"], "pending")

            # Simulate interrupted sending and uploading rows
            f_row = outbound_bus.enqueue_file(
                db,
                kind="file",
                source_task_id="task-2",
                dedupe_key="file-2",
                filename="note.txt",
                payload=b"hello",
                session=self.session,
                now=102,
            )
            with db:
                db.execute("UPDATE outbound_message SET state='sending' WHERE id=?", (first["id"],))
                db.execute("UPDATE outbound_message SET state='uploading' WHERE id=?", (f_row["id"],))
            rec = outbound_bus.recover_interrupted(db, 105)
            self.assertEqual(rec["unknown"], 1)
            self.assertEqual(rec["released"], 1)
            self.assertEqual(outbound_bus.get(db, first["id"])["state"], "unknown")
            self.assertEqual(outbound_bus.get(db, f_row["id"])["state"], "claimed")

            # Unknown never retried automatically
            self.assertEqual(outbound_bus.claim_pending(db, 110, limit=5)[0]["id"], f_row["id"])

    def test_critical_gateway_recovery_and_warning_suffix(self):
        ledger = self.root / "ledger.sqlite"
        sent = []
        gw_down = FakeGateway(["inactive", "inactive"])
        with closing(outbound_bus.connect(ledger)) as db:
            res = outbound_bus.deliver_text(
                db,
                sender=lambda row, phase, ref: (sent.append(row["body"]), "msg-1")[1],
                gateway=gw_down,
                now=200,
                kind="alert",
                source_task_id="alert-1",
                dedupe_key="alert-1",
                body="任务告警",
                session=self.session,
                critical=True,
            )
            self.assertEqual(res["status"], "accepted")
            self.assertEqual(gw_down.recover_calls, 1)
            self.assertIn("当前接收网关离线", sent[0])

        gw_recovered = FakeGateway(["inactive", "active"])
        sent.clear()
        with closing(outbound_bus.connect(ledger)) as db:
            res2 = outbound_bus.deliver_text(
                db,
                sender=lambda row, phase, ref: (sent.append(row["body"]), "msg-2")[1],
                gateway=gw_recovered,
                now=210,
                kind="alert",
                source_task_id="alert-2",
                dedupe_key="alert-2",
                body="恢复告警",
                session=self.session,
                critical=True,
            )
            self.assertEqual(res2["status"], "accepted")
            self.assertEqual(gw_recovered.recover_calls, 1)
            self.assertNotIn("当前接收网关离线", sent[0])

    def test_runtime_outbound_writeback_redacts_forgotten_fragments(self):
        rt = agent_runtime.Runtime(self.root / "state", self.root / "ledger.sqlite")
        try:
            mem_db = self.root / "assistant.sqlite"
            with closing(sqlite3.connect(mem_db)) as db:
                db.row_factory = sqlite3.Row
                db.execute("""CREATE TABLE IF NOT EXISTS memory(
                    id INTEGER PRIMARY KEY, scope TEXT, kind TEXT, key TEXT, value TEXT,
                    source TEXT, since INTEGER, superseded INTEGER, expires INTEGER)""")
                memory_ops.ensure(db)
                memory_ops.write_fact(db, scope="personal-assistant", kind="fact", key="暗号",
                                      value="秘语9981", source="本人陈述", now=100)
                memory_ops.forget(db, scope="personal-assistant", now=120, fragment="秘语9981")

            from assistant_cli import memory_tool
            exclusions = memory_tool.history_exclusions_path(mem_db, "personal-assistant")

            r1 = rt.record_outbound(self.session, {
                "outbound_id": "a" * 32,
                "kind": "schedule",
                "source_task_id": "sched-9",
                "session": self.session,
                "summary": "正常推送摘要",
                "body": "明早九点提醒",
                "accepted_at": 130,
                "exclusions": exclusions,
            })
            self.assertEqual(r1["status"], "recorded")
            dup = rt.record_outbound(self.session, {
                "outbound_id": "a" * 32,
                "kind": "schedule",
                "source_task_id": "sched-9",
                "session": self.session,
                "summary": "正常推送摘要",
                "body": "明早九点提醒",
                "accepted_at": 130,
                "exclusions": exclusions,
            })
            self.assertEqual(dup["status"], "duplicate")

            r2 = rt.record_outbound(self.session, {
                "outbound_id": "b" * 32,
                "kind": "reminder",
                "source_task_id": "task-1",
                "session": self.session,
                "summary": "关于 秘语9981",
                "body": "请记住 秘语9981",
                "accepted_at": 135,
                "exclusions": exclusions,
            })
            self.assertEqual(r2["status"], "redacted")

            with closing(rt.db()) as db:
                notes = [r["note"] for r in db.execute("SELECT note FROM session_note WHERE session=?", (self.session,)).fetchall()]
            self.assertTrue(any("正常推送摘要" in n for n in notes))
            self.assertFalse(any("秘语9981" in n for n in notes))
        finally:
            rt.close()

    def test_qq_delivery_serve_processes_outbound_bus_once(self):
        ledger = self.root / "ledger.sqlite"
        with closing(outbound_bus.connect(ledger)) as db:
            row = outbound_bus.enqueue_text(
                db, kind="notice", source_task_id="n1", dedupe_key="n1",
                body="测试通知", session=self.session, now=300)
        sent = []
        counts = qq_delivery.serve(
            ledger, lambda: {"app_id": "x", "client_secret": "y"}, lambda: "owner_test_123456",
            sender=lambda r, phase, ref: (sent.append((r["id"], r["body"])), "rcpt-99")[1],
            once=True,
        )
        self.assertEqual(counts["outbound_accepted"], 1)
        self.assertEqual(sent[0][0], row["id"])

    def test_producer_writeback_hooks(self):
        # 1. reminder_delivery
        tdb = sqlite3.connect(":memory:")
        tdb.row_factory = sqlite3.Row
        tasks.init(tdb)
        tasks.set_task(tdb, task_id="t1", title="写周报", due=1000, opens=900, closes=1000, evidence="confirmed", source="test", now=900, expected=0)
        wb_calls = []
        rc = reminder_delivery.deliver_due(
            tdb, 950,
            lambda body, task: "rcpt-r1",
            writeback=lambda task, receipt, body: wb_calls.append((task["task_id"], receipt)) or True,
            gateway=FakeGateway(["active"]),
        )
        self.assertEqual(rc["accepted"], 1)
        self.assertEqual(rc["writebacks"], 1)

        # 2. qq_follow_send
        f_wb = []
        fc = qq_follow_send.deliver_once(
            call=lambda payload: json.dumps(
                {"items": [{"token": "tok1", "topic": "codex", "text": "v1.2"}]}
                if payload["action"] == "claim" else {"status": "accepted"}
            ),
            sender=lambda body: "rcpt-f1",
            writeback=lambda items, receipt, body: f_wb.append(receipt),
            gateway=FakeGateway(["active"]),
        )
        self.assertEqual(fc["accepted"], 1)
        self.assertEqual(f_wb, ["rcpt-f1"])

        # 3. qq_digest
        ddb = sqlite3.connect(":memory:")
        d_wb = []
        res = qq_digest.dispatch(
            ddb, datetime(2026, 12, 4, 8, 30, tzinfo=qq_digest.ZONE),
            "2026-12-04 AI 早报\n测试正文", lambda body: "rcpt-d1",
            writeback=lambda day, body, receipt: d_wb.append((day, receipt)),
        )
        self.assertEqual(res, "accepted")
        self.assertEqual(d_wb, [("2026-12-04", "rcpt-d1")])

        # 4. schedule_runner with ledger_path
        sdb = self.root / "schedules.sqlite"
        due_ts = int(datetime(2026, 12, 4, 8, 30, tzinfo=qq_digest.ZONE).timestamp())
        schedule_tool.execute_path(
            sdb, self.session,
            json.dumps({"action": "create", "kind": "once", "run_at": "2026-12-04 08:30",
                        "instruction": "检查进度", "notify_scope": "owner-c2c"}, ensure_ascii=False),
            now=due_ts - 600,
        )
        with closing(schedules.connect(sdb)) as db:
            claims, _ = schedules.claim_due(db, due_ts)
            self.assertEqual(len(claims), 1)
            claim = claims[0]

        # Stub exchange in schedule_runner temporarily
        orig_exchange = schedule_runner.exchange
        schedule_runner.exchange = lambda endpoint, packet, timeout=60: "调度已完成"
        try:
            ledger = self.root / "sched_ledger.sqlite"
            with closing(schedules.connect(sdb)) as db:
                out = schedule_runner.execute_claim(
                    db, claim, "/tmp/unused.sock",
                    sender=lambda body, c: "rcpt-s1",
                    ledger_path=ledger,
                    gateway=FakeGateway(["active"]),
                )
            self.assertEqual(out, "done")
            with closing(outbound_bus.connect(ledger)) as ldb:
                row = ldb.execute("SELECT state,receipt FROM outbound_message").fetchone()
                self.assertEqual(tuple(row), ("accepted", "rcpt-s1"))
        finally:
            schedule_runner.exchange = orig_exchange


if __name__ == "__main__":
    unittest.main()
