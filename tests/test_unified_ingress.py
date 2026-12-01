import base64
import json
import os
from pathlib import Path
import sqlite3
import socketserver
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from assistant_cli import agent_runtime, qq_chat
from assistant_cli.qq_memory import MemoryReplies


@unittest.skipUnless(hasattr(os, "getuid"), "production uses Unix peer credentials")
class UnifiedIngressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root/"agent-state").mkdir()
        self.runtime = agent_runtime.Runtime(self.root/"agent-state")
        self.addCleanup(self.runtime.close)
        self.native = socketserver.ThreadingUnixStreamServer(str(self.root/"native"), agent_runtime.Handler)
        self.chat_server = socketserver.ThreadingUnixStreamServer(str(self.root/"chat"), qq_chat.Handler)
        self.native.runtime = self.runtime
        conversation = qq_chat.Conversation(self.root/"missing-cli", self.root/"public.sqlite")
        conversation.agent_socket = str(self.root/"native")
        self.chat_server.conversation = conversation
        self.chat_server.gateway_uid = os.getuid()
        self.chat_server.turn_lock = threading.Lock()
        for server in (self.native, self.chat_server):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)
        self.bridge = MemoryReplies(self.root/"memory.sqlite", self.root/"receipts.sqlite", scope="demo",
                                    dialogue_session="owner-c2c", chat_socket=str(self.root/"chat"))
        self.prompts = []
        self.model_images = []

    def event(self, mid, content, attachments=None, **fields):
        data = dict(chat_scope="c2c", chat_id="owner", user_id="owner", message_id=mid, content=content)
        data.update(fields)
        if attachments is not None:
            data["attachments"] = attachments
        return SimpleNamespace(**data)

    def fake_model(self, workspace, session, prompt, *args, **kwargs):
        self.prompts.append(prompt)
        self.model_images.append(args[0] if args else [])
        current = prompt.rsplit("本人当前消息：\n", 1)[-1]
        return "主脑收到：" + (current or "图片消息")

    def test_text_rule_like_text_followup_and_image_share_one_assistant_path(self):
        attachment = SimpleNamespace(content_type="image/png", filename="shot.png", url="//multimedia.nt.qq.com.cn/synthetic")
        png = b"\x89PNG\r\n\x1a\nsynthetic"
        encoded = base64.b64encode(png).decode()
        with patch("assistant_cli.agent_runtime.invoke", self.fake_model), \
             patch("assistant_cli.qq_images.receive", return_value=[encoded]):
            first = self.bridge.reply(self.event("m-text", "查记忆 日报时间"), "owner", int(time.time()))
            second = self.bridge.reply(self.event("m-image", "", attachments=[attachment]), "owner", int(time.time()))
            third = self.bridge.reply(self.event("m-both", "这张图里写了什么？", attachments=[attachment]), "owner", int(time.time()))
            fourth = self.bridge.reply(self.event("m-follow", "继续说刚才那张", ), "owner", int(time.time()))
        self.assertEqual(first, "主脑收到：查记忆 日报时间")
        self.assertEqual(second, "主脑收到：图片消息")
        self.assertEqual(third, "主脑收到：这张图里写了什么？")
        self.assertEqual(fourth, "主脑收到：继续说刚才那张")
        self.assertEqual(len(self.prompts), 4)
        self.assertIn("查记忆 日报时间", self.prompts[0])
        self.assertEqual(len(self.model_images[1]), 1)
        self.assertEqual(self.model_images[1][0][0], "png")
        with sqlite3.connect(self.root/"receipts.sqlite") as receipt:
            rows = dict(receipt.execute("SELECT message_id,state FROM qq_inbound_event"))
            refs = json.loads(receipt.execute("SELECT attachments FROM qq_inbound_event WHERE message_id='m-image'").fetchone()[0])
        self.assertEqual(rows, {"m-text": "answered", "m-image": "answered", "m-both": "answered", "m-follow": "answered"})
        self.assertEqual(refs, [{"position": 0, "filename": "shot.png", "content_type": "image/png"}])
        self.assertNotIn("multimedia", json.dumps(refs))
        with sqlite3.connect(self.root/"agent-state"/"turns.sqlite") as turns:
            ids = [row[0] for row in turns.execute("SELECT message_id FROM turn WHERE message_id IS NOT NULL ORDER BY id")]
            image_count = turns.execute("SELECT count(*) FROM turn_image").fetchone()[0]
        self.assertEqual(ids, ["m-text", "m-image", "m-both", "m-follow"])
        self.assertEqual(image_count, 2)

    def test_group_and_stranger_never_reach_model_or_owner_tools(self):
        with patch("assistant_cli.agent_runtime.invoke", self.fake_model):
            group = self.bridge.reply(self.event("m-group", "待办", chat_scope="group"), "owner", int(time.time()))
            stranger = self.bridge.reply(self.event("m-stranger", "待办", user_id="stranger"), "owner", int(time.time()))
        self.assertIsNone(group)
        self.assertIsNone(stranger)
        self.assertEqual(self.prompts, [])
        self.assertFalse((self.root/"receipts.sqlite").exists())

    def test_socket_failure_replays_the_same_message_id_instead_of_a_new_turn(self):
        calls = []
        def flaky(session, text, endpoint, *, images=None, message_id=None):
            calls.append(message_id)
            if len(calls) == 1:
                raise OSError("synthetic socket timeout")
            return "恢复同一轮"
        start = int(time.time())
        with patch("assistant_cli.qq_chat.request", flaky):
            first = self.bridge.reply(self.event("m-retry", "网络断开后继续"), "owner", start)
            immediate = self.bridge.reply(self.event("m-retry", "网络断开后继续"), "owner", start + 1)
            replay = self.bridge.reply(self.event("m-retry", "网络断开后继续"), "owner", start + 31)
        self.assertEqual(first, "这次没有连上聊天模型，请稍后再发一条。")
        self.assertIsNone(immediate)
        self.assertEqual(replay, "恢复同一轮")
        self.assertEqual(calls, ["m-retry", "m-retry"])
        with sqlite3.connect(self.root/"receipts.sqlite") as receipt:
            state = receipt.execute("SELECT state FROM qq_inbound_event WHERE message_id='m-retry'").fetchone()[0]
        self.assertEqual(state, "answered")


if __name__ == "__main__":
    unittest.main()
