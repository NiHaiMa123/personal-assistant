"""Send due owner task reminders through the already bound QQ owner channel."""
import argparse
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cutoff", type=int, default=0)
    args = parser.parse_args(argv)
    owner = (STATE / "owner").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("invalid owner")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    from assistant_cli import outbound_bus
    chat_socket = os.environ.get("PA_OWNER_TOOLS_SOCKET", "/run/pa-qq-chat/chat.sock")
    def _writeback(task, receipt, body):
        if not Path(chat_socket).exists():
            return False
        import hashlib
        oid = hashlib.sha256(f"reminder:{task['task_id']}:{task['revision']}".encode()).hexdigest()
        row = {"id": oid, "kind": "reminder", "source_task_id": f"task-{task['task_id']}-r{task['revision']}",
               "session": outbound_bus.owner_session(owner), "payload_type": "text",
               "summary": f"待办提醒：{task['title']}", "body": body,
               "accepted_at": int(time.time()), "receipt": receipt}
        res = outbound_bus.writeback_via_chat(chat_socket, row, timeout=5)
        return isinstance(res, dict) and res.get("status") in ("recorded", "duplicate", "redacted")
    with closing(sqlite3.connect(TASK_DB, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        tasks.init(db)
        counts = deliver_due(db, int(time.time()),
                             lambda body, task: asyncio.run(send(body, owner, cfg)),
                             writeback=_writeback, gateway=outbound_bus.SystemdGateway(),
                             cutoff=args.cutoff)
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
