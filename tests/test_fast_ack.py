import asyncio
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import threading
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from assistant_cli import agent_runtime, qq_chat
from assistant_cli.agent_runtime import Runtime
from assistant_cli.qq_memory import MemoryReplies
from assistant_cli.qq_two_stage import send_text_with_reply_fallback
from deploy.prepare_qq_entry import prepare
from tests.acp_fixture import install


class FastAckRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        install(self, self.root)
        self.session = "a" * 64

    def runtime(self):
        rt = Runtime(self.root / "agent-state")
        self.addCleanup(rt.close)
        return rt

    def turn_row(self, ident):
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            return db.execute("SELECT state,answer,ack_text,ack_sent FROM turn WHERE id=?", (ident,)).fetchone()

    def test_fast_answer_returns_only_the_final_result(self):
        runtime = self.runtime()
        with patch.object(agent_runtime, "FAST_ACK_WAIT", 1.0):
            reply = runtime.submit(self.session, "CREATE:fast.txt:hello", "{}", message_id="fast-1")
        self.assertIsInstance(reply, str)
        self.assertIn("created fast.txt", reply)
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            row = db.execute("SELECT ack_text,ack_sent FROM turn WHERE message_id='fast-1'").fetchone()
        self.assertEqual(row, (None, 0))

    def test_slow_turn_gets_one_ack_and_the_same_turn_later_finishes(self):
        runtime = self.runtime()
        with patch.object(agent_runtime, "FAST_ACK_WAIT", 0.05):
            first = runtime.submit(self.session, "DELAY:1.0:slow final result", "{}", message_id="slow-1")
            self.assertIsInstance(first, dict)
            ident = first["pending_turn"]
            self.assertIn("ack", first)
            self.assertLessEqual(len(first["ack"]), 40)
            state, answer, ack_text, ack_sent = self.turn_row(ident)
            self.assertIn(state, ("queued", "working", "classifying", "classifying-hold"))
            self.assertIsNone(answer)
            self.assertEqual((ack_text, ack_sent), (first["ack"], 1))

            replay = runtime.submit(self.session, "DELAY:1.0:slow final result", "{}", message_id="slow-1")
            self.assertIsInstance(replay, dict)
            self.assertEqual(replay["pending_turn"], ident)
            self.assertNotIn("ack", replay)
            final = runtime.wait_for_turn(self.session, ident, 5)
        self.assertEqual(final, "slow final result")
        state, answer, ack_text, ack_sent = self.turn_row(ident)
        self.assertEqual((state, answer, ack_text, ack_sent), ("done", final, first["ack"], 1))
        with patch.object(agent_runtime, "FAST_ACK_WAIT", 0.0):
            after_done = runtime.submit(self.session, "DELAY:1.0:slow final result", "{}", message_id="slow-1")
        self.assertEqual(after_done, final)

    def test_immediate_control_phrases_never_generate_ack_text(self):
        for text in ("/stop", "暂停助手", "继续助手", "取消助手", "后台任务状态", "暂停后台任务", "继续后台任务"):
            self.assertIsNone(agent_runtime.make_ack(text))
        self.assertIsNotNone(agent_runtime.make_ack("请查一下这个资料"))


class FastAckPlumbingTests(unittest.TestCase):
    def test_request_supports_two_stage_return_and_read_only_polling(self):
        session = "b" * 64
        calls = []
        replies = [
            {"pending_turn": 7, "ack": "我去查这个，查到就回你。"},
            {"pending_turn": 7},
            "最终答案",
        ]
        def fake_exchange(endpoint, data, timeout=55):
            calls.append(dict(data))
            return replies.pop(0)
        with patch("assistant_cli.qq_chat.exchange", fake_exchange):
            pending = qq_chat.request(session, "查资料", "fake-sock", message_id="m1", defer_pending=True)
            self.assertEqual(pending["pending_turn"], 7)
            self.assertEqual(pending["session"], session)
            self.assertEqual(len(calls), 1)
            final = qq_chat.wait_pending(session, 7, "fake-sock")
        self.assertEqual(final, "最终答案")
        self.assertEqual(calls[1:], [{"session": session, "pending_turn": 7}] * 2)
        self.assertNotIn("message_id", calls[1])

    def test_memory_bridge_defers_pending_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bridge = MemoryReplies(root / "memory.sqlite", root / "receipts.sqlite", scope="demo",
                                   dialogue_session="owner-c2c", chat_socket="fake-sock", defer_pending=True)
            event = SimpleNamespace(chat_scope="c2c", chat_id="owner", user_id="owner",
                                    message_id="m-slow", content="帮我查一个慢资料", attachments=[])
            seen = {}
            def fake_request(session, text, endpoint, *, images=None, message_id=None, defer_pending=False):
                seen.update(session=session, message_id=message_id, defer_pending=defer_pending)
                return {"pending_turn": 3, "ack": "我去查这个，查到就回你。", "session": session}
            with patch("assistant_cli.qq_chat.request", fake_request):
                reply = bridge.reply(event, "owner", int(time.time()))
            self.assertEqual(reply["pending_turn"], 3)
            self.assertTrue(seen["defer_pending"])
            with sqlite3.connect(root / "receipts.sqlite") as db:
                state = db.execute("SELECT state FROM qq_inbound_event WHERE message_id='m-slow'").fetchone()[0]
            self.assertEqual(state, "answered")


