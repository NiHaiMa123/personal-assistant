"""Send due owner task reminders through the already bound QQ owner channel."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from assistant_cli import tasks
from assistant_cli.reminder_delivery import deliver_due
from assistant_cli.reminder_tool import shared_mode
from deploy.qq_digest import send

STATE = Path("/var/lib/pa-qq")
TASK_DB = Path("/var/lib/pa-tasks/tasks.sqlite")


def main():
    owner = (STATE / "owner").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("invalid owner")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    with closing(sqlite3.connect(TASK_DB, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        tasks.init(db)
        counts = deliver_due(db, int(time.time()),
                             lambda body, task: asyncio.run(send(body, owner, cfg)))
    shared_mode(TASK_DB)
    # Counts deliberately exclude titles, owner IDs, receipts and provider details.
    print("QQ task reminders " + json.dumps(counts, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("QQ task reminders failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(4)
