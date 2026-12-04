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

    def test_disabled_service_never_claims_empty_when_queue_missing_or_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_dir = root / "missing-goal-dir"
            disabled_svc = {"status": "ok", "unit": "pa-project-goal.service",
                            "active_state": "inactive", "enabled_state": "disabled"}

            with patch.dict(os.environ, {"PA_PROJECT_GOAL_DIR": str(missing_dir)}), \
                 patch.object(qq_chat.ops_broker, "exchange_broker", return_value=disabled_svc):
                # 1. Missing queue path (None or nonexistent file)
                for bad_inbox in (None, root / "does-not-exist.sqlite"):
                    c = self._conv(root, inbox=bad_inbox)
                    reply = c.reply("a" * 64, "后台任务状态")
                    self.assertEqual(reply, "后台工单监督服务（pa-project-goal）当前未启用，暂时无法核对队列。")
                    self.assertNotIn("没有待处理", reply)

                # 2. Corrupt file (SQLite error) & missing owner_request table
                corrupt = root / "corrupt.sqlite"
                corrupt.write_bytes(b"not a sqlite database")
                reply_corrupt = self._conv(root, inbox=corrupt).reply("a" * 64, "后台任务状态")
                self.assertEqual(reply_corrupt, "后台工单监督服务（pa-project-goal）当前未启用，暂时无法核对队列。")

                no_table = root / "empty_schema.sqlite"
                sqlite3.connect(no_table).close()
                reply_notbl = self._conv(root, inbox=no_table).reply("a" * 64, "后台任务状态")
                self.assertEqual(reply_notbl, "后台工单监督服务（pa-project-goal）当前未启用，暂时无法核对队列。")

                # 3. PermissionError when inspecting inbox path -> stays unknown, never expands permissions
                with patch("assistant_cli.qq_chat.Path.is_file", side_effect=PermissionError("denied")):
                    reply_perm = self._conv(root, inbox=root / "secret.sqlite").reply("a" * 64, "后台任务状态")
                    self.assertEqual(reply_perm, "后台工单监督服务（pa-project-goal）当前未启用，暂时无法核对队列。")

                # 4. Valid DB with only historical 'done' rows -> explicitly confirmed empty
                inbox = root / "valid_inbox.sqlite"
                ident_done = project_requests.submit(inbox, "a" * 64, "SECRET_ORIG", "SECRET_TASK_BODY")
                with sqlite3.connect(inbox) as qdb:
                    qdb.execute("UPDATE owner_request SET state='done' WHERE id=?", (ident_done,))
                    qdb.commit()
                reply_empty = self._conv(root, inbox=inbox).reply("a" * 64, "后台任务状态")
                self.assertEqual(reply_empty, "后台工单监督服务（pa-project-goal）当前未启用，且没有待处理或暂停中的后台工单。")

                # 5. Valid DB with queued + checkpoint_paused backlog -> aggregate count only, no body text
                project_requests.submit(inbox, "a" * 64, "SECRET_ORIG_Q", "SECRET_TASK_Q")
                ident_cp = project_requests.submit(inbox, "a" * 64, "SECRET_ORIG_P", "SECRET_TASK_P")
                with sqlite3.connect(inbox) as qdb:
                    qdb.execute("UPDATE owner_request SET state='checkpoint_paused' WHERE id=?", (ident_cp,))
                    qdb.commit()
                reply_backlog = self._conv(root, inbox=inbox).reply("a" * 64, "后台任务状态")
                self.assertIn("2 条待处理或暂停工单", reply_backlog)
                self.assertNotIn("SECRET_", reply_backlog)


if __name__ == "__main__":
    unittest.main()
