"""Owner-only persistent Devin CLI session control for the paired QQ chat.

The service speaks to Devin through ACP stdio. QQ text is never placed in
process arguments; it is sent as JSON-RPC prompt content. State is local SQLite
and is not part of the Git repository.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
from queue import SimpleQueue
from uuid import uuid4

from .owner_mcp_server import acp_server_config

MODEL_ID = "swe-2-1-max"
VALIDATED_BUILD = "3000.15.14"
SOCKET = "/run/pa-qq-devin/dev.sock"
MAX_TEXT_BYTES = 4000
MAX_UNFINISHED = 8
ACP_LINE_LIMIT = 1024 * 1024

ENTER_COMMANDS = {"开发模式", "进入开发模式", "开始开发"}
EXIT_COMMANDS = {"退出开发模式", "结束开发", "退出开发"}
CONTROL_COMMANDS = {
    "进度": "status", "开发进度": "status", "状态": "status", "开发状态": "status",
    "结果": "result", "开发结果": "result", "最近结果": "result",
    "暂停": "pause", "暂停开发": "pause",
    "继续": "resume", "继续开发": "resume",
    "允许": "allow", "同意": "allow",
    "拒绝": "deny", "不同意": "deny",
}
STATUS_LABELS = {
    "queued": "排队中", "running": "正在运行", "waiting_input": "等待确认",
    "pausing": "正在暂停", "paused": "已暂停", "completed": "已完成",
    "failed": "失败", "rate_limited": "限流", "cancelled": "已取消",
    "unknown": "结果待核对",
}

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
    re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|github_pat|xox[baprs])-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"(?i)\b(api[_-]?key|token|access[_-]?token|auth[_-]?token|secret|password)\s*[:=]\s*[^\s,;]{6,}"),
    re.compile(r"://[^\s/:]+:[^\s/@]+@"),
]


def contains_secret(text):
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


def redact(text, limit=900):
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[已隐藏密钥]", text)
    text = "\n".join(line for line in
        (re.sub(r"[ \t\r\f\v]+", " ", part).strip() for part in text.splitlines()) if line)
    if len(text.encode("utf-8")) > limit:
        text = text.encode("utf-8")[:max(0, limit - 12)].decode("utf-8", "ignore") + "…"
    return text


def valid_message_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 256 and not any(ord(c) < 32 for c in value)


def valid_session_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 128 and re.fullmatch(r"[A-Za-z0-9_.:-]+", value) is not None


def _json_line(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


class AcpError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message or "acp_error")
        self.code = code


class PendingCall:
    def __init__(self):
        self.ready = threading.Event()
        self.message = None


class AcpClient:
    """Small newline-delimited JSON-RPC client for one Devin ACP subprocess."""

    def __init__(self, binary, workspace, data_home, on_notification, on_request, on_close,
                 model=MODEL_ID, new_session_group=False, extra_env=None):
        self.binary = binary
        self.workspace = workspace
        self.data_home = data_home
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_close = on_close
        self.model = model
        self.new_session_group = new_session_group
        self.extra_env = dict(extra_env or {})
        self.proc = None
        self.next_id = 1
        self.pending = {}
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.reader = None
        self.closed = False

    def _environment(self):
        env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TMPDIR")
               if key in os.environ}
        state = self.data_home/"state"
        cache = self.data_home/"cache"
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        env.update(NO_COLOR="1", TERM="dumb", XDG_DATA_HOME=str(self.data_home/"data"),
                   XDG_STATE_HOME=str(state), XDG_CACHE_HOME=str(cache))
        env.pop("WINDSURF_API_KEY", None)
        env.pop("DEVIN_API_KEY", None)
        env.update(self.extra_env)
        return env

    def start(self):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            self.closed = False
            (self.data_home/"data").mkdir(mode=0o700, parents=True, exist_ok=True)
            self.proc = subprocess.Popen(
                [str(self.binary), "acp", "--model", self.model],
                cwd=str(self.workspace), env=self._environment(), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                start_new_session=self.new_session_group)
            self.reader = threading.Thread(target=self._read_loop, name="pa-devin-acp-reader", daemon=True)
            self.reader.start()
        result = self.call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "pa-qq-devin", "title": "Personal Assistant QQ control", "version": "1"},
        }, timeout=10)
        if result.get("protocolVersion") != 1:
            raise AcpError("unsupported_acp_version")
        info = result.get("agentInfo") or {}
        if info.get("version") != VALIDATED_BUILD:
            raise AcpError("cli_version_changed")
        capabilities = result.get("agentCapabilities") or {}
        if capabilities.get("loadSession") is not True:
            raise AcpError("acp_load_session_unavailable")

    def _write(self, obj):
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise AcpError("acp_not_running")
        with self.write_lock:
            proc.stdin.write(_json_line(obj))
            proc.stdin.flush()

    def request(self, method, params):
        with self.lock:
            ident = self.next_id
            self.next_id += 1
            pending = PendingCall()
            self.pending[ident] = pending
        try:
            self._write({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        except Exception:
            with self.lock:
                self.pending.pop(ident, None)
            raise
        return ident, pending

    def wait(self, pending, timeout):
        if not pending.ready.wait(timeout):
            raise TimeoutError("acp_timeout")
        message = pending.message or {}
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            msg = str(error.get("message") or "acp_error")
            data = error.get("data")
            detail = ""
            if isinstance(data, str):
                detail = data
            elif isinstance(data, dict):
                for key in ("message", "detail", "reason", "error"):
                    if data.get(key):
                        detail = str(data[key])
                        break
            if detail:
                msg = redact(f"{msg}: {detail}", 240)
            raise AcpError(msg, error.get("code"))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def call(self, method, params, timeout=10):
        _, pending = self.request(method, params)
        return self.wait(pending, timeout)

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, ident, result):
        try:
            self._write({"jsonrpc": "2.0", "id": ident, "result": result})
            return True
        except (AcpError, OSError, BrokenPipeError):
            return False

    def reject_request(self, ident, message="unsupported client method"):
        try:
            self._write({"jsonrpc": "2.0", "id": ident,
                         "error": {"code": -32601, "message": message}})
        except (AcpError, OSError, BrokenPipeError):
            pass

    def _read_loop(self):
        try:
            stream = self.proc.stdout
            while True:
                line = stream.readline(ACP_LINE_LIMIT + 2)
                if not line:
                    break
                if len(line) > ACP_LINE_LIMIT:
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    self.on_request(self, message)
                elif "method" in message:
                    self.on_notification(message)
                elif "id" in message:
                    with self.lock:
                        pending = self.pending.pop(message["id"], None)
                    if pending is not None:
                        pending.message = message
                        pending.ready.set()
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                pending = list(self.pending.values())
                self.pending.clear()
            for item in pending:
                item.message = {"error": {"code": -32099, "message": "acp_connection_closed"}}
                item.ready.set()
            self.on_close()

    def close(self):
        self.closed = True
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


class DevController:
    def __init__(self, binary, workspace, state_db, *, now=time.time):
        self.binary = self._checked_binary(binary)
        self.workspace = self._checked_workspace(workspace)
        self.state_db = Path(state_db).resolve()
        self.state_db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.now = now
        self.lock = threading.RLock()
        self.session_lock = threading.Lock()
        self.db = sqlite3.connect(self.state_db, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self._init_db()
        self.session_id = self._meta("session_id")
        self.session_active = False
        self.client = AcpClient(self.binary, self.workspace, self.state_db.parent/"devin-cli",
                                self._notification, self._agent_request, self._client_closed)
        self.dispatch_queue = SimpleQueue()
        self.stop_dispatch = False
        self.dispatcher = threading.Thread(target=self._dispatch_loop, name="pa-devin-dispatch", daemon=True)
        self.dispatcher.start()
        self.message_buffers = {}
        self.latest_agent = self._meta("latest_agent") or ""
        self.closing = False
        self._recover()

    @staticmethod
    def _checked_binary(binary):
        path = Path(binary).resolve()
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("fixed Devin CLI binary is missing or not executable")
        return path

    @staticmethod
    def _checked_workspace(workspace):
        path = Path(workspace).resolve()
        if str(path) == "/" or len(path.parts) < 3:
            raise ValueError("workspace must be a dedicated non-root directory")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.is_dir():
            raise ValueError("workspace is not a directory")
        return path

    def _init_db(self):
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS dev_message(
                message_id TEXT PRIMARY KEY, op TEXT NOT NULL, received INTEGER NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS dev_task(
                task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL UNIQUE,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                created INTEGER NOT NULL,
                updated INTEGER NOT NULL,
                stop_reason TEXT,
                error TEXT,
                result TEXT,
                acp_message_id TEXT)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS dev_event(
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                ts INTEGER NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS dev_permission(
                permission_id TEXT PRIMARY KEY,
                task_id INTEGER,
                acp_request_id TEXT NOT NULL,
                tool_title TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT NOT NULL,
                options TEXT NOT NULL,
                status TEXT NOT NULL,
                created INTEGER NOT NULL,
                decided INTEGER)""")
        try:
            os.chmod(self.state_db, 0o600)
        except OSError:
            pass

    def _recover(self):
        now = int(self.now())
        with self.lock, self.db:
            unknown = self.db.execute("""UPDATE dev_task SET status='unknown', updated=?, error='controller_restarted'
                WHERE status IN ('running','waiting_input','pausing')""", (now,)).rowcount
            self.db.execute("""UPDATE dev_permission SET status='expired', decided=?
                WHERE status='pending'""", (now,))
            rows = self.db.execute("SELECT task_id FROM dev_task WHERE status='queued' ORDER BY task_id").fetchall()
        for row in rows:
            self.dispatch_queue.put(row["task_id"])
        if unknown:
            self._event(None, "recovery", f"控制器重启后有 {unknown} 个任务结果待核对。")

    def close(self):
        self.closing = True
        self.stop_dispatch = True
        self.client.close()
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    def _meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key, value):
        self.db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    def _claim(self, message_id, op, now):
        return self.db.execute("INSERT OR IGNORE INTO dev_message VALUES(?,?,?)",
                               (message_id, op, now)).rowcount == 1

    def _event(self, task_id, kind, text, now=None):
        if self.closing:
            return
        text = redact(text, 1200)
        if not text:
            return
        with self.lock, self.db:
            if self.closing:
                return
            self.db.execute("INSERT INTO dev_event VALUES(NULL,?,?,?,?)",
                            (task_id, int(now if now is not None else self.now()), kind, text))
            self.db.execute("""DELETE FROM dev_event WHERE event_id NOT IN(
                SELECT event_id FROM dev_event ORDER BY event_id DESC LIMIT 500)""")

    def _update_task(self, task_id, status=None, **fields):
        if self.closing:
            return
        sets = ["updated=?"]
        values = [int(self.now())]
        if status is not None:
            sets.append("status=?")
            values.append(status)
        for key, value in fields.items():
            sets.append(f"{key}=?")
            values.append(value)
        values.append(task_id)
        with self.lock, self.db:
            if not self.closing:
                self.db.execute(f"UPDATE dev_task SET {','.join(sets)} WHERE task_id=?", values)

    def _task(self, task_id):
        with self.lock:
            return self.db.execute("SELECT * FROM dev_task WHERE task_id=?", (task_id,)).fetchone()

    def _active_task(self):
        with self.lock:
            return self.db.execute("""SELECT * FROM dev_task
                WHERE status IN ('running','waiting_input','pausing') ORDER BY task_id LIMIT 1""").fetchone()

    def _unfinished_count(self):
        with self.lock:
            return self.db.execute("""SELECT count(*) FROM dev_task
                WHERE status IN ('queued','running','waiting_input','pausing')""").fetchone()[0]

    def mode(self):
        return {"active": self._meta("dev_mode") == "1", "reply": None}

    def route(self, request):
        now = int(self.now())
        message_id = request.get("message_id")
        text = request.get("text")
        if not valid_message_id(message_id) or not isinstance(text, str):
            return {"routed": False, "reply": None}
        text = text.strip()
        if not text or len(text.encode("utf-8")) > 16384:
            return {"routed": False, "reply": None}
        with self.lock, self.db:
            if not self._claim(message_id, "route", now):
                return {"routed": True, "reply": None, "duplicate": True}
        if contains_secret(text):
            return {"routed": True, "reply": "这条消息里可能有密钥。请删去密钥后再发。"}
        active = self._meta("dev_mode") == "1"
        if text in ENTER_COMMANDS:
            reply = self._enter()
        elif not active:
            return {"routed": False, "reply": None}
        elif text in EXIT_COMMANDS:
            reply = self._exit()
        elif text in CONTROL_COMMANDS:
            reply = self._control(CONTROL_COMMANDS[text], message_id)
        else:
            reply = self._submit(message_id, text)
        return {"routed": True, "reply": reply}

    def _enter(self):
        with self.lock, self.db:
            already = self._meta("dev_mode") == "1"
            self._set_meta("dev_mode", "1")
        if already:
            return "已在开发模式。发“进度”查看任务，发“退出开发模式”返回普通聊天。"
        return ("已进入开发模式。普通文字会按顺序发给固定的持久 Devin CLI 会话。"
                "可发“进度”“结果”“暂停”“继续”；发“退出开发模式”返回普通聊天。")

    def _exit(self):
        with self.lock, self.db:
            self._set_meta("dev_mode", "0")
            running = self.db.execute("""SELECT count(*) FROM dev_task
                WHERE status IN ('queued','running','waiting_input','pausing')""").fetchone()[0]
        suffix = "仍有任务在后台运行，重新进入后可查看。" if running else "没有后台任务。"
        return "已退出开发模式，恢复普通聊天。" + suffix

    def _control(self, action, message_id):
        if action == "status":
            return self.status_text()
        if action == "result":
            return self.result_text()
        if action == "pause":
            return self.pause()
        if action == "resume":
            return self.resume(message_id)
        if action in ("allow", "deny"):
            return self.decide(action == "allow")
        return "无法识别的开发控制命令。"

    def _submit(self, message_id, text):
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return "这条开发指令太长，请分成几条发。"
        if self._unfinished_count() >= MAX_UNFINISHED:
            return "未完成开发任务太多。请先查看进度，等一部分完成或暂停后再发。"
        now = int(self.now())
        prompt = ("这是本人通过 QQ 发来的开发指令。只能在当前工作区内工作；不要读取、复制、提交或输出凭证、私钥、"
                  "生产数据库、聊天记录或 CLI 会话记录；不要推送或部署，除非本人在指令中明确要求。"
                  "需要确认时等待本人决定。指令原文：\n" + text)
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO dev_task VALUES(NULL,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                                  (message_id, prompt, "queued", now, now))
            task_id = cur.lastrowid
        self._event(task_id, "user", text, now)
        self.dispatch_queue.put(task_id)
        return f"已受理开发任务 #{task_id}。它会进入同一个 Devin 会话；发“进度”可查看状态。"

    def _dispatch_loop(self):
        while not self.stop_dispatch:
            task_id = self.dispatch_queue.get()
            if self.stop_dispatch:
                return
            try:
                self._start_prompt(task_id)
            except Exception as exc:
                self._update_task(task_id, "failed", error=type(exc).__name__)
                self._event(task_id, "error", "启动 Devin CLI 失败：" + type(exc).__name__)

    def _ensure_session(self):
        with self.session_lock:
            self.client.start()
            if self.session_active:
                return
            params = {"cwd": str(self.workspace),
                      "mcpServers": [acp_server_config(hashlib.sha256(b"devin-development").hexdigest(), Path(__file__).resolve().parents[1])]}
            if self.session_id and valid_session_id(self.session_id):
                try:
                    self.client.call("session/load", {"sessionId": self.session_id, **params}, timeout=45)
                    self.session_active = True
                    return
                except (AcpError, TimeoutError, OSError) as exc:
                    self._event(None, "error", "原 Devin 会话恢复失败，未自动改用新会话。")
                    raise AcpError("saved_session_unavailable") from exc
            result = self.client.call("session/new", params, timeout=30)
            session_id = result.get("sessionId")
            if not valid_session_id(session_id):
                raise AcpError("invalid_session_id")
            with self.lock, self.db:
                self._set_meta("session_id", session_id)
            self.session_id = session_id
            self.session_active = True
            self._event(None, "session", "已创建并保存 Devin 会话标识。")

    def _start_prompt(self, task_id):
        row = self._task(task_id)
        if row is None or row["status"] not in ("queued", "running"):
            if row is not None and row["status"] == "pausing":
                self._update_task(task_id, "paused", stop_reason="cancelled")
            return
        self._ensure_session()
        row = self._task(task_id)
        if row["status"] != "queued":
            return
        self._update_task(task_id, "running")
        try:
            _, pending = self.client.request("session/prompt", {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": row["prompt"]}],
            })
        except (AcpError, OSError) as exc:
            self._update_task(task_id, "unknown", error="prompt_send_unknown")
            self._event(task_id, "error", "指令可能已送达但结果不明，未自动重发。")
            return
        waiter = threading.Thread(target=self._wait_prompt, args=(task_id, pending),
                                  name=f"pa-devin-wait-{task_id}", daemon=True)
        waiter.start()

    def _wait_prompt(self, task_id, pending):
        try:
            result = self.client.wait(pending, timeout=None)
        except TimeoutError:
            self._update_task(task_id, "unknown", error="prompt_response_timeout")
            return
        except AcpError as exc:
            message = str(exc)
            status = "rate_limited" if re.search(r"rate[ _-]?limit|too many requests|resource[_ ]exhausted|\b429\b", message, re.I) else "failed"
            if "acp_connection_closed" in message:
                status = "unknown"
            self._update_task(task_id, status, error=redact(message, 240))
            self._event(task_id, "error", "Devin 返回错误：" + redact(message, 500))
            return
        row = self._task(task_id)
        if row is None:
            return
        stop = result.get("stopReason") if isinstance(result, dict) else None
        with self.lock:
            latest = self.latest_agent
        if stop == "end_turn" or stop is None:
            self._update_task(task_id, "completed", stop_reason=stop or "end_turn", result=redact(latest, 2400),
                              acp_message_id=result.get("messageId") if isinstance(result, dict) else None)
            self._event(task_id, "result", latest or "本轮结束，没有可摘取的文字结果。")
        elif stop == "cancelled":
            paused = row["status"] in ("pausing", "paused")
            self._update_task(task_id, "paused" if paused else "cancelled", stop_reason=stop,
                              result=redact(latest, 2400))
            self._event(task_id, "status", "已暂停，可发“继续”让同一会话接着做。" if paused else "本轮已取消。")
        elif stop in ("max_tokens", "max_turn_requests", "refusal"):
            self._update_task(task_id, "failed", stop_reason=stop, result=redact(latest, 2400))
            self._event(task_id, "error", "Devin 停止原因：" + stop)
        else:
            self._update_task(task_id, "failed", stop_reason=redact(str(stop), 80), result=redact(latest, 2400))
            self._event(task_id, "error", "Devin 停止原因不明：" + redact(str(stop), 120))

    def _client_closed(self):
        if self.closing or self.client.closed:
            return
        self.session_active = False
        now = int(self.now())
        with self.lock, self.db:
            rows = self.db.execute("""SELECT task_id FROM dev_task
                WHERE status IN ('running','waiting_input','pausing')""").fetchall()
            for row in rows:
                self.db.execute("""UPDATE dev_task SET status='unknown', updated=?, error='connection_lost'
                    WHERE task_id=?""", (now, row["task_id"]))
            self.db.execute("UPDATE dev_permission SET status='expired', decided=? WHERE status='pending'", (now,))
        if rows:
            self._event(None, "error", "Devin 连接中断；运行中的动作结果待核对，未自动重发。")

    def _current_or_latest_task(self):
        with self.lock:
            row = self._active_task()
            if row:
                return row
            return self.db.execute("SELECT * FROM dev_task ORDER BY task_id DESC LIMIT 1").fetchone()

    def _notification(self, message):
        if message.get("method") != "session/update":
            return
        params = message.get("params") or {}
        if self.session_id and params.get("sessionId") not in (None, self.session_id):
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        task = self._active_task() or self._current_or_latest_task()
        task_id = task["task_id"] if task else None
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else ""
            if isinstance(text, str) and text:
                mid = str(update.get("messageId") or "default")
                combined = self.message_buffers.get(mid, "") + text
                self.message_buffers[mid] = combined[-8000:]
                self.latest_agent = redact(self.message_buffers[mid], 2400)
                with self.lock, self.db:
                    self._set_meta("latest_agent", self.latest_agent)
                self._event(task_id, "progress", "回复中：" + self.latest_agent[-500:])
        elif kind == "agent_message":
            content = update.get("content") or []
            parts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
            if parts:
                self.latest_agent = redact("".join(parts), 2400)
                with self.lock, self.db:
                    self._set_meta("latest_agent", self.latest_agent)
        elif kind in ("tool_call", "tool_call_update"):
            status = update.get("status")
            title = update.get("title") or update.get("name") or "工具操作"
            detail = redact(title, 260)
            if status:
                detail += "：" + redact(str(status), 40)
            self._event(task_id, "tool", detail)
        elif kind == "plan":
            entries = update.get("entries") or []
            if entries:
                first = entries[0]
                self._event(task_id, "progress", "计划：" + redact(first.get("content", ""), 260))
        elif kind == "plan_update":
            entries = update.get("entries") or []
            if entries:
                current = next((e for e in entries if e.get("status") in ("in_progress", "pending")), entries[0])
                self._event(task_id, "progress", "计划：" + redact(current.get("content", ""), 260))
        elif kind == "notice":
            self._event(task_id, "notice", redact((update.get("title") or "") + " " + (update.get("description") or ""), 500))

    def _permission_detail(self, params):
        tool = params.get("toolCall") or {}
        title = redact(tool.get("title") or tool.get("name") or "未命名操作", 220)
        kind = redact(str(tool.get("kind") or "other"), 40)
        parts = []
        locations = tool.get("locations") or []
        if isinstance(locations, list) and locations:
            paths = []
            for item in locations[:4]:
                path = item.get("path") if isinstance(item, dict) else None
                if isinstance(path, str):
                    if path.startswith(str(self.workspace)):
                        path = "<工作区>" + path[len(str(self.workspace)):]
                    paths.append(path)
            if paths:
                parts.append("位置：" + "、".join(redact(p, 120) for p in paths))
        raw = tool.get("rawInput")
        if raw is not None:
            parts.append("输入摘要：" + redact(raw, 500))
        return title, kind, "\n".join(parts) or "没有更多可展示的输入细节。"

    def _agent_request(self, client, message):
        method = message.get("method")
        ident = message.get("id")
        if method != "session/request_permission":
            client.reject_request(ident)
            return
        params = message.get("params") or {}
        if self.session_id and params.get("sessionId") not in (None, self.session_id):
            client.respond(ident, {"outcome": {"outcome": "cancelled"}})
            return
        task = self._active_task() or self._current_or_latest_task()
        task_id = task["task_id"] if task else None
        title, kind, detail = self._permission_detail(params)
        options = params.get("options") or []
        safe_options = []
        for option in options[:6]:
            if isinstance(option, dict):
                safe_options.append({"optionId": str(option.get("optionId") or ""),
                                     "name": redact(option.get("name") or "", 120),
                                     "kind": str(option.get("kind") or "")})
        permission_id = uuid4().hex
        now = int(self.now())
        with self.lock, self.db:
            self.db.execute("INSERT INTO dev_permission VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                            (permission_id, task_id, json.dumps(ident), title, kind, detail,
                             json.dumps(safe_options, ensure_ascii=False), "pending", now))
            if task_id:
                self.db.execute("UPDATE dev_task SET status='waiting_input', updated=? WHERE task_id=? AND status='running'",
                                (now, task_id))
        self._event(task_id, "permission", "需要确认：" + title + "\n" + detail)

    def decide(self, allow):
        with self.lock:
            row = self.db.execute("""SELECT * FROM dev_permission WHERE status='pending'
                ORDER BY created,permission_id LIMIT 1""").fetchone()
        if row is None:
            return "当前没有等待确认的开发操作。"
        try:
            options = json.loads(row["options"])
        except ValueError:
            options = []
        wanted = "allow_once" if allow else "reject_once"
        fallback = "allow_always" if allow else "reject_always"
        choice = next((o for o in options if o.get("kind") == wanted), None)
        if choice is None and not any(o.get("kind") == wanted for o in options):
            choice = next((o for o in options if o.get("kind") == fallback), None)
        if choice is None and options and len(options) == 1:
            choice = options[0]
        if choice is None or not choice.get("optionId"):
            return "这个确认请求没有可安全选择的" + ("允许" if allow else "拒绝") + "选项；请发“暂停”中断。"
        ident = json.loads(row["acp_request_id"])
        ok = self.client.respond(ident, {"outcome": {"outcome": "selected", "optionId": choice["optionId"]}})
        now = int(self.now())
        with self.lock, self.db:
            self.db.execute("UPDATE dev_permission SET status=?, decided=? WHERE permission_id=?",
                            ("answered" if ok else "expired", now, row["permission_id"]))
            if row["task_id"] and ok:
                self.db.execute("""UPDATE dev_task SET status='running', updated=?
                    WHERE task_id=? AND status='waiting_input'""", (now, row["task_id"]))
        if not ok:
            return "确认请求已过期或 Devin 连接中断；这次操作结果待核对。"
        return ("已允许这次操作。" if allow else "已拒绝这次操作。") + "Devin 会在同一会话中继续处理。"

    def pause(self):
        rows = []
        with self.lock, self.db:
            rows = self.db.execute("""SELECT task_id FROM dev_task
                WHERE status IN ('queued','running','waiting_input') ORDER BY task_id""").fetchall()
            now = int(self.now())
            for row in rows:
                self.db.execute("UPDATE dev_task SET status='pausing', updated=? WHERE task_id=?", (now, row["task_id"]))
        if not rows:
            return "当前没有正在运行或排队的开发任务。"
        try:
            self.client.notify("session/cancel", {"sessionId": self.session_id})
        except (AcpError, OSError):
            for row in rows:
                self._update_task(row["task_id"], "unknown", error="cancel_send_unknown")
            return "暂停请求的结果不明，请稍后发“进度”核对。"
        return "已请求暂停当前执行；确认停下后，发“继续”会让同一个 Devin 会话接着做。"

    def resume(self, message_id):
        with self.lock:
            running = self.db.execute("""SELECT count(*) FROM dev_task
                WHERE status IN ('queued','running','waiting_input','pausing')""").fetchone()[0]
            paused = self.db.execute("""SELECT count(*) FROM dev_task WHERE status='paused'""").fetchone()[0]
        if running:
            return "开发任务已经在运行或排队。"
        if not paused:
            return "没有已暂停的开发任务。"
        return self._submit(message_id + ":resume", "请从当前工作区和上一个中断点继续完成刚才的开发任务；先核对已发生的改动，避免重复执行。")

    def _latest_event(self, task_id=None):
        with self.lock:
            if task_id is None:
                return self.db.execute("SELECT * FROM dev_event ORDER BY event_id DESC LIMIT 1").fetchone()
            return self.db.execute("SELECT * FROM dev_event WHERE task_id=? OR task_id IS NULL ORDER BY event_id DESC LIMIT 1",
                                   (task_id,)).fetchone()

    def _pending_permission(self):
        with self.lock:
            return self.db.execute("""SELECT * FROM dev_permission WHERE status='pending'
                ORDER BY created,permission_id LIMIT 1""").fetchone()

    def status_text(self):
        if self._meta("dev_mode") != "1":
            return "不在开发模式。"
        with self.lock:
            counts = {r["status"]: r["n"] for r in self.db.execute(
                "SELECT status,count(*) AS n FROM dev_task GROUP BY status")}
            latest = self.db.execute("SELECT * FROM dev_task ORDER BY task_id DESC LIMIT 1").fetchone()
        lines = []
        session = self._meta("session_id")
        lines.append("开发模式已开启。" + ("已保存 Devin 会话。" if session else "Devin 会话将在首个任务创建。"))
        permission = self._pending_permission()
        if permission:
            lines.append("状态：等待确认")
            lines.append("操作：" + permission["tool_title"])
            if permission["detail"]:
                lines.append(permission["detail"])
            lines.append("回复“允许”或“拒绝”。")
        elif latest:
            label = STATUS_LABELS.get(latest["status"], latest["status"])
            lines.append(f"任务 #{latest['task_id']}：{label}")
            event = self._latest_event(latest["task_id"])
            if event and event["text"]:
                lines.append("最近：" + event["text"][-600:])
            if latest["status"] == "unknown":
                lines.append("这条动作结果不明，未自动重发；可发“继续”前先核对。")
        else:
            lines.append("还没有开发任务。")
        active = sum(counts.get(key, 0) for key in ("queued", "running", "waiting_input", "pausing"))
        if active:
            lines.append(f"未完成：{active} 个。")
        return redact("\n".join(lines), 1500)

    def result_text(self):
        with self.lock:
            row = self.db.execute("""SELECT * FROM dev_task WHERE result IS NOT NULL
                ORDER BY task_id DESC LIMIT 1""").fetchone()
        if row is None:
            return "还没有可读取的开发结果。\n" + self.status_text()
        label = STATUS_LABELS.get(row["status"], row["status"])
        return redact(f"任务 #{row['task_id']}（{label}）最近结果：\n{row['result']}", 1800)


class DevRequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        try:
            line = self.rfile.readline(32769)
            if len(line) > 32768:
                return
            request = json.loads(line)
            if not isinstance(request, dict):
                return
            op = request.get("op")
            controller = self.server.controller
            if op == "mode":
                response = controller.mode()
            elif op == "route":
                response = controller.route(request)
            elif op == "shutdown-check":
                response = {"ok": True}
            else:
                return
            self.wfile.write(_json_line(response))
        except (OSError, ValueError, sqlite3.Error):
            return


class DevUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def server_close(self):
        address = self.server_address
        super().server_close()
        if isinstance(address, str):
            try:
                Path(address).unlink()
            except OSError:
                pass


def request(endpoint, payload, timeout=4):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint)
        sock.sendall(_json_line(payload))
        with sock.makefile("rb") as stream:
            line = stream.readline(32769)
    if len(line) > 32768:
        raise ValueError("oversize dev control response")
    return json.loads(line)


def route_text(endpoint, message_id, text, timeout=4):
    return request(endpoint, {"op": "route", "message_id": message_id, "text": text}, timeout)


def dev_mode(endpoint, timeout=1):
    try:
        return bool(request(endpoint, {"op": "mode"}, timeout).get("active"))
    except (OSError, ValueError):
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--state-db", type=Path, required=True)
    parser.add_argument("--socket", default=SOCKET)
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error("use the dedicated unprivileged development account")
    controller = DevController(args.binary, args.workspace, args.state_db)
    socket_path = Path(args.socket)
    socket_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    try:
        socket_path.unlink()
    except FileNotFoundError:
        pass
    with DevUnixServer(str(socket_path), DevRequestHandler) as server:
        os.chmod(socket_path, 0o660)
        server.controller = controller
        try:
            server.serve_forever()
        finally:
            controller.close()
            try:
                socket_path.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
