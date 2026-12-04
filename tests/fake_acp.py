"""Scriptable fake ACP server for tests: newline-delimited JSON-RPC over stdio.

Behaviors driven by prompt text:
  TOKEN:<value>     write token.txt containing the value, answer "token stored"
  RECALL            answer with the content of token.txt in the session workspace or "unknown"
  SLOW              emit "working" then hang until cancelled, answering nothing more
  DELAY:<secs>:<answer> wait secs, then answer <answer>
  CREATE:<name>:<content>   write the file, answer "created <name>"
  VIEW:<name>       answer "content of <name>: <actual file content>"
  JSON:<json>       answer exactly the given text
  otherwise         answer "echo:" plus the first 80 chars of the last text block
Session state persists in FAKE_ACP_STATE/<session-id>.json across restarts so
session/load genuinely restores prior history.
"""
import json
import os
from pathlib import Path
import re
import sys
import threading

STATE = Path(os.environ.get("FAKE_ACP_STATE", "/tmp/fake-acp-state"))
STATE.mkdir(parents=True, exist_ok=True)

sessions = {}
running = {}  # session_id -> {"cancelled": bool}
lock = threading.Lock()
write_lock = threading.Lock()


def send(message):
    with write_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def store(session_id, data):
    path = STATE / (session_id + ".json")
    tmp = STATE / (session_id + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def load(session_id):
    path = STATE / (session_id + ".json")
    if path.exists():
        try:
            return json.loads(path.read_text())
        except ValueError:
            return {"history": []}
    return {"history": []}


def answer(session_id, prompt_id, text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session_id,
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
    send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})


def run_prompt(prompt_id, params):
    session_id = params.get("sessionId", "")
    blocks = params.get("prompt") or []
    texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    images = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image"]
    text = texts[-1] if texts else ""
    cwd = sessions.get(session_id, {}).get("cwd", ".")
    data = load(session_id)
    data["history"] = data.get("history", []) + [{"role": "user", "text": text[-1500:], "images": len(images)}]
    store(session_id, data)
    with lock:
        for other in list(running.get(session_id, [])):
            if other["id"] != prompt_id and not other["done"]:
                other["cancelled"] = True
        entry = {"id": prompt_id, "cancelled": False, "done": False}
        running.setdefault(session_id, []).append(entry)

    def finish_cancelled():
        send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "cancelled"}})
        entry["done"] = True

    def handle():
        try:
            if "SLOW" in text and "只输出一个 JSON 对象" not in text:
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working "}}}})
                import time
                for _ in range(2400):
                    if entry["cancelled"]:
                        finish_cancelled()
                        return
                    time.sleep(0.25)
                entry["done"] = True
                return
            if entry["cancelled"]:
                finish_cancelled()
                return
            delayed_matches = re.findall(r"DELAY:([0-9.]+):([^\n]+)", text)
            delayed = delayed_matches[-1] if delayed_matches else None
            if delayed:
                import time
                delay = min(10.0, float(delayed[0]))
                end = time.monotonic() + delay
                while time.monotonic() < end:
                    if entry["cancelled"]:
                        finish_cancelled()
                        return
                    time.sleep(0.02)
                answer(session_id, prompt_id, delayed[1].strip())
            elif "只输出一个 JSON 对象" in text:
                import re as re_mod
                match = re_mod.search(r"新消息：(.*?)\n", text)
                msg = match.group(1) if match else ""
                if msg.startswith("SUPP:"):
                    answer(session_id, prompt_id, '{"kind":"supplement"}')
                elif msg.startswith("QUEST:"):
                    answer(session_id, prompt_id, '{"kind":"question","answer":"单独回答：' + msg[6:30] + '"}')
                else:
                    answer(session_id, prompt_id, '{"kind":"new_task"}')
            elif re.search(r"TOKEN:[A-Za-z0-9-]+", text):
                token = re.search(r"TOKEN:([A-Za-z0-9-]+)", text).group(1)
                Path(cwd, "token.txt").write_text(token)
                answer(session_id, prompt_id, "token stored")
            elif "RECALL" in text:
                path = Path(cwd, "token.txt")
                seen = any("TOKEN:" in h.get("text", "") or "quartz" in h.get("text", "") for h in data["history"][:-1])
                if path.exists() and seen:
                    answer(session_id, prompt_id, "the token is " + path.read_text())
                else:
                    answer(session_id, prompt_id, "unknown")
            elif re.search(r"CREATE:([A-Za-z0-9_.-]+):(\S+)", text):
                match = re.search(r"CREATE:([A-Za-z0-9_.-]+):(\S+)", text)
                name, content = match.group(1), match.group(2)
                Path(cwd, name.strip()).write_text(content.strip())
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": session_id, "update": {"sessionUpdate": "tool_call", "status": "completed",
                                                        "title": "write " + name.strip()}}})
                answer(session_id, prompt_id, "created " + name.strip())
            elif re.search(r"VIEW:([A-Za-z0-9_.-]+)", text):
                name = re.search(r"VIEW:([A-Za-z0-9_.-]+)", text).group(1)
                path = Path(cwd, name)
                body = path.read_text() if path.exists() else "<missing>"
                answer(session_id, prompt_id, "content of " + name + ": " + body)
            elif "ACP_ERROR_RATE_LIMIT" in text.split("本人当前消息：\n", 1)[-1]:
                send({"jsonrpc": "2.0", "id": prompt_id, "error": {
                    "code": -32010,
                    "message": "Protocol or application error",
                    "data": "Reached free model rate limit. Your limit will reset in 2 hours 12 minutes."}})
            elif "ACP_ERROR_GENERIC" in text.split("本人当前消息：\n", 1)[-1]:
                send({"jsonrpc": "2.0", "id": prompt_id, "error": {
                    "code": -32010,
                    "message": "Protocol or application error"}})
            elif "EMPTY_REPLY" in text.split("本人当前消息：\n", 1)[-1]:
                send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})
            elif "CANCELLED_PROMPT" in text.split("本人当前消息：\n", 1)[-1]:
                send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "cancelled"}})
            elif re.search(r"JSON:", text):
                answer(session_id, prompt_id, text.split("JSON:", 1)[1].strip())
            else:
                note = ""
                if images:
                    note = "[saw %d image(s)] " % len(images)
                answer(session_id, prompt_id, note + "echo:" + text[-80:].replace("\n", " "))
        finally:
            entry["done"] = True

    threading.Thread(target=handle, daemon=True).start()


def main():
    counter = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method = message.get("method", "")
        ident = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": ident, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True}},
                "agentInfo": {"name": "fake-acp", "version": "3000.15.14"}}})
        elif method == "session/new":
            counter += 1
            session_id = "fake-session-%d" % counter
            sessions[session_id] = {"cwd": params.get("cwd", ".")}
            store(session_id, {"history": [], "mcpServers": params.get("mcpServers", [])})
            send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": session_id}})
        elif method == "session/load":
            session_id = params.get("sessionId", "")
            if (STATE / (session_id + ".json")).exists():
                sessions[session_id] = {"cwd": params.get("cwd", ".")}
                data = load(session_id)
                data["mcpServers"] = params.get("mcpServers", [])
                store(session_id, data)
                send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": session_id}})
            else:
                send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "no such session"}})
        elif method == "session/prompt":
            run_prompt(ident, params)
        elif method == "session/cancel":
            session_id = params.get("sessionId", "")
            with lock:
                for entry in running.get(session_id, []):
                    if not entry["done"]:
                        entry["cancelled"] = True
        elif method == "session/request_permission" or method.endswith("permission"):
            pass


if __name__ == "__main__":
    main()
