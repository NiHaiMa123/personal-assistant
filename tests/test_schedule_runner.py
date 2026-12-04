import json
import os
import socketserver
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from assistant_cli import schedule_runner, schedule_tool, schedules
from tests.test_schedules import SESSION, ts


class AgentHandler(socketserver.StreamRequestHandler):
    def handle(self):
        data = json.loads(self.rfile.readline(65536))
        self.server.packets.append(data)
        self.wfile.write(json.dumps({"reply": "schedule reply"}, ensure_ascii=False).encode() + b"\n")


class FakeAgent:
    def __init__(self, directory):
        self.path = str(Path(directory) / "agent.sock")
        self.server = socketserver.ThreadingUnixStreamServer(self.path, AgentHandler)
        self.server.packets = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def create_due(path, now, notify="none"):
    raw = json.dumps({"action": "create", "kind": "once", "run_at": "2026-12-04 08:30",
                      "instruction": "核对合成工作区", "notify_scope": notify,
                      "condition": {"source": "fixture"}}, ensure_ascii=False)
    return schedule_tool.execute_path(path, SESSION, raw, now=now)["schedule"]


class ScheduleRunnerTests(unittest.TestCase):
    def test_dry_run_previews_without_claiming_or_touching_agent(self):
        now = ts(2026, 12, 4, 8)
        due_time = ts(2026, 12, 4, 8, 31)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.sqlite"
            create_due(path, now)
            result = schedule_runner.run_once(path, str(Path(tmp) / "missing.sock"), now=due_time, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["due"], 1)
            self.assertEqual(result["claimed"], 0)
            with sqlite3.connect(path) as db:
                count = db.execute("SELECT count(*) FROM schedule_claim").fetchone()[0]
            self.assertEqual(count, 0)

    def test_runner_executes_owner_agent_turn_and_records_result(self):
        now = ts(2026, 12, 4, 8)
        due_time = ts(2026, 12, 4, 8, 31)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.sqlite"
            row = create_due(path, now)
            agent = FakeAgent(tmp)
            self.addCleanup(agent.close)
            result = schedule_runner.run_once(path, agent.path, now=due_time, timeout=5)
            self.assertEqual(result["done"], 1)
            self.assertEqual(result["unknown"], 0)
            self.assertEqual(len(agent.server.packets), 1)
            packet = agent.server.packets[0]
            self.assertEqual(packet["message_id"], f"schedule-{row['schedule_id']}-1-{ts(2026, 12, 4, 8, 30)}")
            self.assertTrue(packet["context"]["automation"]["self_message_guard"])
            self.assertEqual(packet["context"]["schedule"]["schedule_id"], row["schedule_id"])
            self.assertIn("不要主动发送 QQ", packet["text"])
            with sqlite3.connect(path) as db:
                db.row_factory = sqlite3.Row
                claim = db.execute("SELECT * FROM schedule_claim").fetchone()
                self.assertEqual(claim["state"], "done")
                self.assertEqual(claim["result"], "schedule reply")

    def test_owner_notification_uses_injected_sender_once(self):
        now = ts(2026, 12, 4, 8)
        due_time = ts(2026, 12, 4, 8, 31)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.sqlite"
            create_due(path, now, notify="owner-c2c")
            agent = FakeAgent(tmp)
            self.addCleanup(agent.close)
            sent = []
            result = schedule_runner.run_once(path, agent.path, now=due_time, timeout=5,
                                              sender=lambda body, claim: sent.append(body) or "receipt-1")
            self.assertEqual(result["done"], 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("预约任务结果", sent[0])
            with sqlite3.connect(path) as db:
                row = db.execute("SELECT state,receipt FROM schedule_notification").fetchone()
            self.assertEqual(tuple(row), ("sent", "receipt-1"))

    def test_no_scope_means_no_notification_row(self):
        now = ts(2026, 12, 4, 8)
        due_time = ts(2026, 12, 4, 8, 31)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.sqlite"
            create_due(path, now, notify="none")
            agent = FakeAgent(tmp)
            self.addCleanup(agent.close)
            schedule_runner.run_once(path, agent.path, now=due_time, timeout=5,
                                     sender=lambda body, claim: "unexpected")
            with sqlite3.connect(path) as db:
                count = db.execute("SELECT count(*) FROM schedule_notification").fetchone()[0]
            self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
