"""Synthetic A-D verification for the unified owner memory assistant."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assistant_cli.__main__ import connect
from assistant_cli import tasks
from assistant_cli.memory_tool import execute, context_path
from assistant_cli.owner_context import task_packet
from assistant_cli.profile import record
from assistant_cli.owner_context import profile_packet

MODULES = [
    "tests.test_unified_ingress",
    "tests.test_agent_runtime",
    "tests.test_qq_slow_reply",
    "tests.test_owner_context",
    "tests.test_memory_ops",
]


def scheduling_fixture():
    now = int(time.time())
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        memory, taskdb, profile = root/"memory.sqlite", root/"tasks.sqlite", root/"profile.sqlite"
        with closing(connect(memory)) as db:
            result = execute(db, "s"*64, "personal-assistant", json.dumps({
                "action":"write","kind":"preference","key":"写作时间","value":"通常周三上午写东西",
                "source_message_id":"synthetic-m1"}), now)
            assert result["status"] == "ok"
        raw = sqlite3.connect(taskdb); raw.row_factory = sqlite3.Row
        tasks.init(raw)
        tasks.set_task(raw, task_id="conflict", title="周三上午牙医复诊", due=now+4*86400,
                       opens=now+4*86400-3600, closes=now+4*86400, evidence="confirmed",
                       source="synthetic", now=now, expected=0)
        raw.close()
        with closing(connect(profile)) as db:
            record(db, scope="personal-assistant", topic="写作", attribute="preference", status="confirmed",
                   value="重要讨论避开深度写作时段", source="本人确认", now=now)
        memory_packet = context_path(memory, "personal-assistant", "哪天适合约讨论", now)
        task = task_packet(taskdb, now)
        prof = profile_packet(profile, "personal-assistant", now)
        assert memory_packet["records"] and memory_packet["records"][0]["value"] == "通常周三上午写东西"
        assert task["open"][0]["title"] == "周三上午牙医复诊" and task["open"][0]["revision"] == 1
        assert prof["entries"][0]["value"] == "重要讨论避开深度写作时段"
        print("synthetic scheduling context: preference, conflicting task title/time/revision and profile visible")


def main():
    for module in MODULES:
        done = subprocess.run([sys.executable, "-B", "-m", "unittest", module, "-q"], check=False)
        if done.returncode:
            return done.returncode
    scheduling_fixture()
    print("abcd-memory oneshot passed: unified ingress/id recovery, owner task+profile context, "
          "versioned extraction/recall, forgetting reset and stale extraction suppression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
