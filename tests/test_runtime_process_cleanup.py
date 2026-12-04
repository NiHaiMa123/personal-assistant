from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from assistant_cli import task_process
from assistant_cli.agent_runtime import Runtime


class RuntimeProcessCleanupTests(unittest.TestCase):
    def test_runtime_close_reaps_registered_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(Path(tmp) / "state")
            try:
                with closing(task_process.connect(runtime.state / "task-processes.sqlite")) as db:
                    row = task_process.launch(db, 5, ["sleep", "30"], Path(tmp) / "sleep.log")
                    self.assertTrue(task_process.group_exists(row["pgid"]))
            finally:
                runtime.close()
            self.assertFalse(task_process.group_exists(row["pgid"]))

    def test_task_end_and_cancel_paths_call_process_reaper(self):
        source = Path(__file__).resolve().parents[1].joinpath("assistant_cli/agent_runtime.py").read_text()
        self.assertIn("task_process.reap_task(process_db, task_id)", source)
        self.assertIn('reason="cancelled"', source)
        self.assertIn("task_process.reap_expired(process_db)", source)
        self.assertIn("task_process.reap_all(db)", source)


if __name__ == "__main__":
    unittest.main()
