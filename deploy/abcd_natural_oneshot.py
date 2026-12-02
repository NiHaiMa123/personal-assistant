"""Real-model synthetic A-D conversation drill without touching production state."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import socketserver
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assistant_cli.__main__ import connect
from assistant_cli import agent_runtime, memory_ops, tasks
from assistant_cli.agent_runtime import Runtime
from assistant_cli.qq_chat import Conversation, Handler, request


def wait_answer(runtime, session, answer):
    while isinstance(answer, dict) and type(answer.get("pending_turn")) is int:
        answer = runtime.wait_for_turn(session, answer["pending_turn"], 90)
    if not isinstance(answer, str) or not answer.strip():
        raise SystemExit("real model returned no answer")
    return answer


def main():
    cli = os.environ.get("PA_ABCD_DEVIN", "/var/lib/pa-abcd-dev/work/cli-3000.15.14/bin/devin")
    credential_source = Path(os.environ.get("PA_ABCD_DEVIN_CREDENTIAL", "/run/credentials/pa-abcd-worker.service/devin"))
    if not Path(cli).is_file() or not credential_source.is_file():
        raise SystemExit("provider_error: synthetic Devin CLI or ephemeral credential is unavailable")

    def test_config(workspace=None, selected=None):
        return "devin", {"binary": cli, "model": "swe-2-high"}
    agent_runtime.config = test_config

    with tempfile.TemporaryDirectory(prefix="pa-abcd-natural-") as folder:
        root = Path(folder)
        state = root/"agent-state"; state.mkdir()
        memory = root/"memory.sqlite"
        profile = root/"profile.sqlite"
        public = root/"public.sqlite"
        taskdb = root/"tasks.sqlite"
        with closing(connect(memory)): pass
        with closing(connect(profile)): pass
        raw = sqlite3.connect(taskdb); raw.row_factory = sqlite3.Row
        tasks.init(raw); raw.close()

        credentials = root/"credentials"; credentials.mkdir()
        (credentials/"devin-login").symlink_to(credential_source)
        os.environ["CREDENTIALS_DIRECTORY"] = str(credentials)

        agent_socket = root/"agent.sock"
        chat_socket = root/"chat.sock"
        runtime = Runtime(state)
        agent_server = socketserver.ThreadingUnixStreamServer(str(agent_socket), agent_runtime.Handler)
        agent_server.runtime = runtime
        agent_thread = threading.Thread(target=agent_server.serve_forever, daemon=True)
        agent_thread.start()

        conversation = Conversation(cli, public)
        conversation.agent_socket = str(agent_socket)
        conversation.memory_db = memory
        conversation.profile_db = profile
        conversation.task_db = taskdb
        conversation.owner_scope = "synthetic-abcd"
        os.environ["PA_OWNER_TOOLS_SOCKET"] = str(chat_socket)
        chat_server = socketserver.ThreadingUnixStreamServer(str(chat_socket), Handler)
        chat_server.gateway_uid = os.getuid()
        chat_server.conversation = conversation
        chat_server.turn_lock = threading.Lock()
        chat_thread = threading.Thread(target=chat_server.serve_forever, daemon=True)
        chat_thread.start()

        def send(session, text, label):
            mid = "abcd-natural-" + label + "-" + secrets.token_hex(4)
            try:
                answer = request(session, text, str(chat_socket), message_id=mid)
            except (OSError, ValueError) as exc:
                raise SystemExit("provider_error: model socket failed: " + type(exc).__name__) from exc
            if isinstance(answer, dict):
                answer = wait_answer(runtime, session, answer)
            if answer in ("SWE-2 暂时限流了，请稍后再发。", "devin 暂时限流，请稍后再发。"):
                raise SystemExit("rate_limit: real model was rate limited")
            print(f"{label}: {answer}")
            return answer

        try:
            first = "ab"*32
            send(first, "以后周二下午我一般先整理阳台，记住这个长期安排。", "write-preference")
            time.sleep(0.2)
            with closing(connect(memory)) as db:
                rows = memory_ops.search(db, scope="synthetic-abcd", query="大扫除 安排", now=int(time.time()), limit=5)
            if not any("周二" in row["value"] and "整理阳台" in row["value"] for row in rows):
                raise SystemExit("memory preference was not written: " + json.dumps(rows, ensure_ascii=False))

            second = "cd"*32
            recall = send(second, "我想安排一次大扫除，应该选或避开哪个时间？用你知道的我的习惯回答，别联网。", "recall-paraphrase")
            if "周二" not in recall or "下午" not in recall:
                raise SystemExit("cross-session paraphrase recall did not use the memory")

            token = "蓝伞" + secrets.token_hex(2)
            forget_session = "ef"*32
            send(forget_session, "请记住，我的合成验收暗号是" + token + "。", "write-fact")
            time.sleep(0.2)
            with closing(sqlite3.connect(memory)) as db:
                before = db.execute("SELECT count(*) FROM memory WHERE forgotten IS NULL AND instr(value,?)", (token,)).fetchone()[0]
            if before != 1:
                raise SystemExit(f"one source message produced {before} active copies of the same fact")
            send(forget_session, "忘掉刚才那个合成验收暗号，不要再使用。", "forget")
            after = send(forget_session, "我刚才的合成验收暗号是什么？如果你已经忘记，直接说不知道。", "after-forget")
            if token in after:
                raise SystemExit("same-conversation answer reused a forgotten fact")
            with closing(sqlite3.connect(memory)) as db:
                active = db.execute("SELECT count(*) FROM memory WHERE forgotten IS NULL AND instr(value,?)", (token,)).fetchone()[0]
            if active:
                raise SystemExit("forgotten fact remains active in SQLite")
            with closing(sqlite3.connect(state/"turns.sqlite")) as db:
                resets = db.execute("SELECT count(*) FROM turn WHERE session=? AND state='reset'", (forget_session,)).fetchone()[0]
            if not resets:
                raise SystemExit("forget did not reset future native-session history")
            print("abcd-natural oneshot passed: paraphrased cross-session memory and same-conversation forgetting")
        finally:
            chat_server.shutdown(); chat_server.server_close()
            agent_server.shutdown(); agent_server.server_close()
            runtime.close()


if __name__ == "__main__":
    main()
