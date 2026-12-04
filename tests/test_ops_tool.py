import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from assistant_cli import knowledge_queue, knowledge_replay, project_requests, tasks
from assistant_cli import ops_tool
from assistant_cli.ops_tool import reply, snapshot


class OpsToolTests(unittest.TestCase):
    def test_counts_expose_resumability_without_private_content(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            taskdb, knowdb, inboxdb = (root/n for n in ("tasks.sqlite","knowledge.sqlite","inbox.sqlite"))
            db=sqlite3.connect(taskdb); db.row_factory=sqlite3.Row; tasks.init(db)
            tasks.set_task(db,task_id="private-id",title="私密标题",due=2000,opens=1000,closes=2000,
                           evidence="confirmed",source="私人来源",now=1,expected=0)
            tasks.sweep(db,1001); row=tasks.sweep(db,1001)[0]; tasks.claim(db,row["task_id"],row["revision"],1002)
            db.close()
            db=sqlite3.connect(knowdb); knowledge_replay.init(db)
            knowledge_queue.enqueue(db,evidence_id="e",topic="私密主题",version="v",signal="first_topic",observed=1)
            knowledge_queue.claim(db,pair=("私密主题","v"),clock=lambda:1)
            db.close()
            project_requests.submit(inboxdb,"s","原始私密请求","私密任务")
            data=snapshot(taskdb,knowdb,inboxdb,now=1003)
            self.assertEqual(data["tasks"]["unknown"],1)
            self.assertTrue(data["knowledge"]["resumable_after_restart"])
            self.assertEqual(data["work_orders"]["queued"],1)
            text=reply(task_db=taskdb,knowledge_db=knowdb,inbox_db=inboxdb)
            self.assertIn("未知回执 1",text)
            for private in ("私密标题","私密主题","私密任务","私人来源"):
                self.assertNotIn(private,text)

    def test_missing_paths_are_clear(self):
        with tempfile.TemporaryDirectory() as folder:
            text = reply(task_db=Path(folder)/"none", provider="devin")
            self.assertIn("当前主脑：devin", text)
            self.assertIn("本机没有可读的运行状态库", text)

    def test_schedule_and_delivery_counts_are_numeric_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            schedule_db = root/"schedules.sqlite"
            delivery_db = root/"ledger.sqlite"
            db = sqlite3.connect(schedule_db)
            db.row_factory = sqlite3.Row
            from assistant_cli import schedules
            schedules.init(db)
            schedules.create_schedule(db, "a"*64, "daily", "私密日程", {"time":"08:30"}, now=1000)
            db.commit(); db.close()
            db = sqlite3.connect(delivery_db)
            db.row_factory = sqlite3.Row
            from assistant_cli import session_ledger
            session_ledger.init(db)
            db.close()
            data = snapshot(schedule_db=schedule_db, delivery_db=delivery_db, provider="codex", now=1004)
            self.assertEqual(data["provider"], "codex")
            self.assertEqual(data["schedules"]["active"], 1)
            self.assertEqual(data["deliveries"]["artifacts"], 0)
            text = reply(schedule_db=schedule_db, delivery_db=delivery_db, provider="codex")
            self.assertIn("调度：活动 1", text)
            self.assertNotIn("私密日程", text)

    def test_backup_wrapper_delegates_to_strict_archive_cli(self):
        with mock.patch("assistant_cli.backup_archive.main", return_value=0) as wrapped:
            result = ops_tool.main(["backup", "seal", "--revision", "r"])
        self.assertEqual(result, 0)
        wrapped.assert_called_once_with(["seal", "--revision", "r"])


if __name__ == "__main__":
    unittest.main()
