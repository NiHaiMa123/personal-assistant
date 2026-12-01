from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli import project_requests
from assistant_cli.qq_chat import Conversation


class FakeModel:
    def __init__(self):
        self.prompts = []

    @contextmanager
    def launch(self):
        def run(args, timeout):
            prompt = Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
            self.prompts.append(prompt)
            current = prompt[prompt.rfind("{\"user\":"):]
            if "就用刚才第二个代号" in current:
                return json.dumps({"project_request": "读取开发工作区 Git 短提交号，并以青橙加短提交号返回。"}, ensure_ascii=False)
            if "给这个示例起两个名字" in current:
                return "1. 红橙\n2. 青橙"
            if "青橙 abc1234" in prompt:
                return "实际结果是：青橙 abc1234。依据是这条工作单已完成。"
            return "好的。"
        config = Path(tempfile.mkdtemp())/"config.json"
        config.write_text("{}")
        yield run, config


class ProjectRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inbox = self.root/"requests.sqlite"
        self.model = FakeModel()
        self.chat = Conversation(self.root/"fake-devin", self.root/"public.sqlite")
        self.chat.inbox = self.inbox

    def test_shared_inbox_flow_preserves_reference_and_reports_actual_result(self):
        with patch.object(self.chat.cli, "launch", self.model.launch):
            first = self.chat.reply("a" * 64, "给这个示例起两个名字")
            self.assertIn("青橙", first)
            accepted = self.chat.reply("a" * 64, "就用刚才第二个代号，读取开发工作区 Git 短提交号后告诉我")
        self.assertIn("已把这项要求放进当前项目的任务队列", accepted)
        rows = project_requests.recent(self.inbox, "a" * 64)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "queued")
        ident = rows[0]["id"]

        pending = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "pending"],
                                 text=True, capture_output=True)
        self.assertEqual(pending.returncode, 0)
        self.assertIn(ident, pending.stdout)
        taken = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "take", ident],
                               text=True, capture_output=True)
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertEqual(json.loads(taken.stdout)["original"], "就用刚才第二个代号，读取开发工作区 Git 短提交号后告诉我")
        duplicate = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "take", ident],
                                   text=True, capture_output=True)
        self.assertNotEqual(duplicate.returncode, 0)
        done = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "finish", ident],
                              input="青橙 abc1234", text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(project_requests.recent(self.inbox, "a" * 64)[0]["state"], "done")

        with patch.object(self.chat.cli, "launch", self.model.launch):
            answer = self.chat.reply("a" * 64, "那条工作单结果是什么")
        self.assertIn("青橙 abc1234", answer)
        self.assertIn('"state": "done"', self.model.prompts[-1])
        self.assertNotIn("读取开发工作区 Git 短提交号后告诉我\"\n", self.model.prompts[-1])

    def test_submission_bounds_state_and_result_size(self):
        with self.assertRaises((sqlite3.Error, TypeError)):
            project_requests.submit(self.inbox, "s", None, "task")
        ident = project_requests.submit(self.inbox, "s", "原文", "任务")
        with sqlite3.connect(self.inbox) as db:
            db.execute("UPDATE owner_request SET state='claimed' WHERE id=?", (ident,))
        too_long = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "finish", ident],
                                  input="x" * 2401, text=True, capture_output=True)
        self.assertNotEqual(too_long.returncode, 0)
        missing = subprocess.run([sys.executable, "-m", "assistant_cli.project_requests", "--db", str(self.inbox), "finish", ident],
                                 input="", text=True, capture_output=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(project_requests.recent(self.inbox, "s")[0]["state"], "claimed")


if __name__ == "__main__":
    unittest.main()
