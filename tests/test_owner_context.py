import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from assistant_cli.__main__ import connect
from assistant_cli import tasks
from assistant_cli.owner_context import profile_packet, task_packet
from assistant_cli.profile import record
from assistant_cli.qq_chat import Conversation


class OwnerContextTests(unittest.TestCase):
    def test_tasks_return_authorized_title_time_status_and_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"tasks.sqlite"
            now = int(time.time())
            db = sqlite3.connect(path); db.row_factory = sqlite3.Row
            tasks.init(db)
            tasks.set_task(db, task_id="synthetic", title="周三上午项目讨论", due=now+7200,
                           opens=now+3600, closes=now+7200, evidence="confirmed", source="fixture",
                           now=now-10, expected=0)
            db.close()
            packet = task_packet(path, now)
            self.assertTrue(packet["available"])
            row = packet["open"][0]
            self.assertEqual((row["task_id"], row["title"], row["status"], row["revision"]),
                             ("synthetic", "周三上午项目讨论", "open", 1))
            self.assertEqual(row["due"], now+7200)

    def test_profile_and_frontdoor_are_bound_to_owner_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"profile.sqlite"
            now = int(time.time())
            with connect(path) as db:
                record(db, scope="personal-assistant", topic="写作", attribute="preference", status="confirmed",
                       value="上午先安排深度写作", source="本人确认", now=now)
                record(db, scope="other", topic="写作", attribute="preference", status="confirmed",
                       value="不属于本人作用域", source="fixture", now=now)
            packet = profile_packet(path, "personal-assistant", now)
            self.assertEqual(len(packet["entries"]), 1)
            self.assertEqual(packet["entries"][0]["value"], "上午先安排深度写作")
            chat = Conversation(Path(folder)/"missing", Path(folder)/"public.sqlite")
            chat.profile_db = path
            chat.owner_scope = "personal-assistant"
            answer = json.loads(chat.tool("a"*64, "profile", '{"action":"query"}'))
            self.assertEqual(len(answer["entries"]), 1)
            malicious = chat.tool("a"*64, "profile", '{"action":"query","scope":"other"}')
            self.assertIn("未执行", malicious)
            self.assertNotIn("不属于本人作用域", json.dumps(answer, ensure_ascii=False) + malicious)


if __name__ == "__main__":
    unittest.main()
