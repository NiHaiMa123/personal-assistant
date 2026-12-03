"""Regression for private QQ round controls and its paused deadline."""
import os
from pathlib import Path
import signal
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from assistant_cli import agent_runtime, qq_chat


class QQRoundControlsTest(unittest.TestCase):
    def test_route_exact_commands_and_do_not_repeat_after_restart(self):
        with tempfile.TemporaryDirectory() as root, patch.object(qq_chat, "exchange") as exchange:
            db = Path(root) / "public.sqlite"
            s = "a" * 64
            def conversation():
                c = qq_chat.Conversation("/unused", db)
                c.agent_socket = "fixture-agent"
                return c
            c = conversation()
            exchange.return_value = "control-accepted"
            for i, (label, action) in enumerate([
                    ("暂停助手", "pause"), ("继续助手", "resume"), ("取消助手", "cancel"), ("/stop", "cancel")]):
                mid = str(i)
                self.assertEqual(c.reply(s, label, message_id=mid), "control-accepted")
                exchange.assert_called_with("fixture-agent", {"session": s, "agent_control": action}, timeout=10)
                self.assertIn("没有再次", conversation().reply(s, label, message_id=mid))
            self.assertEqual(exchange.call_count, 4)
            self.assertIsNone(qq_chat.round_control("先解释一下怎么暂停助手"))
            self.assertIsNone(qq_chat.round_control("暂停项目"))
            self.assertIn("没有改变", c.reply(s, "继续助手"))

    def test_project_exact_commands_bypass_model_deduplicate_and_distinguish_state(self):
        with tempfile.TemporaryDirectory() as root, patch.object(qq_chat, "exchange") as exchange, \
                patch.object(qq_chat.project_control, "execute") as project:
            db = Path(root) / "public.sqlite"
            session = "a" * 64
            c = qq_chat.Conversation("/unused", db)
            c.agent_socket = "fixture-agent"
            project.return_value = {"detail": "暂停请求已写入，尚未暂停。"}
            self.assertIn("尚未暂停", c.reply(session, "暂停后台任务", message_id="p1"))
            project.assert_called_once_with('{"action": "pause"}')
            restarted = qq_chat.Conversation("/unused", db)
            self.assertIn("没有再次", restarted.reply(session, "暂停后台任务", message_id="p1"))
            self.assertIn("未改变", c.reply(session, "继续后台任务"))
            self.assertEqual(project.call_count, 1)
            project.return_value = {"state": "idle"}
            self.assertIn("没有可暂停", c.reply(session, "后台任务状态"))
            project.return_value = {"state": "idle", "checkpoint_state": "paused"}
            self.assertIn("已停", c.reply(session, "后台任务状态", message_id="s1"))
            project.return_value = {"detail": "继续请求已写入。"}
            self.assertIn("继续请求", c.reply(session, "继续后台任务", message_id="r1"))
            self.assertIn("本人 QQ 单聊", c.tool(session, "project-control", '{"action":"pause"}'))
            exchange.assert_not_called()
            self.assertEqual(project.call_count, 4)

    def test_uncertain_control_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as root, patch.object(qq_chat, "exchange", side_effect=OSError) as exchange:
            s = "a" * 64
            c = qq_chat.Conversation("/unused", Path(root) / "public.sqlite")
            c.agent_socket = "fixture-agent"
            self.assertIn("无法确认", c.reply(s, "暂停助手", message_id="uncertain"))
            self.assertIn("没有再次", c.reply(s, "暂停助手", message_id="uncertain"))
            self.assertEqual(exchange.call_count, 1)

    def test_pause_resume_target_same_running_process_without_false_ready(self):
        s = "a" * 64
        r = object.__new__(agent_runtime.Runtime)
        p = SimpleNamespace(pid=123, poll=lambda: None)
        entry = {"native": SimpleNamespace(client=SimpleNamespace(proc=p)), "paused": False}
        r.current, r.control_lock = {s: entry}, threading.Lock()
        with patch.object(agent_runtime.os, "killpg", create=True) as kill:
            self.assertIn("未暂停", r.control(s, "resume"))
            self.assertIn("已暂停", r.control(s, "pause"))
            self.assertTrue(entry["paused"])
            self.assertIn("已继续", r.control(s, "resume"))
            self.assertFalse(entry["paused"])
            self.assertEqual([c.args for c in kill.call_args_list], [(123, signal.SIGSTOP), (123, signal.SIGCONT)])
            p.poll = lambda: 0
            self.assertIn("已经结束", r.control(s, "pause"))
            self.assertEqual(kill.call_count, 2)

    def test_paused_round_does_not_time_out_before_resume(self):
        entry = {"paused": True}
        fake = SimpleNamespace(lock=threading.Lock(), in_flight=1, broken=False, generation=1)
        def complete(_delay):
            fake.in_flight = 0
        fake.cond = SimpleNamespace(wait=complete)
        with patch.object(agent_runtime.time, "monotonic", return_value=20):
            self.assertTrue(agent_runtime.NativeSession.wait_chain(fake, entry, 10))
