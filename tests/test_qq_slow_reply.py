import os
from pathlib import Path
import socketserver
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from assistant_cli import agent_runtime, qq_chat


@unittest.skipUnless(hasattr(os, "getuid"), "production uses Unix peer credentials")
class SlowReplyTests(unittest.TestCase):
    def test_gateway_waits_for_the_same_turn_and_returns_its_final_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            runtime = agent_runtime.Runtime(state)
            calls = []
            token = "b" * 64
            def model(workspace, session, prompt, **kwargs):
                calls.append(session)
                time.sleep(0.4)
                return "合成慢请求的最终答复"
            with (socketserver.ThreadingUnixStreamServer(str(state/"native"), agent_runtime.Handler) as native,
                  socketserver.ThreadingUnixStreamServer(str(state/"chat"), qq_chat.Handler) as chat,
                  patch.object(agent_runtime, "invoke", model),
                  patch.object(agent_runtime, "INITIAL_WAIT", 0),
                  patch.object(runtime, "wait_for_turn", wraps=runtime.wait_for_turn) as poll):
                native.runtime = runtime
                chat.conversation = qq_chat.Conversation("/unused", state/"public.sqlite")
                chat.conversation.agent_socket = str(state/"native")
                chat.gateway_uid = os.getuid()
                chat.turn_lock = threading.Lock()
                for server in (native, chat):
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    result = qq_chat.request(token, "查一下开发 Goal 的进度", str(state/"chat"), message_id="slow-1")
                    self.assertEqual(result, "合成慢请求的最终答复")
                    self.assertEqual(calls, [token])
                    self.assertGreaterEqual(poll.call_count, 2)
                    ids = {call.args[1] for call in poll.call_args_list}
                    self.assertEqual(len(ids), 1)
                    self.assertNotEqual(runtime.wait_for_turn("c"*64, ids.pop(), 0), result)
                finally:
                    chat.shutdown()
                    native.shutdown()
                    runtime.close()
