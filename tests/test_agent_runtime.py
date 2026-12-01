import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant_cli.agent_runtime import Runtime


class AgentRuntimeRecoveryTests(unittest.TestCase):
    def test_restart_preserves_interrupted_request_workspace_and_next_context(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            session = "a" * 64
            workspace = state/"workspaces"/session
            workspace.mkdir(parents=True)
            (workspace/"example.txt").write_text("已完成的第一步", encoding="utf-8")
            db = sqlite3.connect(state/"turns.sqlite")
            db.execute("""CREATE TABLE turn(id INTEGER PRIMARY KEY, session TEXT NOT NULL,
                message TEXT NOT NULL, context TEXT NOT NULL, state TEXT NOT NULL, answer TEXT,
                created INTEGER NOT NULL)""")
            db.execute("""INSERT INTO turn(session,message,context,state,created)
                VALUES(?,?,?,'working',?)""", (session, "把示例文件改完", "{}", int(time.time())))
            db.commit(); db.close()

            runtime = Runtime(state)
            self.addCleanup(runtime.close)
            with sqlite3.connect(state/"turns.sqlite") as check:
                row = check.execute("SELECT state,answer FROM turn WHERE id=1").fetchone()
            self.assertEqual(row[0], "done")
            self.assertIn("结果待核对", row[1])
            self.assertEqual((workspace/"example.txt").read_text(encoding="utf-8"), "已完成的第一步")

            prompts = []
            def fake_invoke(workspace_arg, session_arg, prompt):
                prompts.append(prompt)
                return "已核对并继续完成"
            with patch("assistant_cli.agent_runtime.invoke", fake_invoke):
                reply = runtime.submit(session, "核对后接着做", "{}")
            self.assertEqual(reply, "已核对并继续完成")
            self.assertIn("把示例文件改完", prompts[0])
            self.assertIn("结果待核对", prompts[0])
            self.assertIn("核对后接着做", prompts[0])

    def test_reset_starts_new_conversation_without_deleting_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            session = "b" * 64
            workspace = state/"workspaces"/session
            workspace.mkdir(parents=True)
            (workspace/"keep.txt").write_text("保留", encoding="utf-8")
            runtime = Runtime(state)
            self.addCleanup(runtime.close)
            self.assertEqual(runtime.submit(session, "新对话", "{}"), "已开始新对话。工作区文件仍可继续使用。")
            self.assertTrue((workspace/"keep.txt").exists())


if __name__ == "__main__":
    unittest.main()
