import json
import tempfile
import unittest
from pathlib import Path

from assistant_cli import owner_tools, schedule_tool
from assistant_cli.qq_chat import Conversation
from tests.test_schedules import SESSION, ts

ROOT = Path(__file__).resolve().parents[1]


class ScheduleIntegrationTests(unittest.TestCase):
    def test_owner_tools_and_chat_socket_route_schedule_tool(self):
        source = (ROOT / "assistant_cli/owner_tools.py").read_text(encoding="utf-8")
        self.assertIn('"schedule"', source)
        with tempfile.TemporaryDirectory() as tmp:
            schedule_db = Path(tmp) / "schedules.sqlite"
            conversation = Conversation("/bin/true", str(Path(tmp) / "public.sqlite"))
            conversation.schedule_db = schedule_db
            raw = json.dumps({"action": "create", "kind": "daily", "time": "08:30",
                              "instruction": "检查合成日程", "notify_scope": "none"})
            reply = json.loads(conversation.tool(SESSION, "schedule", raw))
            self.assertEqual(reply["status"], "ok", reply)
            self.assertEqual(reply["schedule"]["kind"], "daily")
            listed = json.loads(conversation.tool(SESSION, "schedule", '{"action":"list"}'))
            self.assertEqual(len(listed["schedules"]), 1)

    def test_schedule_systemd_shape_and_privacy_guards(self):
        service = (ROOT / "deploy/systemd/pa-owner-schedule.service").read_text(encoding="utf-8")
        timer = (ROOT / "deploy/systemd/pa-owner-schedule.timer").read_text(encoding="utf-8")
        self.assertIn("assistant_cli.schedule_runner", service)
        self.assertIn("--qq-notify", service)
        self.assertIn("MemoryMax=192M", service)
        self.assertIn("LoadCredential=owner:/var/lib/pa-qq/owner", service)
        self.assertIn("OnCalendar=*-*-* *:*:00", timer)
        self.assertIn("Unit=pa-owner-schedule.service", timer)
        runner = (ROOT / "assistant_cli/schedule_runner.py").read_text(encoding="utf-8")
        self.assertIn("self_message_guard", runner)
        self.assertIn("不要主动发送 QQ", runner)
        schedules = (ROOT / "assistant_cli/schedules.py").read_text(encoding="utf-8")
        self.assertIn("UNIQUE(schedule_id,revision,due_ts)", schedules)
        self.assertIn("MAX_RUNS_PER_SCHEDULE_HOUR", schedules)


if __name__ == "__main__":
    unittest.main()
