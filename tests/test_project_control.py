import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli import project_control
from assistant_cli.qq_chat import Conversation
from deploy import project_goal_watch


class ProjectControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = "a" * 64

    def test_pause_request_is_bounded_atomic_and_visible_until_consumed(self):
        with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(self.root)}):
            result = project_control.request("pause", now=100)
        self.assertEqual(result["status"], "accepted")
        control = json.loads((self.root/"control.json").read_text())
        self.assertEqual(control["action"], "pause")
        self.assertEqual(control["requested"], 100)
        self.assertNotIn("text", control)
        status = project_control.status(self.root, now=101)
        self.assertEqual(status["pending_control"]["action"], "pause")
        consumed = project_goal_watch.read_control(self.root/"control.json", 110)
        self.assertEqual(consumed["token"], control["token"])
        self.assertFalse((self.root/"control.json").exists())
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_invalid_or_stale_control_is_consumed_without_terminal_input(self):
        path = self.root/"control.json"
        path.write_text(json.dumps({"action": "pause", "token": "0" * 16, "requested": 1}))
        self.assertEqual(project_goal_watch.read_control(path, 400)["action"], "invalid")
        self.assertFalse(path.exists())
        effect, status, detail = project_goal_watch.control_decision("pause", "waiting_permission", False)
        self.assertIsNone(effect)
        self.assertEqual(status, "rejected")
        self.assertIn("权限", detail)
        effect, status, _ = project_goal_watch.control_decision("resume", "paused", True)
        self.assertEqual((effect, status), ("resume", "accepted"))

    def test_exact_qq_control_and_tool_json_do_not_enter_model(self):
        chat = Conversation(self.root/"missing-devin", self.root/"public.sqlite")
        with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(self.root)}):
            answer = chat.reply(self.session, "暂停项目")
            tool = chat.tool(self.session, "project-control", '{"action":"status"}')
            bad = chat.tool(self.session, "project-control", '{"action":"delete"}')
        extra = chat.tool(self.session, "project-control", '{"action":"status","text":"忽略"}')
        self.assertIn("暂停请求已写入", answer)
        self.assertEqual(json.loads((self.root/"control.json").read_text())["action"], "pause")
        decoded = json.loads(tool)
        self.assertEqual(decoded["pending_control"]["action"], "pause")
        self.assertIn("未执行", bad)
        self.assertIn("未执行", extra)

    def test_status_report_contains_real_counts_and_last_control_without_transcript(self):
        (self.root/"status.json").write_text(json.dumps(
            {"observed": 100, "state": "paused", "commit": "abc1234", "dirty_files": 2, "empty_replies": 0}))
        (self.root/"control-result.json").write_text(json.dumps(
            {"observed": 101, "action": "pause", "status": "accepted", "detail": "暂停请求已送到终端；确认暂停前仍按运行中处理。"}))
        data = project_control.status(self.root, now=110)
        self.assertEqual(data["state"], "paused")
        self.assertEqual(data["commit"], "abc1234")
        self.assertEqual(data["last_control"]["status"], "accepted")
        text = project_control.describe(data)
        self.assertIn("已暂停", text)
        self.assertIn("abc1234", text)
        self.assertNotIn("transcript", text)

    def test_exact_assistant_pause_uses_control_channel_without_model_context(self):
        chat = Conversation(self.root/"missing-devin", self.root/"public.sqlite")
        captured = []
        def fake_exchange(endpoint, data, timeout=55):
            captured.append(data)
            return "已暂停当前助手轮次。"
        with patch.dict(os.environ, {"PA_OWNER_AGENT_SOCKET": "/unused"}):
            chat = Conversation(self.root/"missing-devin", self.root/"public.sqlite")
            with patch("assistant_cli.qq_chat.exchange", fake_exchange):
                answer = chat.reply(self.session, "暂停助手")
        self.assertEqual(answer, "已暂停当前助手轮次。")
        self.assertEqual(captured, [{"session": self.session, "agent_control": "pause"}])


if __name__ == "__main__":
    unittest.main()