@unittest.skipUnless(hasattr(os, "getuid"), "production uses Unix peer credentials")
class TwoStageEndToEndTests(unittest.TestCase):
    def test_gateway_chain_returns_ack_once_and_polls_the_same_turn_to_final(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            install(self, root)
            runtime = Runtime(root / "agent-state")
            self.addCleanup(runtime.close)
            native_path = str(root / "native.sock")
            chat_path = str(root / "chat.sock")
            with socketserver.ThreadingUnixStreamServer(native_path, agent_runtime.Handler) as native, \
                    socketserver.ThreadingUnixStreamServer(chat_path, qq_chat.Handler) as chat:
                native.runtime = runtime
                chat.conversation = qq_chat.Conversation("/unused", root / "public.sqlite")
                chat.conversation.agent_socket = native_path
                chat.gateway_uid = os.getuid()
                chat.turn_lock = threading.Lock()
                for server in (native, chat):
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                self.addCleanup(chat.server_close)
                self.addCleanup(native.server_close)
                bridge = MemoryReplies(root / "memory.sqlite", root / "receipts.sqlite", scope="demo",
                                       dialogue_session="owner-c2c", chat_socket=chat_path, defer_pending=True)
                event = SimpleNamespace(chat_scope="c2c", chat_id="owner", user_id="owner",
                                        message_id="slow-e2e", content="DELAY:0.8:端到端最终答案", attachments=[])
                try:
                    with patch.object(agent_runtime, "FAST_ACK_WAIT", 0.05):
                        pending = bridge.reply(event, "owner", int(time.time()))
                    self.assertIsInstance(pending, dict)
                    self.assertIn("ack", pending)
                    self.assertEqual(pending["session"], bridge._session_key("owner"))
                    self.assertIsNone(bridge.reply(event, "owner", int(time.time()) + 1))
                    final = qq_chat.wait_pending(pending["session"], pending["pending_turn"], chat_path)
                    self.assertEqual(final, "端到端最终答案")
                finally:
                    chat.shutdown()
                    native.shutdown()


class TwoStageSendTests(unittest.TestCase):
    def test_passive_window_expiry_falls_back_once_without_reply_to(self):
        class FakeApi:
            def __init__(self):
                self.calls = []
            async def send_text(self, chat_type, chat_id, content, *, reply_to=None, markdown=True, retries=3):
                self.calls.append({"reply_to": reply_to, "content": content, "retries": retries})
                if len(self.calls) == 1:
                    raise RuntimeError("passive reply window expired for msg_id")
                return {"id": "accepted"}

        async def run():
            api = FakeApi()
            outcome = await send_text_with_reply_fallback(
                api, "c2c", "owner", "最终答案", reply_to="incoming", elapsed=12)
            self.assertEqual(outcome, "fallback")
            self.assertEqual([call["reply_to"] for call in api.calls], ["incoming", None])
            self.assertEqual([call["retries"] for call in api.calls], [1, 1])
        asyncio.run(run())

    def test_elapsed_late_send_also_degrades_and_other_errors_do_not_retry(self):
        class FakeApi:
            def __init__(self, error, succeed_after_first=False):
                self.error = error
                self.succeed_after_first = succeed_after_first
                self.count = 0
            async def send_text(self, *args, **kwargs):
                self.count += 1
                if self.succeed_after_first and self.count > 1:
                    return {"id": "accepted"}
                raise RuntimeError(self.error)

        async def run():
            late = FakeApi("QQ Bot API timeout", succeed_after_first=True)
            outcome = await send_text_with_reply_fallback(
                late, "c2c", "owner", "最终答案", reply_to="incoming", elapsed=280)
            self.assertEqual(outcome, "fallback")
            self.assertEqual(late.count, 2)
            early = FakeApi("QQ Bot API timeout")
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                await send_text_with_reply_fallback(
                    early, "c2c", "owner", "最终答案", reply_to="incoming", elapsed=10)
            self.assertEqual(early.count, 1)
        asyncio.run(run())


class PrepareFastAckShapeTests(unittest.TestCase):
    ENTRY = '''def memory_reply(event, owner, MemoryReplies):
    if not event.content.strip().startswith(("查记忆 ", "查旧记忆 ")):
        return None
    package_root = "old-release"
    bridge = MemoryReplies(memory_db, receipt_db, scope="demo")
    return bridge.reply(event, owner, 1)


async def main():
    async def on_msg(event_type, raw):
        return None
'''

    def test_prepare_injects_two_stage_delivery_idempotently(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = root / "entry.py"
            first = root / "first.py"
            second = root / "second.py"
            entry.write_text(self.ENTRY, encoding="utf-8")
            prepare(entry, root / "release", first, chat=True, fast_ack=True)
            prepare(first, root / "release", second, chat=True, fast_ack=True)
            self.assertEqual(first.read_text(encoding="utf-8"), second.read_text(encoding="utf-8"))
            rendered = first.read_text(encoding="utf-8")
            compile(rendered, str(first), "exec")
            self.assertIn("defer_pending=True", rendered)
            self.assertIn("Ack accepted by QQ", rendered)
            self.assertIn("send_text_with_reply_fallback", rendered)
            self.assertIn("wait_pending_reply", rendered)
            self.assertIn("retries=1", rendered)


if __name__ == "__main__":
    unittest.main()
