import ast
from pathlib import Path
import re
import tempfile
import time
import unittest
from types import SimpleNamespace

from assistant_cli.__main__ import connect
from assistant_cli.qq_memory import MemoryReplies
from deploy.prepare_qq_entry import prepare


ENTRY = '''def memory_reply(event, owner, MemoryReplies):
    if not event.content.strip().startswith(("查记忆 ", "查旧记忆 ")):
        return None
    package_root = "old-release"
    bridge = MemoryReplies(memory_db, receipt_db, scope="demo")
    return bridge.reply(event, owner, 1)
'''


class ProfileWiringTests(unittest.TestCase):
    def test_prepare_injects_profile_without_replacing_chat(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = root/"entry.py"
            out = root/"out.py"
            entry.write_text(ENTRY)
            prepare(entry, root/"release", out, chat=True, profile=True, tasks=True)
            tree = ast.parse(out.read_text())
            call, = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func) == "MemoryReplies"]
            values = {kw.arg: kw.value.value for kw in call.keywords}
            self.assertEqual(values["chat_socket"], "/run/pa-qq-chat/chat.sock")
            self.assertEqual(values["profile_path"], "/var/lib/pa-qq-memory/profile.sqlite3")
            self.assertEqual(values["task_path"], "/var/lib/pa-tasks/tasks.sqlite")


    def test_prepare_opens_attachments_and_legacy_report_to_the_unified_hook(self):
        source = ENTRY + '\n\ndef action(event, current, config, now):\n    if getattr(event, "attachments", None):\n        return None\n    if not event or event.chat_scope != "c2c" or not event.message_id:\n        return None\n    if current:\n        return "report" if hmac.compare_digest(user, current) and body == "日报" else None\n    return None\n'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = root/"entry.py"; out = root/"out.py"
            entry.write_text(source)
            prepare(entry, root/"release", out, images=True)
            tree = ast.parse(out.read_text())
            action, = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "action"]
            rendered = ast.unparse(action)
            self.assertNotIn("attachments", rendered.splitlines()[1])
            self.assertNotIn("'report'", rendered)
            self.assertIn("event.chat_scope", rendered)

    def test_string_paths_enable_local_owner_profile_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            connect(root/"profile.sqlite").close()
            bridge = MemoryReplies(str(root/"memory.sqlite"), str(root/"claims.sqlite"), scope="demo",
                                   dialogue_session="s", profile_path=str(root/"profile.sqlite"))
            event = SimpleNamespace(chat_scope="c2c", chat_id="owner", user_id="owner", message_id="p1",
                                    content="提议画像 聊天 偏好 先说结论")
            reply = bridge.reply(event, "owner", int(time.time()))
            self.assertIn("提议", reply)
            token = re.search(r"确认画像 ([0-9a-f]{16})", reply).group(1)
            event.message_id = "p2"
            event.content = "确认画像 " + token
            self.assertIn("已确认", bridge.reply(event, "owner", int(time.time())))
            event.message_id = "p3"
            event.content = "查画像 聊天"
            shown = bridge.reply(event, "owner", int(time.time()))
            self.assertIn("先说结论", shown)


if __name__ == "__main__":
    unittest.main()
