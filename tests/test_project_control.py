import json
import os
from pathlib import Path
import tempfile
import time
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

    def publish_binding(self, observed=None):
        observed = int(time.time()) if observed is None else observed
        binding = {"job_id": "a" * 32, "namespace": "pa-goal-checkpoint/v1", "session_id": "s" * 64,
                   "spec_sha256": "b" * 64, "created": 1}
        (self.root/"status.json").write_text(json.dumps(
            {"observed": observed, "state": "running", "checkpoint_state": "running",
             "checkpoint_job": dict(binding, state="running")}), encoding="utf-8")

    def test_pause_request_is_bounded_atomic_and_visible_until_consumed(self):
        self.publish_binding(100)
        with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(self.root)}):
            result = project_control.request("pause", now=100)
        self.assertEqual(result["status"], "accepted")
        control = json.loads(next((self.root/"control-inbox").glob("*.json")).read_text())
        self.assertEqual(control["action"], "pause")
        self.assertEqual(control["requested"], 100)
        self.assertNotIn("text", control)
        status = project_control.status(self.root, now=101)
        self.assertEqual(status["pending_control"]["action"], "pause")
        request_path = next((self.root/"control-inbox").glob("*.json"))
        claim = project_control.claim_request(request_path, self.root)
        self.assertIsNotNone(claim)
        self.assertFalse(request_path.exists())
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_invalid_or_stale_control_is_consumed_without_terminal_input(self):
        path = self.root/"control.json"
        path.write_text(json.dumps({"action": "pause", "token": "0" * 16, "requested": 1}))
        self.assertEqual(project_goal_watch.read_control(path, 400)["action"], "invalid")
        self.assertFalse(path.exists())
        effect, status, detail = project_goal_watch.control_decision("pause", "waiting_permission", False)
        self.assertIsNone(effect)
        self.assertEqual(status, "rejected")
        self.assertIn("opt-in", detail)
        effect, status, _ = project_goal_watch.control_decision("resume", "paused", True)
        self.assertEqual((effect, status), (None, "rejected"))

    def test_project_control_mutation_requires_exact_gateway_command(self):
        captured = []
        def fake_exchange(endpoint, data, timeout=55):
            captured.append(data)
            return "主脑收到"
        self.publish_binding()
        with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(self.root), "PA_OWNER_AGENT_SOCKET": "/unused"}):
            chat = Conversation(self.root/"missing-devin", self.root/"public.sqlite")
            with patch("assistant_cli.qq_chat.exchange", fake_exchange):
                answer = chat.reply(self.session, "暂停项目", message_id="m-project")
            self.assertEqual(answer, "主脑收到")
            self.assertEqual(captured[0]["text"], "暂停项目")
            self.assertNotIn("agent_control", captured[0])
            self.assertFalse(list((self.root/"control-inbox").glob("*.json")))
            via_tool = json.loads(chat.tool(self.session, "project-control", '{"action":"pause"}'))
            self.assertEqual(via_tool["status"], "accepted")
            self.assertTrue(list((self.root/"control-inbox").glob("*.json")))
            accepted = chat.reply(self.session, "暂停后台任务", message_id="m-direct")
            self.assertIn("暂停请求已写入", accepted)

            tool = chat.tool(self.session, "project-control", '{"action":"status"}')
            bad = chat.tool(self.session, "project-control", '{"action":"delete"}')
        extra = chat.tool(self.session, "project-control", '{"action":"status","text":"忽略"}')
        self.assertEqual(json.loads(next((self.root/"control-inbox").glob("*.json")).read_text())["action"], "pause")
        decoded = json.loads(tool)
        self.assertEqual(decoded["pending_control"]["action"], "pause")
        self.assertIn("未执行", bad)
        self.assertIn("未执行", extra)

    def test_status_report_contains_real_counts_and_last_control_without_transcript(self):
        (self.root/"status.json").write_text(json.dumps(
            {"observed": 100, "state": "running", "commit": "abc1234", "dirty_files": 2, "empty_replies": 0, "checkpoint_state": "waiting_to_pause"}))
        (self.root/"control-result.json").write_text(json.dumps(
            {"observed": 101, "action": "pause", "status": "accepted", "detail": "暂停请求已送到终端；确认暂停前仍按运行中处理。"}))
        data = project_control.status(self.root, now=110)
        self.assertEqual(data["state"], "running")
        self.assertEqual(data["commit"], "abc1234")
        self.assertEqual(data["last_control"]["status"], "accepted")
        text = project_control.describe(data)
        self.assertIn("正在等待当前不可分割步骤完成后暂停", text)
        self.assertIn("abc1234", text)
        self.assertNotIn("transcript", text)


    def valid_control(self, sequence=1000000000000000, token="1" * 16, requested=390):
        return {"action": "pause", "token": token, "requested": requested, "sequence": sequence,
                "binding": {"job_id": "a" * 32, "namespace": "pa-goal-checkpoint/v1", "session_id": "s" * 64,
                            "spec_sha256": "b" * 64, "created": 1}}

    def test_malformed_sequence_expired_and_oversize_controls_are_quarantined_and_bounded(self):
        inbox = self.root/"control-inbox"
        inbox.mkdir()
        base_seq = 1000000000000000
        token = "1" * 16
        good_name = f"{base_seq}-{token}.json"
        (inbox/good_name).write_text("{not-json", encoding="utf-8")
        duplicate_key = json.dumps(self.valid_control(sequence=base_seq + 4, token="6" * 16), separators=(",", ":"))
        duplicate_key = duplicate_key.replace('"action":"pause"', '"action":"resume","action":"pause"', 1)
        (inbox/f"{base_seq + 4}-{'6' * 16}.json").write_text(duplicate_key, encoding="utf-8")
        mismatch = self.valid_control(sequence=base_seq, token="2" * 16)
        (inbox/f"{base_seq + 1}-{'2' * 16}.json").write_text(json.dumps(mismatch), encoding="utf-8")
        expired = self.valid_control(sequence=base_seq + 2, token="3" * 16, requested=1)
        (inbox/f"{base_seq + 2}-{'3' * 16}.json").write_text(json.dumps(expired), encoding="utf-8")
        oversize = json.dumps(self.valid_control(sequence=base_seq + 3, token="4" * 16)) + " " * 3000
        (inbox/f"{base_seq + 3}-{'4' * 16}.json").write_text(oversize, encoding="utf-8")
        (inbox/"not-a-control").write_text(json.dumps(self.valid_control()), encoding="utf-8")

        self.assertEqual(project_control.pending_requests(self.root, now=400), [])
        self.assertEqual(len(list(inbox.iterdir())), 0)
        invalid = self.root/"control-invalid"
        self.assertEqual(len(list(invalid.iterdir())), 6)
        for index in range(40):
            name = f"{base_seq + 10 + index}-{'5' * 16}.json"
            (inbox/name).write_text("{bad", encoding="utf-8")
        project_control.pending_requests(self.root, now=400)
        self.assertLessEqual(len(list(invalid.iterdir())), project_control.INVALID_KEEP)


    def test_atomic_tmp_file_is_not_quarantined_as_malformed_input(self):
        inbox = self.root/"control-inbox"
        inbox.mkdir()
        tmp = inbox/"1000000000000000-1111111111111111.json.abcdef.tmp"
        tmp.write_text("{partial", encoding="utf-8")
        now = int(time.time())
        self.assertEqual(project_control.pending_requests(self.root, now=now), [])
        self.assertTrue(tmp.exists())
        os.utime(tmp, (0, 0))
        self.assertEqual(project_control.pending_requests(self.root, now=now), [])
        self.assertFalse(tmp.exists())
        self.assertFalse((self.root/"control-invalid").exists())

    def test_stale_watcher_status_cannot_bind_and_user_reply_hides_session(self):
        self.publish_binding(100)
        result = project_control.request("pause", self.root, now=131)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse((self.root/"control-inbox").exists())
        self.assertNotIn("s" * 64, json.dumps(result, ensure_ascii=False))
        self.assertNotIn("s" * 64, project_control.describe(result))

    def test_user_visible_status_never_exports_checkpoint_session_binding(self):
        self.publish_binding(100)
        made = project_control.request("pause", self.root, now=100)
        self.assertEqual(made["status"], "accepted")
        visible = project_control.status(self.root, now=101)
        encoded = json.dumps(visible, ensure_ascii=False) + project_control.describe(visible)
        self.assertNotIn("checkpoint_job", encoded)
        self.assertNotIn("s" * 64, encoded)

    def test_exact_controls_are_separate_from_natural_language(self):
        captured = []
        def fake_exchange(endpoint, data, timeout=55):
            captured.append(data)
            return "控制入口答复" if "agent_control" in data else "主脑收到"
        with patch.dict(os.environ, {"PA_OWNER_AGENT_SOCKET": "/unused"}):
            chat = Conversation(self.root/"missing-devin", self.root/"public.sqlite")
            with patch("assistant_cli.qq_chat.exchange", fake_exchange):
                natural = chat.reply(self.session, "怎么暂停助手？", message_id="m-natural")
                paused = chat.reply(self.session, "暂停助手", message_id="m-pause")
                stopped = chat.reply(self.session, "/stop", message_id="m-stop")
        self.assertEqual(natural, "主脑收到")
        self.assertEqual(stopped, "控制入口答复")
        self.assertEqual(paused, "控制入口答复")
        self.assertEqual(captured[0]["text"], "怎么暂停助手？")
        self.assertNotIn("agent_control", captured[0])
        self.assertEqual(captured[1], {"session": self.session, "agent_control": "pause"})
        self.assertEqual(captured[2], {"session": self.session, "agent_control": "cancel"})

if __name__ == "__main__":
    unittest.main()
