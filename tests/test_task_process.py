from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from assistant_cli import task_process


class TaskProcessTests(unittest.TestCase):
    def test_launch_registers_group_and_task_end_kills_shell_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "processes.sqlite"
            log = Path(tmp) / "bg.log"
            with closing(task_process.connect(db_path)) as db:
                row = task_process.launch(db, 77, ["sh", "-c", "sleep 30 & echo child:$!; wait"], log, timeout=60)
                pgid = row["pgid"]
                self.assertTrue(task_process.group_exists(pgid))
                reaped = task_process.reap_task(db, 77)
                self.assertEqual(reaped[0]["reason"], "task_end")
                deadline = time.time() + 3
                while time.time() < deadline and task_process.group_exists(pgid):
                    time.sleep(0.05)
                self.assertFalse(task_process.group_exists(pgid))
                self.assertEqual(task_process.active(db), [])

    def test_expired_groups_are_reaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "processes.sqlite"
            with closing(task_process.connect(db_path)) as db:
                row = task_process.launch(db, 88, ["sleep", "30"], Path(tmp) / "sleep.log", timeout=60)
                with db:
                    db.execute("UPDATE process_group SET expires=? WHERE pgid=?", (1, row["pgid"]))
                reaped = task_process.reap_expired(db, now=2)
                self.assertEqual(reaped[0]["reason"], "timeout")

    def test_cli_starts_without_waiting_and_records_log_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "processes.sqlite"
            log = Path(tmp) / "cli.log"
            proc = subprocess.run([sys.executable, "-m", "assistant_cli.task_process", "--db", str(db_path),
                                   "--task", "9", "--log", str(log), "sh", "-c", "echo cli-ok; sleep 2"],
                                  text=True, capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with closing(task_process.connect(db_path)) as db:
                task_process.reap_task(db, 9)
            deadline = time.time() + 3
            while time.time() < deadline and not log.exists():
                time.sleep(0.05)
            self.assertTrue(log.exists())


if __name__ == "__main__":
    unittest.main()
