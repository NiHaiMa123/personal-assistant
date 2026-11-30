from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest

from assistant_cli.__main__ import connect, remember
from assistant_cli.dev_session import DevController, DevRequestHandler, DevUnixServer
from assistant_cli.qq_memory import MemoryReplies


FAKE_ACP = r'''
import json
import os
import sys
import threading
import time

cancel_lock = threading.Lock()
cancel_generation = 0
permission_waiters = {}
prompt_sessions = []


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def chunk(session, mid, text):
    send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":session,"update":{
        "sessionUpdate":"agent_message_chunk","messageId":mid,"content":{"type":"text","text":text}}}})


def finish(session, prompt_id, text, stop):
    if text:
        chunk(session, "agent-" + str(prompt_id), text)
    send({"jsonrpc":"2.0","id":prompt_id,"result":{"stopReason":stop}})


def handle_prompt(msg):
    global cancel_generation
    prompt_id = msg["id"]
    params = msg.get("params") or {}
    session = params.get("sessionId") or "fixture-session"
    prompt_sessions.append(session)
    blocks = params.get("prompt") or []
    text = "".join(block.get("text", "") for block in blocks if isinstance(block, dict))
    send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":session,"update":{
        "sessionUpdate":"user_message_chunk","messageId":"user-"+str(prompt_id),"content":{"type":"text","text":text[:30]}}}})
    with cancel_lock:
        generation = cancel_generation
    def cancelled():
        with cancel_lock:
            return cancel_generation != generation
    if "CREATE_FILE" in text:
        with open("created.txt", "a", encoding="utf-8") as out:
            out.write(session + "\n")
        time.sleep(0.05)
        finish(session, prompt_id, "已创建合成文件。", "end_turn")
    elif "SLOW" in text:
        chunk(session, "agent-work-" + str(prompt_id), "正在执行慢任务。")
        for _ in range(80):
            if cancelled():
                finish(session, prompt_id, "", "cancelled")
                return
            time.sleep(0.05)
        finish(session, prompt_id, "慢任务完成。", "end_turn")
    elif "NEED_PERMISSION" in text:
        request_id = 9000 + prompt_id
        event = threading.Event()
        permission_waiters[request_id] = event
        send({"jsonrpc":"2.0","id":request_id,"method":"session/request_permission","params":{
            "sessionId":session,
            "toolCall":{"toolCallId":"tool-1","title":"运行合成写入命令","kind":"execute",
                "locations":[{"path":os.getcwd()+"/permission.txt"}],
                "rawInput":{"command":"printf token=abcdef123456 > permission.txt"}},
            "options":[
                {"optionId":"allow-once","name":"Allow once","kind":"allow_once"},
                {"optionId":"reject-once","name":"Reject","kind":"reject_once"}]}})
        event.wait(8)
        permission_waiters.pop(request_id, None)
        if cancelled():
            finish(session, prompt_id, "", "cancelled")
        elif getattr(event, "approved", False):
            with open("permission.txt", "w", encoding="utf-8") as out:
                out.write("approved")
            finish(session, prompt_id, "确认后的合成写入完成。", "end_turn")
        else:
            finish(session, prompt_id, "已按拒绝决定跳过写入。", "end_turn")
    else:
        finish(session, prompt_id, "普通合成结果。", "end_turn")


def main():
    global cancel_generation
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "method" not in msg:
            request_id = msg.get("id")
            event = permission_waiters.get(request_id)
            if event is not None:
                outcome = ((msg.get("result") or {}).get("outcome") or {})
                event.approved = outcome.get("optionId") == "allow-once"
                event.set()
            continue
        method = msg["method"]
        if method == "initialize":
            send({"jsonrpc":"2.0","id":msg["id"],"result":{"protocolVersion":1,
                "agentCapabilities":{"loadSession":True},"agentInfo":{"name":"fake","version":"3000.15.14"},"authMethods":[]}})
        elif method == "session/new":
            send({"jsonrpc":"2.0","id":msg["id"],"result":{"sessionId":"fixture-session"}})
        elif method == "session/load":
            params = msg.get("params") or {}
            with open("loaded-session", "w", encoding="utf-8") as out:
                out.write(params.get("sessionId") or "")
            send({"jsonrpc":"2.0","id":msg["id"],"result":{}})
        elif method == "session/prompt":
            threading.Thread(target=handle_prompt, args=(msg,), daemon=True).start()
        elif method == "session/cancel":
            with cancel_lock:
                cancel_generation += 1
        elif method == "session/close":
            send({"jsonrpc":"2.0","id":msg["id"],"result":{}})


if __name__ == "__main__":
    main()
'''


class DevSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root/"workspace"
        self.workspace.mkdir()
        self.binary = self.root/"fake-devin"
        self.binary.write_text("#!" + sys.executable + "\n" + textwrap.dedent(FAKE_ACP), encoding="utf-8")
        self.binary.chmod(0o700)
        self.state = self.root/"state.sqlite"
        self.socket = str(self.root/"dev.sock")
        self.controller = DevController(self.binary, self.workspace, self.state)
        self.server = DevUnixServer(self.socket, DevRequestHandler)
        self.server.controller = self.controller
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.memory = self.root/"memory.sqlite"
        self.claims = self.root/"claims.sqlite"
        with closing(connect(self.memory)):
            pass
        self.owner = "owner_fixture"
        self.bridge = MemoryReplies(self.memory, self.claims, scope="fixture",
                                    dialogue_session="s", dev_socket=self.socket)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.controller.close()

    def say(self, mid, text, **fields):
        attrs = dict(chat_scope="c2c", chat_id=self.owner, user_id=self.owner,
                     message_id=mid, content=text)
        attrs.update(fields)
        return self.bridge.reply(SimpleNamespace(**attrs), self.owner, 1000)

    def wait_file(self, name, timeout=4):
        end = time.time() + timeout
        path = self.workspace/name
        while time.time() < end:
            if path.exists():
                return path.read_text(encoding="utf-8")
            time.sleep(0.03)
        self.fail(f"timed out waiting for {name}")

    def wait_status(self, task_id, statuses, timeout=4):
        end = time.time() + timeout
        while time.time() < end:
            with closing(sqlite3.connect(self.state)) as db:
                row = db.execute("SELECT status FROM dev_task WHERE task_id=?", (task_id,)).fetchone()
            if row and row[0] in statuses:
                return row[0]
            time.sleep(0.03)
        self.fail(f"timed out waiting for {statuses}")

    def test_owner_flow_uses_one_saved_session_deduplicates_recovers_and_exits(self):
        self.assertIsNone(self.say("outside", "进入开发模式", chat_scope="group"))
        self.assertIsNone(self.say("outside", "进入开发模式", user_id="intruder"))
        self.assertIn("已进入开发模式", self.say("enter", "进入开发模式"))
        self.assertIsNone(self.say("enter", "进入开发模式"))
        accepted = self.say("task-1", "请做一个 CREATE_FILE 合成任务")
        self.assertIn("已受理开发任务 #1", accepted)
        content = self.wait_file("created.txt")
        self.assertEqual(content, "fixture-session\n")
        self.wait_status(1, {"completed"})
        duplicate_count = content.count("fixture-session")
        self.assertIsNone(self.say("task-1", "请做一个 CREATE_FILE 合成任务"))
        self.assertEqual(self.wait_file("created.txt").count("fixture-session"), duplicate_count)
        self.assertIn("已完成", self.say("progress-1", "进度"))
        result = self.say("result-1", "结果")
        self.assertIn("已创建合成文件", result)
        self.assertIn("任务 #1", result)

        self.stop_server()
        self.controller = DevController(self.binary, self.workspace, self.state)
        self.server = DevUnixServer(self.socket, DevRequestHandler)
        self.server.controller = self.controller
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.bridge = MemoryReplies(self.memory, self.claims, scope="fixture",
                                    dialogue_session="s", dev_socket=self.socket)
        accepted = self.say("task-2", "追问：再做一次 CREATE_FILE")
        self.assertIn("已受理开发任务 #2", accepted)
        self.wait_status(2, {"completed"})
        self.assertEqual(self.wait_file("created.txt").count("fixture-session"), 2)
        self.assertEqual((self.workspace/"loaded-session").read_text(encoding="utf-8"), "fixture-session")

        with closing(connect(self.memory)) as db:
            remember(db, scope="fixture", kind="fact", key="日报时间", value="八点半", source="合成", now=10)
        self.assertIn("已退出开发模式", self.say("exit", "退出开发模式"))
        normal = self.say("memory-after-exit", "查记忆 日报时间")
        self.assertIn("八点半", normal)
        self.assertNotIn("已受理开发任务", normal)

    def test_pause_resume_and_qq_permission_decision_are_sanitized(self):
        self.say("enter", "开发模式")
        self.assertIn("已受理开发任务 #1", self.say("slow", "请执行 SLOW 合成任务"))
        time.sleep(0.15)
        running = self.say("status1", "进度")
        self.assertIn("正在运行", running)
        self.assertIn("已请求暂停", self.say("pause", "暂停"))
        self.assertIn(self.wait_status(1, {"paused", "cancelled", "unknown"}, timeout=5), {"paused", "cancelled", "unknown"})
        self.assertIn("已受理开发任务", self.say("resume", "继续"))

        self.assertIn("已受理开发任务", self.say("permission", "请执行 NEED_PERMISSION 合成任务"))
        end = time.time() + 4
        waiting = ""
        attempt = 0
        while time.time() < end:
            attempt += 1
            waiting = self.say(f"status-permission-{attempt}", "进度") or ""
            if "等待确认" in waiting:
                break
            time.sleep(0.05)
        self.assertIn("等待确认", waiting)
        self.assertIn("运行合成写入命令", waiting)
        self.assertIn("已隐藏密钥", waiting)
        self.assertNotIn("abcdef123456", waiting)
        self.assertIn("已允许", self.say("allow", "允许"))
        self.assertEqual(self.wait_file("permission.txt"), "approved")
        self.assertIn("确认后的合成写入完成", self.say("result-permission", "结果"))

    def test_inactive_messages_stay_on_normal_route_and_secret_is_not_forwarded(self):
        with closing(connect(self.memory)) as db:
            remember(db, scope="fixture", kind="fact", key="日报时间", value="八点", source="合成", now=10)
        self.assertIn("八点", self.say("memory", "查记忆 日报时间"))
        self.assertIn("已进入开发模式", self.say("enter", "进入开发模式"))
        secret = self.say("secret", "请保存 sk-abcdefghijklmnopqrstuvwxyz")
        self.assertIn("可能有密钥", secret)
        with closing(sqlite3.connect(self.state)) as db:
            count = db.execute("SELECT count(*) FROM dev_task").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
