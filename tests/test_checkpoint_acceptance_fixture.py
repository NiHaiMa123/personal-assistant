import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli import ops_broker, project_control, project_requests, qq_chat
from tests.checkpoint_acceptance_fixture import run_isolated_acceptance


class BackgroundStatusDisambiguationTests(unittest.TestCase):
    def _conv(self, root, *, inbox=None):
        c = qq_chat.Conversation("/unused", Path(root) / "public.sqlite")
        c.agent_socket = None
        c.inbox = str(inbox) if inbox else None
        return c

    def test_distinguishes_disabled_empty_disabled_with_orders_active_stale_and_unreachable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_dir = root / "missing-goal-dir"
            inbox = root / "inbox.sqlite"
            project_requests.connect(inbox).close()

            # 1. Service disabled + 0 queued/paused orders -> clear "未启用 + 没有待处理工单"
            with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(missing_dir)}), \
                 patch.object(qq_chat.ops_broker, "exchange_broker",
                              return_value={"status": "ok", "unit": "pa-project-goal.service",
                                            "active_state": "inactive", "enabled_state": "disabled"}):
                c = self._conv(root, inbox=inbox)
                reply0 = c.reply("a" * 64, "后台任务状态")
                self.assertIn("未启用", reply0)
                self.assertIn("没有待处理或暂停中的后台工单", reply0)
                pause_reply = c.reply("a" * 64, "暂停后台任务", message_id="m-disabled-pause")
                self.assertIn("未启用", pause_reply)

                # 2. Service disabled + 1 queued order -> distinguishes disabled from empty queue
                project_requests.submit(inbox, "a" * 64, "o", "queued work")
                reply1 = c.reply("a" * 64, "后台任务状态")
                self.assertIn("未启用", reply1)
                self.assertIn("1 条待处理或暂停工单", reply1)

            # 3. Service active, but status.json stale or corrupt -> "正在运行，但状态采样已失效"
            live_dir = root / "live-goal-dir"
            live_dir.mkdir()
            (live_dir / "status.json").write_text(json.dumps({"observed": 1, "state": "running"}), encoding="utf-8")
            with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(live_dir)}), \
                 patch.object(qq_chat.ops_broker, "exchange_broker",
                              return_value={"status": "ok", "unit": "pa-project-goal.service",
                                            "active_state": "active", "enabled_state": "enabled"}):
                c = self._conv(root, inbox=inbox)
                stale_reply = c.reply("a" * 64, "后台任务状态")
                self.assertIn("正在运行", stale_reply)
                self.assertIn("状态采样已失效", stale_reply)
                self.assertEqual(project_control.status(live_dir)["sample_status"], "sample_stale")

            # 4. Snapshot missing and broker unreachable -> explicit unconfirmed reason
            with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(missing_dir)}), \
                 patch.object(qq_chat.ops_broker, "exchange_broker", side_effect=OSError("no sock")):
                c = self._conv(root)
                err_reply = c.reply("a" * 64, "后台任务状态")
                self.assertIn("暂时无法确认后台任务状态", err_reply)
                self.assertIn("运维代理不可达", err_reply)

    def test_ops_broker_project_goal_status_and_jobs_title_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "jobs.json").write_text(json.dumps({
                "jobs": {
                    "night-1204": {"title": "Phase 3", "unit": "pa-night-1204-worker.service", "status": "completed"}
                }
            }), encoding="utf-8")

            def fake_run(cmd, **_kw):
                class Res:
                    returncode = 3 if cmd[1] == "is-active" else 1
                    stdout = "inactive\n" if cmd[1] == "is-active" else "disabled\n"
                    stderr = ""
                return Res()

            broker = ops_broker.OpsBroker(state_dir=root, runner=fake_run)
            goal = broker.handle({"action": "project_goal_status"})
            self.assertEqual((goal["active_state"], goal["enabled_state"]), ("inactive", "disabled"))
            job = broker.job_status("night-1204")
            self.assertEqual(job["description"], "Phase 3")
            self.assertTrue(job["completed"])

    def test_isolated_checkpoint_acceptance_fixture_runs_without_side_effects(self):
        report = run_isolated_acceptance()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["unrelated_order_state"], "queued")
        self.assertEqual(report["step_runs"], {"step-1-prepare": 1, "step-2-verify": 1, "step-3-finalize": 1})


if __name__ == "__main__":
    unittest.main()
