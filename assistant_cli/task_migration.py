"""Copy only reminder tables into the shared QQ task store."""
import sqlite3
from pathlib import Path

from .reminder_tool import connect_tasks, shared_mode
from .task_calendar import LEDGER

TABLES = {
    "task_version": ("task_id", "revision", "title", "due", "opens", "closes", "evidence", "source", "status", "changed"),
    "task_reminder": ("task_id", "revision", "state", "changed", "reason", "receipt"),
    "calendar_task_import": ("task_id", "sequence", "fingerprint", "local_revision", "status"),
    "recovery_guard": ("singleton", "captured", "restored", "revision"),
}


def _columns(db, table):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
        return None
    return [row[1] for row in db.execute("PRAGMA table_info(" + table + ")")]


def migrate_tasks(source, target):
    """Merge task history without copying memory, profile or account records."""
    source = Path(source).resolve()
    target = Path(target).resolve()
    if source == target:
        raise ValueError("source and target differ required")
    counts = {}
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        src.execute("BEGIN")
        dst = connect_tasks(target)
        try:
            with dst:
                dst.execute(LEDGER)
                for table, expected in TABLES.items():
                    found = _columns(src, table)
                    if found is None:
                        counts[table] = 0
                        continue
                    if tuple(found) != expected:
                        raise ValueError("unexpected schema in " + table)
                    rows = list(src.execute("SELECT * FROM " + table))
                    placeholders = ",".join("?" for _ in expected)
                    copied = 0
                    key_count = 2 if table in ("task_version", "task_reminder") else 1
                    where = " AND ".join(expected[index] + "=?" for index in range(key_count))
                    for row in rows:
                        key = row[:key_count]
                        existing = dst.execute("SELECT * FROM " + table + " WHERE " + where, key).fetchone()
                        if existing is not None:
                            if tuple(existing) != tuple(row):
                                raise ValueError("conflicting existing reminder row in " + table)
                            continue
                        dst.execute("INSERT INTO " + table + " VALUES(" + placeholders + ")", row)
                        copied += 1
                    counts[table] = copied
        finally:
            dst.close()
    finally:
        src.close()
    shared_mode(target)
    return counts
