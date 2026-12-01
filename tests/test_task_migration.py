from pathlib import Path
import sqlite3
import tempfile
import unittest

from assistant_cli import tasks
from assistant_cli.__main__ import connect
from assistant_cli.task_migration import migrate_tasks


class TaskMigrationTests(unittest.TestCase):
    def test_copies_only_task_tables_preserving_receipts_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root/"old.sqlite"
            target = root/"shared.sqlite"
            old = connect(source)
            tasks.init(old)
            tasks.set_task(old, task_id="abc", title="既有标题", due=2000000000, opens=1999990000,
                           closes=2000000000, evidence="confirmed", source="existing", now=10, expected=0)
            tasks.sweep(old, 1999990001)
            row = tasks.sweep(old, 1999990001)[0]
            claimed = tasks.claim(old, row["task_id"], row["revision"], 1999990002)
            tasks.accepted(old, row["task_id"], row["revision"], "receipt", 1999990003)
            # connect() creates the ordinary memory schema in the old store; migration must not copy it.
            old.close()

            counts = migrate_tasks(source, target)
            self.assertEqual(counts["task_version"], 1)
            self.assertEqual(counts["task_reminder"], 1)
            again = migrate_tasks(source, target)
            self.assertEqual(again["task_version"], 0)
            new = sqlite3.connect(target)
            self.assertEqual(new.execute("SELECT count(*) FROM task_version").fetchone()[0], 1)
            self.assertEqual(new.execute("SELECT state,receipt FROM task_reminder").fetchone(), ("accepted", "receipt"))
            self.assertFalse(new.execute("SELECT 1 FROM sqlite_schema WHERE name='memory'").fetchone())
            new.close()

    def test_conflicting_target_rows_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, target = root/"old.sqlite", root/"shared.sqlite"
            for path, title in ((source, "源"), (target, "目标")):
                db = connect(path)
                tasks.init(db)
                tasks.set_task(db, task_id="same", title=title, due=2000000000, opens=1999990000,
                               closes=2000000000, evidence="confirmed", source="fixture", now=10, expected=0)
                db.close()
            with self.assertRaises(ValueError):
                migrate_tasks(source, target)
            check = sqlite3.connect(target)
            self.assertEqual(check.execute("SELECT title FROM task_version WHERE task_id='same'").fetchone()[0], "目标")
            check.close()


if __name__ == "__main__":
    unittest.main()
