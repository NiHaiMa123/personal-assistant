"""Run the owner's persistent native assistant sessions with task continuity.

One ACP subprocess per QQ conversation holds the provider's native session.
Turns, message-id recovery and the queue live in the private turns database;
task revisions, confirmed steps, artifacts and deliveries live in the shared
session ledger so the transport daemon can check eligibility atomically.
"""
import argparse
import base64
import hashlib
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
import tomllib
from uuid import uuid4

from datetime import datetime
from . import ops_broker, qq_images, qq_public_subtitles, session_ledger, task_process
from .dev_session import AcpClient, AcpError, redact
from .provider_print import PrintProviderClient
from .owner_mcp_server import acp_server_config

ROOT = Path(__file__).resolve().parents[1]
SOCKET = "/run/pa-owner-agent/agent.sock"
INITIAL_WAIT = 37
FAST_ACK_WAIT = 6.0
TURN_LIMIT = 900
TURN_ARCHIVE_LIMIT = 500
MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
CLASSIFY_KINDS = {"supplement", "question", "new_task", "unclear"}
SKILL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def runtime_policy():
    policy = ops_broker.read_policy()
    if "PA_FAST_ACK_WAIT" in os.environ:
        try:
            policy["fast_ack_wait"] = float(os.environ["PA_FAST_ACK_WAIT"])
        except ValueError:
            pass
    return policy


def estimate_tokens(value):
    if not value:
        return 0
    return max(1, len(str(value).encode("utf-8")) // 3)


def _format_prompt_error(error_text):
    lower = (error_text or "").lower()
    if any(tok in lower for tok in ("rate limit", "rate_limit", "ratelimit", "quota", "limit will reset", "too many requests", "429")):
        return "主脑模型当前触发限流或额度上限，暂时无法生成回复；请等待额度重置后再试，或明确告知是否切换其他可用模型。"
    return "这轮主脑调用返回异常，未能生成可确认结果；已记录异常状态，请稍后重试或查看主脑服务日志。"


def fast_ack_wait():
    try:
        if "PA_FAST_ACK_WAIT" in os.environ:
            return max(0.0, min(20.0, float(os.environ["PA_FAST_ACK_WAIT"])))
        if FAST_ACK_WAIT != 6.0:
            return max(0.0, min(20.0, float(FAST_ACK_WAIT)))
        return max(0.0, min(20.0, float(runtime_policy().get("fast_ack_wait", FAST_ACK_WAIT))))
    except (TypeError, ValueError):
        return FAST_ACK_WAIT


def immediate_control_text(message):
    return (message or "").strip() in {"/stop", "暂停助手", "继续助手", "取消助手",
                                      "后台任务状态", "暂停后台任务", "继续后台任务"}


def make_ack(message, has_images=False):
    """One short content-aware acknowledgement; never a completion or a second answer."""
    text = " ".join((message or "").split())
    if immediate_control_text(text):
        return None
    if has_images:
        if re.search(r"裁|修|抠|去水印|处理|改图", text):
            return "我先看图处理，弄好发你。"
        return "我先把图看清楚，看完告诉你。"
    if re.search(r"查|搜|资料|文档|链接|网页|版本|公告", text):
        return "我去查这个，查到就回你。"
    if re.search(r"文件|整理|总结|摘要|表格|文档|归档", text):
        return "我先整理这份材料，好了发你。"
    if re.search(r"日程|提醒|待办|安排|日历|时间|会议|约", text):
        return "我先核对时间安排，确认好回你。"
    if re.search(r"写|改|做|生成|处理|修复|部署|实现", text):
        return "收到，我先处理，好了回你。"
    return "收到，我看一下，好了回你。"


def _skill_metadata(path):
    metadata = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return metadata
    if not lines or lines[0].strip() != "---":
        return metadata
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", key):
            metadata[key] = " ".join(value.strip().split())[:240]
    return metadata


def load_skill_index(root=ROOT):
    """Return only the small public skill index, never the skill bodies."""
    root = Path(root)
    base = root / "agent" / "skills"
    skills = []
    if not base.is_dir():
        return skills
    for path in sorted(base.glob("*/SKILL.md")):
        metadata = _skill_metadata(path)
        name = metadata.get("name") or path.parent.name
        if not SKILL_NAME_RE.fullmatch(name):
            continue
        trigger = metadata.get("trigger") or metadata.get("description") or "相关领域请求"
        relative = path.relative_to(root).as_posix()
        skills.append({
            "name": name,
            "trigger": trigger,
            "path": relative,
            "absolute_path": str((root / relative).resolve()),
        })
    return skills


def format_skill_index(root=ROOT):
    skills = load_skill_index(root)
    if not skills:
        return "按需 Skills：未安装技能索引。"
    lines = ["按需 Skills（命中领域时先读取对应 SKILL.md 全文；本索引不是完整说明）："]
    for skill in skills:
        lines.append(f"- `{skill['name']}`：{skill['trigger']}。路径：`{skill['absolute_path']}`")
    return "\n".join(lines)


def config(workspace=None, selected=None):
    with (ROOT / "agent/brain.toml").open("rb") as stream:
        doc = tomllib.load(stream)
    override = Path("/etc/pa-owner-agent/brain.toml")
    if override.exists():
        with override.open("rb") as stream:
            settings = tomllib.load(stream)
        for key, value in settings.items():
            if key in ("claude", "codex", "devin"):
                doc[key].update(value)
            elif key == "provider":
                doc[key] = value
    name = doc["provider"]
    if workspace is not None and (workspace / ".assistant-provider").is_file():
        name = (workspace / ".assistant-provider").read_text().strip()
    if selected:
        name = selected
    if name not in ("devin", "claude", "codex"):
        raise ValueError("unknown agent provider")
    return name, doc[name]


def valid_session(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


class NativeSession:
    """One persistent ACP native session for one QQ conversation role."""

    def __init__(self, runtime, qq_session, role):
        self.runtime = runtime
        self.qq_session = qq_session
        self.role = role
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.client = None
        self.native_id = None
        self.primed = False
        self.generation = 0
        self.in_flight = 0
        self.buffer = ""
        self.broken = False
        self.steps_sink = None
        self.last_activity = time.monotonic()
        self.last_error = None
        self.last_stop = None
        self.last_prompt_error = None
        self.completed_generation = 0

    def data_home(self):
        return self.runtime.state / "provider" / self.qq_session / self.role

    def _credentials_link(self):
        directory = os.environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            return
        login = self.data_home() / "data/devin/credentials.toml"
        try:
            login.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if login.is_symlink() or not login.exists():
                login.unlink(missing_ok=True)
                login.symlink_to(Path(directory) / "devin-login")
        except OSError:
            pass

    def _notification(self, message):
        if message.get("method") != "session/update":
            return
        params = message.get("params") or {}
        if self.native_id and params.get("sessionId") not in (None, self.native_id):
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else ""
            if isinstance(text, str) and text:
                with self.lock:
                    self.buffer = (self.buffer + text)[-12000:]
                    self.last_activity = time.monotonic()
        elif kind in ("agent_error", "error"):
            err_obj = update.get("error") if isinstance(update.get("error"), dict) else update
            err_msg = err_obj.get("message") or update.get("message") or update.get("text")
            if isinstance(err_msg, str) and err_msg.strip():
                with self.lock:
                    self.last_error = redact(err_msg, 240)
                    self.last_activity = time.monotonic()
        elif kind in ("tool_call", "tool_call_update"):
            with self.lock:
                self.last_activity = time.monotonic()
            sink = self.steps_sink
            status = update.get("status")
            if sink and status in ("completed", "failed"):
                title = redact(update.get("title") or update.get("name") or "工具操作", 200)
                sink("tool", title + ("：" + redact(str(status), 30) if status else ""))

    def _agent_request(self, client, message):
        ident = message.get("id")
        method = message.get("method")
        if method != "session/request_permission":
            client.reject_request(ident)
            return
        params = message.get("params") or {}
        tool = params.get("toolCall") or {}
        text = json.dumps(tool, ensure_ascii=False)
        sensitive = re.search(r"credentials\.toml|/run/credentials|turns\.sqlite|\.ssh|private[_-]?key", text, re.I)
        options = params.get("options") or []
        choice = None
        if not sensitive:
            for wanted in ("allow_once", "allow_always"):
                choice = next((o for o in options if isinstance(o, dict) and o.get("kind") == wanted), None)
                if choice:
                    break
            if choice is None and len(options) == 1 and isinstance(options[0], dict) \
                    and str(options[0].get("kind", "")).startswith("allow"):
                choice = options[0]
        sink = self.steps_sink
        if sink:
            title = redact(tool.get("title") or tool.get("name") or "未命名操作", 200)
            sink("permission", title + ("：已自动允许" if choice else "：已拒绝"))
        if choice and choice.get("optionId"):
            client.respond(ident, {"outcome": {"outcome": "selected", "optionId": choice["optionId"]}})
        else:
            client.respond(ident, {"outcome": {"outcome": "cancelled"}})

    def _client_closed(self):
        with self.lock:
            self.broken = True
            self.cond.notify_all()

    def ensure(self):
        with self.lock:
            if self.client is not None and not self.broken and self.native_id:
                ready = getattr(self.client, "is_ready", None)
                if ready() if callable(ready) else (self.client.proc is not None and self.client.proc.poll() is None):
                    return
        workspace = self.runtime.workspace(self.qq_session)
        name, options = config(workspace)
        binary = shutil.which(options["binary"]) or options["binary"]
        home = self.data_home()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        extra = {"PA_OWNER_SESSION": self.qq_session, "PA_QQ_SESSION": self.qq_session,
                 "PA_AGENT_WORKSPACE": str(workspace), "PA_AGENT_SOCKET": SOCKET,
                 "PYTHONPATH": str(ROOT)}
        for inherited in ("PA_OWNER_TOOLS_SOCKET",):
            if os.environ.get(inherited):
                extra[inherited] = os.environ[inherited]
        row = self.runtime.native_row(self.qq_session, self.role)
        if name == "devin":
            self._credentials_link()
            client = AcpClient(binary, workspace, home, self._notification, self._agent_request,
                               self._client_closed, model=options.get("model") or "swe-2-high",
                               new_session_group=True, extra_env=extra)
            client.start()
            params = {"cwd": str(workspace), "mcpServers": [acp_server_config(self.qq_session, ROOT)]}
            native_id = None
            primed = False
            if row and row["native_id"] and not row["invalidated"]:
                try:
                    client.call("session/load", {"sessionId": row["native_id"], **params}, timeout=45)
                    native_id = row["native_id"]
                    primed = bool(row["primed"])
                except (AcpError, TimeoutError, OSError):
                    # A lost native session never blocks the conversation; the
                    # workspace and the external ledger carry the recoverable state.
                    native_id = None
            if native_id is None:
                result = client.call("session/new", params, timeout=30)
                native_id = result.get("sessionId")
                if not isinstance(native_id, str) or not native_id:
                    raise AcpError("invalid_session_id")
                primed = False
        else:
            client = PrintProviderClient(name, binary, workspace, home, self._notification,
                                         self._agent_request, self._client_closed, extra_env=extra,
                                         args=options.get("args"), timeout=options.get("timeout", 930))
            client.start()
            stable = hashlib.sha256(f"{name}:{self.qq_session}:{self.role}".encode()).hexdigest()[:32]
            native_id = f"{name}-{stable}"
            primed = bool(row and row["primed"] and row["native_id"] == native_id and not row["invalidated"])
        with self.lock:
            self.client = client
            self.native_id = native_id
            self.primed = primed
            self.broken = False
            self.buffer = ""
        self.runtime.save_native(self.qq_session, self.role, native_id, primed=primed)

    def shutdown(self):
        """Close the process at service stop without invalidating the reloadable session."""
        with self.lock:
            client = self.client
            self.client = None
            self.broken = True
        if client is not None:
            try:
                proc = client.proc
                client.close()
                if proc is not None and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            except OSError:
                pass

    def invalidate(self):
        with self.lock:
            client = self.client
            self.client = None
            self.native_id = None
            self.broken = True
        if client is not None:
            try:
                proc = client.proc
                client.close()
                if proc is not None and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            except OSError:
                pass
        self.runtime.save_native(self.qq_session, self.role, None, invalidated=True)

    def prompt_async(self, blocks):
        with self.lock:
            self.ensure()
            self.generation += 1
            generation = self.generation
            self.in_flight += 1
            self.buffer = ""
            self.last_error = None
            self.last_stop = None
            self.last_prompt_error = None
            self.last_activity = time.monotonic()
        try:
            _, pending = self.client.request("session/prompt", {
                "sessionId": self.native_id, "prompt": blocks})
        except (AcpError, OSError):
            with self.lock:
                self.in_flight -= 1
                self.broken = True
                self.cond.notify_all()
            raise
        waiter = threading.Thread(target=self._wait_prompt, args=(generation, pending),
                                  name=f"pa-native-wait-{generation}", daemon=True)
        waiter.start()
        return generation

    def _wait_prompt(self, generation, pending):
        stop = None
        error = None
        try:
            result = self.client.wait(pending, timeout=None)
            if isinstance(result, dict):
                stop = result.get("stopReason") or "end_turn"
        except AcpError as exc:
            error = f"[code={exc.code}] {exc}" if exc.code is not None else str(exc)
        except Exception as exc:
            error = type(exc).__name__
        try:
            with self.lock:
                if generation == self.generation:
                    self.completed_generation = generation
                    self.last_stop = stop
                    self.last_prompt_error = error
                sink_finish = getattr(self, "on_prompt_finish", None)
            if callable(sink_finish):
                sink_finish(generation, stop, error)
        finally:
            with self.lock:
                self.in_flight -= 1
                if error and "acp_connection_closed" in error:
                    self.broken = True
                self.cond.notify_all()

    def terminal_state(self):
        with self.lock:
            return self.generation, self.last_stop, self.last_prompt_error, self.last_error

    def steer(self, text):
        """Inject a supplement into the active turn; the provider re-plans with it."""
        return self.prompt_async([{"type": "text", "text": text}])

    def cancel(self):
        with self.lock:
            client = self.client
            native_id = self.native_id
        if client is None or not native_id:
            return False
        try:
            client.notify("session/cancel", {"sessionId": native_id})
            return True
        except (AcpError, OSError):
            return False

    def kill(self):
        with self.lock:
            client = self.client
        if client is None or client.proc is None:
            return
        try:
            os.killpg(client.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def wait_chain(self, entry, deadline, *, idle_timeout=None, max_deadline=None):
        """Wait until no prompt generation is in flight; active tools extend idle deadline."""
        while True:
            with self.lock:
                if self.in_flight == 0:
                    return True
                if self.broken:
                    return False
                generation = self.generation
                last_active = getattr(self, "last_activity", time.monotonic())
            if entry.get("cancelled"):
                since = entry.get("cancel_at", time.monotonic())
                if time.monotonic() - since > 4:
                    self.kill()
                    with self.lock:
                        self.broken = True
                    return False
            # A paused process may intentionally outlive the original deadline.
            # Resume adds that full pause to the deadline before clearing the flag.
            if not entry.get("paused") and not entry.get("cancelled"):
                ext = entry.get("pause_extension", 0)
                if idle_timeout is not None:
                    cap = (max_deadline if max_deadline is not None else deadline) + ext
                    effective = min(cap, last_active + float(idle_timeout) + ext)
                else:
                    effective = deadline + ext
                if time.monotonic() > effective:
                    return False
            with self.lock:
                self.cond.wait(0.4)
            if generation != self.generation:
                continue

    def text(self):
        with self.lock:
            return self.buffer.strip()


class Runtime:
    def __init__(self, state, ledger_path=None):
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state = state
        self.wake = threading.Event()
        self.side_wake = threading.Event()
        self.stopped = threading.Event()
        self.ledger_path = Path(ledger_path) if ledger_path else state / "ledger.sqlite"
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS turn(id INTEGER PRIMARY KEY, session TEXT NOT NULL,
                message TEXT NOT NULL, context TEXT NOT NULL, state TEXT NOT NULL, answer TEXT,
                created INTEGER NOT NULL)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(turn)")}
            if "message_id" not in columns:
                db.execute("ALTER TABLE turn ADD COLUMN message_id TEXT")
            if "ack_text" not in columns:
                db.execute("ALTER TABLE turn ADD COLUMN ack_text TEXT")
            if "ack_sent" not in columns:
                db.execute("ALTER TABLE turn ADD COLUMN ack_sent INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS turn_message_once
                ON turn(session,message_id) WHERE message_id IS NOT NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS turn_image(
                turn_id INTEGER NOT NULL REFERENCES turn(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, suffix TEXT NOT NULL, body BLOB NOT NULL,
                PRIMARY KEY(turn_id,position))""")
            try:
                db.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS turn_fts USING fts5(
                  message,answer,content='turn',content_rowid='id',tokenize='trigram');
                CREATE TRIGGER IF NOT EXISTS turn_fts_insert AFTER INSERT ON turn BEGIN
                  INSERT INTO turn_fts(rowid,message,answer) VALUES(new.id,new.message,coalesce(new.answer,''));
                END;
                CREATE TRIGGER IF NOT EXISTS turn_fts_delete AFTER DELETE ON turn BEGIN
                  INSERT INTO turn_fts(turn_fts,rowid,message,answer)
                    VALUES('delete',old.id,old.message,coalesce(old.answer,''));
                END;
                CREATE TRIGGER IF NOT EXISTS turn_fts_update AFTER UPDATE ON turn BEGIN
                  INSERT INTO turn_fts(turn_fts,rowid,message,answer)
                    VALUES('delete',old.id,old.message,coalesce(old.answer,''));
                  INSERT INTO turn_fts(rowid,message,answer) VALUES(new.id,new.message,coalesce(new.answer,''));
                END;
                """)
                db.execute("INSERT INTO turn_fts(turn_fts) VALUES('rebuild')")
            except sqlite3.OperationalError as exc:
                if "no such module" not in str(exc) and "no such tokenizer" not in str(exc):
                    raise
            db.execute("""CREATE TABLE IF NOT EXISTS native_session(
                session TEXT NOT NULL, role TEXT NOT NULL, native_id TEXT, primed INTEGER NOT NULL DEFAULT 0,
                invalidated INTEGER NOT NULL DEFAULT 0, forget_version INTEGER, updated INTEGER NOT NULL,
                PRIMARY KEY(session,role))""")
            native_columns = {r[1] for r in db.execute("PRAGMA table_info(native_session)")}
            if "forget_version" not in native_columns:
                db.execute("ALTER TABLE native_session ADD COLUMN forget_version INTEGER")
            if "memory_revision" not in native_columns:
                db.execute("ALTER TABLE native_session ADD COLUMN memory_revision INTEGER")
            if "est_tokens" not in native_columns:
                db.execute("ALTER TABLE native_session ADD COLUMN est_tokens INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS session_note(
                id INTEGER PRIMARY KEY, session TEXT NOT NULL, note TEXT NOT NULL, created INTEGER NOT NULL)""")
            db.execute("""UPDATE turn SET state='done',answer='服务在执行中重启，结果待核对。'
                WHERE state='working'""")
            db.execute("UPDATE turn SET state='queued' WHERE state IN ('classifying','classifying-hold')")
        with closing(self.ledger()) as ledger:
            session_ledger.init(ledger)
            session_ledger.recover_interrupted(ledger, int(time.time()))
            for row in ledger.execute("SELECT id FROM task WHERE state IN ('active','stopping')").fetchall():
                session_ledger.close_task(ledger, row["id"], "stopped", int(time.time()))
                session_ledger.add_step(ledger, row["id"], "recovery", "服务重启中断了这次执行；结果待核对。", int(time.time()))
        self.control_lock = threading.Lock()
        self.current = {}
        self.sessions = {}
        self.sessions_lock = threading.Lock()
        self.worker = threading.Thread(target=self.work, daemon=True, name="pa-runtime-executor")
        self.worker.start()
        self.side_worker = threading.Thread(target=self.side_work, daemon=True, name="pa-runtime-sidecar")
        self.side_worker.start()

    def close(self):
        self.stopped.set()
        self.wake.set()
        self.side_wake.set()
        self.worker.join(timeout=3)
        self.side_worker.join(timeout=3)
        with self.sessions_lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for native in sessions:
            try:
                native.shutdown()
            except Exception:
                pass
        try:
            with closing(self.process_db()) as db:
                task_process.reap_all(db)
        except (OSError, sqlite3.Error):
            pass

    def db(self):
        db = sqlite3.connect(self.state / "turns.sqlite", timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.row_factory = sqlite3.Row
        return db

    def ledger(self):
        db = session_ledger.connect(self.ledger_path)
        return db

    def process_db(self):
        return task_process.connect(self.state / "task-processes.sqlite")

    def workspace(self, session):
        workspace = self.state / "workspaces" / session
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        (workspace / "notes").mkdir(mode=0o700, exist_ok=True)
        return workspace

    # ---- native session rows --------------------------------------------

    def native_row(self, session, role):
        with closing(self.db()) as db:
            return db.execute("SELECT * FROM native_session WHERE session=? AND role=?",
                              (session, role)).fetchone()

    def save_native(self, session, role, native_id, *, primed=False, invalidated=False):
        with closing(self.db()) as db, db:
            db.execute("""INSERT INTO native_session(session,role,native_id,primed,invalidated,updated)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(session,role) DO UPDATE SET native_id=excluded.native_id,
                primed=excluded.primed,invalidated=excluded.invalidated,updated=excluded.updated""",
                       (session, role, native_id, int(primed), int(invalidated), int(time.time())))

    def mark_est_tokens(self, session, role, delta, *, reset=False):
        with closing(self.db()) as db, db:
            if reset:
                db.execute("UPDATE native_session SET est_tokens=0 WHERE session=? AND role=?", (session, role))
            else:
                db.execute("UPDATE native_session SET est_tokens=COALESCE(est_tokens,0)+? WHERE session=? AND role=?",
                           (max(0, int(delta)), session, role))

    def compact_session(self, session, workspace, *, exclusions=None):
        """Summarize recent non-forgotten turns into workspace notes and reset native session."""
        exclusions = exclusions if isinstance(exclusions, dict) else {}
        source_ex = {str(x) for x in exclusions.get("source_message_ids", []) if x}
        frag_ex = [x.get("text") for x in exclusions.get("fragments", []) if isinstance(x, dict) and x.get("text")]
        with closing(self.db()) as db:
            rows = db.execute("""SELECT message,answer,message_id,created FROM turn
                WHERE session=? AND state='done' ORDER BY id DESC LIMIT 20""", (session,)).fetchall()
        snippets = []
        for r in reversed(rows):
            mid = r["message_id"] or ""
            if mid and mid in source_ex:
                continue
            msg = (r["message"] or "").strip()
            ans = (r["answer"] or "").strip()
            if not msg and not ans:
                continue
            if any(f in msg or f in ans for f in frag_ex):
                continue
            snippets.append(f"- 问：{msg[:120]} → 答：{ans[:180]}")
        notes_dir = Path(workspace) / "notes"
        notes_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        handoff = notes_dir / "session-handoff.md"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        body = f"# 会话自动压缩交接（{stamp}）\n\n" + ("\n".join(snippets[-12:]) if snippets else "- 上下文接近阈值，已刷新原生会话。") + "\n"
        handoff.write_text(body[:4000], encoding="utf-8")
        with closing(self.db()) as db, db:
            db.execute("INSERT INTO session_note(session,note,created) VALUES(?,?,?)",
                       (session, "会话上下文已自动压缩并写入 notes/session-handoff.md", int(time.time())))
        self.native(session, "exec").invalidate()
        self.mark_est_tokens(session, "exec", 0, reset=True)
        return {"status": "compacted", "lines": len(snippets), "path": str(handoff)}

    def native(self, session, role):
        key = (session, role)
        with self.sessions_lock:
            native = self.sessions.get(key)
            if native is None:
                native = NativeSession(self, session, role)
                self.sessions[key] = native
            return native

    # ---- submission and polling -----------------------------------------

    def reset_history(self, session):
        """Forgetting invalidates the native session; the workspace stays."""
        self.native(session, "exec").invalidate()
        self.native(session, "side").invalidate()
        with closing(self.db()) as db, db:
            db.execute("INSERT INTO turn(session,message,context,state,created) VALUES(?,'','','reset',?)",
                       (session, int(time.time())))
        return {"status": "reset"}

    def submit(self, session, message, context, images=None, message_id=None):
        decoded = qq_images.decode(images) if images is not None else []
        if message_id is not None and (not isinstance(message_id, str) or not 1 <= len(message_id) <= 256
                                       or any(ord(ch) < 32 for ch in message_id)):
            raise ValueError("invalid message id")
        with closing(self.db()) as db, db:
            if message_id is not None:
                existing = db.execute("SELECT id,message,state FROM turn WHERE session=? AND message_id=?",
                                      (session, message_id)).fetchone()
                if existing:
                    if existing["message"] != message:
                        raise ValueError("message id was already used for different content")
                    ident = existing["id"]
                else:
                    ident = None
            else:
                ident = None
            if ident is None:
                with self.control_lock:
                    busy = session in self.current
                state = "classifying" if busy else "queued"
                cursor = db.execute("INSERT OR IGNORE INTO turn(session,message,context,state,created,message_id)"
                                    " VALUES(?,?,?,?,?,?)",
                                    (session, message, context, state, int(time.time()), message_id))
                if cursor.rowcount:
                    ident = cursor.lastrowid
                    db.executemany("INSERT INTO turn_image VALUES(?,?,?,?)",
                                   ((ident, i, suffix, raw) for i, (suffix, raw) in enumerate(decoded)))
                elif message_id is not None:
                    existing = db.execute("SELECT id FROM turn WHERE session=? AND message_id=?",
                                          (session, message_id)).fetchone()
                    if not existing:
                        raise sqlite3.Error("turn insert lost")
                    ident = existing["id"]
        self.wake.set()
        self.side_wake.set()
        first = self.wait_for_turn(session, ident, fast_ack_wait())
        if isinstance(first, dict) and type(first.get("pending_turn")) is int:
            ack = self.claim_ack(session, ident, message, bool(decoded))
            if ack:
                first["ack"] = ack
        return first

    def claim_ack(self, session, ident, message, has_images=False):
        """Persistently claim the one fast acknowledgement for this durable turn."""
        ack = make_ack(message, has_images)
        if not ack:
            return None
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute("""UPDATE turn SET ack_sent=1,ack_text=?
                WHERE id=? AND session=? AND ack_sent=0""", (ack, ident, session)).rowcount == 1
        return ack if claimed else None

    def wait_for_turn(self, session, ident, seconds=20):
        """Read the same submitted turn across short-lived socket requests."""
        with closing(self.db()) as db:
            deadline = time.monotonic() + seconds
            while True:
                row = db.execute("SELECT state,answer FROM turn WHERE id=? AND session=?", (ident, session)).fetchone()
                if row is None:
                    return "本次请求的结果已无法取回。"
                if row["state"] == "done":
                    return row["answer"]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"pending_turn": ident}
                time.sleep(min(remaining, 0.25))

    # ---- executor --------------------------------------------------------

    def work(self):
        last_cleanup = float("-inf")
        while not self.stopped.is_set():
            with closing(self.db()) as db, db:
                if time.monotonic() - last_cleanup > 60:
                    db.execute("""DELETE FROM turn_image WHERE turn_id IN
                        (SELECT id FROM turn WHERE state='done' AND created<?)""", (int(time.time()) - 1800,))
                    db.execute("DELETE FROM session_note WHERE created<?", (int(time.time()) - 3 * 86400,))
                    last_cleanup = time.monotonic()
                    try:
                        with closing(self.process_db()) as process_db:
                            task_process.reap_expired(process_db)
                    except (OSError, sqlite3.Error):
                        pass
                row = db.execute("SELECT * FROM turn WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
                if row:
                    db.execute("UPDATE turn SET state='working' WHERE id=?", (row["id"],))
            if not row:
                self.wake.wait(1)
                self.wake.clear()
                continue
            try:
                answer = self.execute_turn(row)
            except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError, AcpError, RuntimeError) as exc:
                print("agent invocation failed:", type(exc).__name__, flush=True)
                answer = "这轮助理调用未完成，已有操作结果需要核对。"
            self.finish_turn(row, answer)

    def finish_turn(self, row, answer, *, state="done"):
        with closing(self.db()) as db, db:
            if state == "done":
                db.execute("UPDATE turn SET state='done',answer=? WHERE id=?", (answer, row["id"]))
                db.execute("""DELETE FROM turn WHERE session=? AND state='done' AND id NOT IN
                    (SELECT id FROM turn WHERE session=? AND state='done' ORDER BY id DESC LIMIT 500)""",
                    (row["session"], row["session"]))

    def execute_turn(self, row):
        subtitle_target = qq_public_subtitles.match(row["message"])
        if subtitle_target is not None:
            with closing(self.db()) as db:
                has_image = db.execute("SELECT 1 FROM turn_image WHERE turn_id=? LIMIT 1", (row["id"],)).fetchone()
            if not has_image:
                return qq_public_subtitles.reply(subtitle_target)
        session = row["session"]
        workspace = self.workspace(session)
        context = row["context"]
        try:
            ctx = json.loads(context or "{}")
        except ValueError:
            ctx = {}
        memory = ctx.get("memory") if isinstance(ctx, dict) else None
        forget_version = memory.get("forget_version") if isinstance(memory, dict) else None
        pol = runtime_policy()
        native = self.native(session, "exec")
        stored = self.native_row(session, "exec")
        if forget_version is not None:
            if stored and stored["native_id"] and not stored["invalidated"] \
                    and stored["forget_version"] is not None \
                    and int(forget_version) != int(stored["forget_version"] or 0):
                native.invalidate()
                self.mark_est_tokens(session, "exec", 0, reset=True)
                stored = self.native_row(session, "exec")
        if stored and stored["native_id"] and not stored["invalidated"]:
            est_tokens = int(stored["est_tokens"] or 0) if "est_tokens" in stored.keys() else 0
            threshold = int(int(pol.get("context_window_tokens", 262144)) * float(pol.get("compaction_ratio", 0.60)))
            if est_tokens >= threshold > 0:
                exclusions = ctx.get("history_exclusions") if isinstance(ctx, dict) else None
                self.compact_session(session, workspace, exclusions=exclusions)
        native.ensure()
        if forget_version is not None:
            self.mark_forget_version(session, "exec", forget_version)
        now = int(time.time())
        with closing(self.ledger()) as ledger:
            task_id = session_ledger.open_task(
                ledger, session=session, origin_turn=row["id"],
                summary=(row["message"] or "[图片消息]")[:300], now=now)
        entry = {"cancelled": False, "paused": False, "pause_extension": 0, "task_id": task_id,
                 "native": native, "process": None}
        with self.control_lock:
            self.current[session] = entry

        def step_sink(kind, detail):
            try:
                with closing(self.ledger()) as ledger:
                    session_ledger.add_step(ledger, task_id, kind, detail, int(time.time()))
            except (sqlite3.Error, OSError):
                pass

        native.steps_sink = step_sink
        finish_state = {"generation": 0, "stop": None, "error": None}

        def on_finish(generation, stop, error):
            if generation >= finish_state["generation"]:
                finish_state["generation"] = generation
                finish_state["stop"] = stop
                finish_state["error"] = error

        native.on_prompt_finish = on_finish
        try:
            blocks = self.build_blocks(row, ctx, workspace, native, task_id)
            native.prompt_async(blocks)
            idle_timeout = int(pol.get("idle_timeout", 300))
            max_limit = int(pol.get("turn_max_limit", TURN_LIMIT))
            now_mono = time.monotonic()
            drained = native.wait_chain(entry, now_mono + idle_timeout,
                                        idle_timeout=idle_timeout, max_deadline=now_mono + max_limit)
            text = native.text()
            prompt_text = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict))
            self.mark_est_tokens(session, "exec", estimate_tokens(prompt_text) + estimate_tokens(text))
            _, term_stop, term_error, notif_error = native.terminal_state()
            stop = finish_state["stop"] if finish_state["stop"] is not None else term_stop
            err = finish_state["error"] or term_error or notif_error
            if entry.get("cancelled"):
                with closing(self.ledger()) as ledger:
                    session_ledger.close_task(ledger, task_id, "stopped", int(time.time()))
                return "这轮已按本人要求停止。工作区可能已有部分改动；先核对，再明确继续或重做。"
            if not drained:
                with closing(self.ledger()) as ledger:
                    session_ledger.close_task(ledger, task_id, "stopped", int(time.time()))
                if err:
                    return "这轮和主脑的连接中断了；已有的改动和结果需要先核对，再说继续。"
                return "这轮执行已超时。文件可能已有改动，接着做之前应先核对。"
            if err:
                print("agent prompt error:", redact(err, 220), flush=True)
            with closing(self.ledger()) as ledger:
                state = "stopped" if stop == "cancelled" or err else "done"
                session_ledger.close_task(ledger, task_id, state, int(time.time()))
            if stop == "cancelled":
                return "这轮已中断。工作区可能已有部分改动；先核对，再明确继续或重做。"
            if err and not text:
                return _format_prompt_error(err)
            return text[:12000] or "这轮没有返回可确认的结果。"
        finally:
            native.steps_sink = None
            native.on_prompt_finish = None
            try:
                with closing(self.process_db()) as process_db:
                    task_process.reap_task(process_db, task_id)
            except (OSError, sqlite3.Error):
                pass
            with self.control_lock:
                self.current.pop(session, None)

    def mark_forget_version(self, session, role, forget_version):
        with closing(self.db()) as db, db:
            db.execute("UPDATE native_session SET forget_version=? WHERE session=? AND role=?",
                       (int(forget_version), session, role))

    def mark_memory_revision(self, session, role, memory_revision):
        with closing(self.db()) as db, db:
            db.execute("UPDATE native_session SET memory_revision=? WHERE session=? AND role=?",
                       (int(memory_revision), session, role))

    def build_blocks(self, row, ctx, workspace, native, task_id):
        session = row["session"]
        primed = native.primed and not getattr(getattr(native, "client", None), "stateless", False)
        parts = []
        memory_ctx = ctx.get("memory") if isinstance(ctx, dict) else None
        memory_suppressed = bool(memory_ctx.get("suppressed")) if isinstance(memory_ctx, dict) else False
        core_packet = None if memory_suppressed else (memory_ctx.get("core") if isinstance(memory_ctx, dict) else None)
        memory_revision = memory_ctx.get("revision") if isinstance(memory_ctx, dict) else None
        stored_native = self.native_row(session, "exec")
        stored_revision = stored_native["memory_revision"] if stored_native and "memory_revision" in stored_native.keys() else None
        core_due = bool(core_packet and core_packet.get("entries")) and (
            not primed or (type(memory_revision) is int and memory_revision != stored_revision))
        display_ctx = json.loads(json.dumps(ctx, ensure_ascii=False)) if isinstance(ctx, dict) else {}
        if isinstance(display_ctx.get("memory"), dict):
            display_ctx["memory"].pop("core", None)
        if not primed:
            policy = (ROOT / "agent/assistant.md").read_text(encoding="utf-8")
            parts.append(policy)
            parts.append(format_skill_index())
            parts.append("以上是常驻工作约定与按需 Skill 索引，整个会话持续生效，无需每次重复确认。")
        if core_due:
            parts.append("核心记忆摘要（长期 baseline 与当前有效 exception； forgotten 记录绝不包含；回答跨话题偏好时优先使用）：\n"
                         + json.dumps(core_packet, ensure_ascii=False))
            if type(memory_revision) is int:
                self.mark_memory_revision(session, "exec", memory_revision)
        parts.append("本轮观测与已有出处：\n" + json.dumps(display_ctx, ensure_ascii=False))
        with closing(self.db()) as db:
            raw_notes = db.execute("SELECT note FROM session_note WHERE session=? ORDER BY id DESC LIMIT 30",
                                   (session,)).fetchall()
        budgeted_notes = []
        notes_bytes = 0
        for n in raw_notes:
            line = "· " + n["note"]
            cost = len(line.encode("utf-8")) + 1
            if budgeted_notes and notes_bytes + cost > 1800:
                break
            budgeted_notes.append(line)
            notes_bytes += cost
        if budgeted_notes:
            parts.append("最近单独回复与主动外发记录：\n" + "\n".join(reversed(budgeted_notes)))
        briefing = ""
        try:
            with closing(self.ledger()) as ledger:
                briefing = session_ledger.unfinished_briefing(ledger, session, int(time.time()))
        except (sqlite3.Error, OSError):
            briefing = ""
        if briefing:
            parts.append("未完成任务账本（继续前先核对文件、步骤与回执，已确认的步骤不要重做）：\n" + briefing)
        workspace_index = []
        notes_index = []
        notes_dir = Path(workspace) / "notes"
        if notes_dir.is_dir():
            for item in sorted(notes_dir.glob("*.md"))[:30]:
                try:
                    if item.stat().st_size <= 65536:
                        excerpt = " ".join(item.read_text(encoding="utf-8", errors="replace")[:700].split())
                        notes_index.append({"path": "notes/" + item.name, "bytes": item.stat().st_size,
                                            "mtime": int(item.stat().st_mtime), "excerpt": excerpt[:500]})
                except (OSError, UnicodeError):
                    pass
        try:
            for item in sorted(Path(workspace).iterdir(), key=lambda p: p.name)[:50]:
                if item.name.startswith(".git"):
                    continue
                if item.is_dir():
                    workspace_index.append({"path": item.name + "/", "kind": "dir"})
                elif item.is_file():
                    workspace_index.append({"path": item.name, "bytes": item.stat().st_size,
                                            "mtime": int(item.stat().st_mtime)})
        except OSError:
            pass
        workspace_index = (notes_index + workspace_index)[:80]
        parts.append("工作区索引（notes/*.md 是长期工作笔记，优先阅读并按需更新）：\n" + json.dumps(workspace_index, ensure_ascii=False))
        parts.append(f"当前任务编号 {task_id}，修订 1。产物登记和文件交付前必须核对修订。")
        parts.append("本人当前消息：\n" + (row["message"] or ""))
        text = "\n\n".join(parts)
        blocks = []
        with closing(self.db()) as db:
            images = db.execute("SELECT suffix,body FROM turn_image WHERE turn_id=? ORDER BY position",
                                (row["id"],)).fetchall()
        if images:
            hint = "这些是本人随当前 QQ 消息发送的图片。请先实际查看图片内容，再按消息要求处理。"
            blocks = [{"type": "image", "data": base64.b64encode(image["body"]).decode("ascii"),
                       "mimeType": MIME.get(image["suffix"], "image/png")} for image in images]
            text = hint + "\n\n" + text
        blocks.append({"type": "text", "text": text})
        if not primed:
            native.primed = True
            self.save_native(session, "exec", native.native_id, primed=True)
        return blocks

    # ---- sidecar: classification and independent answers ------------------

    def side_work(self):
        while not self.stopped.is_set():
            with closing(self.db()) as db, db:
                row = db.execute("SELECT * FROM turn WHERE state='classifying' ORDER BY id LIMIT 1").fetchone()
                if row:
                    db.execute("UPDATE turn SET state='classifying-hold' WHERE id=?", (row["id"],))
            if not row:
                self.side_wake.wait(1.5)
                self.side_wake.clear()
                continue
            try:
                self.classify(row)
            except (OSError, ValueError, sqlite3.Error, AcpError) as exc:
                print("classification failed:", type(exc).__name__, flush=True)
                self.requeue(row)

    def requeue(self, row):
        with closing(self.db()) as db, db:
            db.execute("UPDATE turn SET state='queued' WHERE id=? AND state IN ('classifying','classifying-hold')",
                       (row["id"],))
        self.wake.set()

    def classify(self, row):
        session = row["session"]
        with self.control_lock:
            entry = self.current.get(session)
        task_id = entry.get("task_id") if entry else None
        active = None
        if task_id:
            try:
                with closing(self.ledger()) as ledger:
                    active = session_ledger.task_summary(ledger, task_id)
            except (sqlite3.Error, OSError):
                active = None
        if active is None or active["task"]["state"] not in ("active", "stopping"):
            self.requeue(row)
            return
        original = active["task"]["summary"]
        steps = "; ".join(s["detail"][:80] for s in active["steps"][-5:])
        instruction = (
            "本人在 QQ 上正等待一个执行中的任务。请判断刚到的这条新消息的性质，只输出一个 JSON 对象，不要输出其他文字，"
            "不要使用任何工具，不要读写文件。可选 kind：\n"
            '- "supplement"：对当前任务的补充或修改（如"右下角也去掉"）\n'
            '- "question"：与当前任务无关、可以直接回答的独立问题；此时用 answer 字段结合所给上下文直接给出简短中文回答\n'
            '- "new_task"：与当前任务无关的新的办事要求，需要之后单独执行\n'
            '- "unclear"：指代不清；用 answer 字段给出一句自然的追问\n'
            f"当前任务原文：{original}\n最近已确认步骤：{steps or '（尚无）'}\n"
            f"本轮观测上下文：{row['context'][:1500]}\n新消息：{row['message']}\n"
            '输出形如 {"kind":"supplement"} 或 {"kind":"question","answer":"…"} 的一个 JSON 对象。')
        native = self.native(session, "side")
        native.ensure()
        entry = {"cancelled": False, "paused": False, "pause_extension": 0}
        native.prompt_async([{"type": "text", "text": instruction}])
        drained = native.wait_chain(entry, time.monotonic() + 240)
        raw = native.text()
        decision = parse_decision(raw)
        now = int(time.time())
        if not drained or decision is None:
            self.requeue(row)
            return
        kind = decision.get("kind")
        if kind == "supplement":
            with closing(self.ledger()) as ledger:
                revision = session_ledger.bump_revision(ledger, task_id, row["message"][:600], now)
            if revision is None:
                self.requeue(row)
                return
            exec_native = self.native(session, "exec")
            try:
                exec_native.steer(
                    f"本人对当前任务补充了要求（任务 {task_id} 现在是修订 {revision}）：{row['message']}\n"
                    "请结合已完成的工作核对哪些仍然有效，按新要求继续；产物登记与交付必须使用最新修订号。")
            except (AcpError, OSError):
                pass
            note = decision.get("answer") or f"已把这条补充并入正在做的事（第 {revision} 版），完成后一并告诉你。"
            self.finish_classified(row, note[:1500], session,
                                   f"补充「{row['message'][:80]}」已并入任务（修订 {revision}）")
            return
        if kind == "question":
            answer = str(decision.get("answer") or "").strip()
            if not answer:
                self.requeue(row)
                return
            self.finish_classified(row, answer[:3500], session,
                                   f"本人问「{row['message'][:60]}」，已单独回答：{answer[:200]}")
            return
        if kind == "unclear":
            answer = str(decision.get("answer") or "").strip() or \
                "这句我没能分清是对正在做的事的补充，还是另外的事；能换种说法或指明对象吗？"
            self.finish_classified(row, answer[:1500], session, None)
            return
        self.requeue(row)

    def finish_classified(self, row, answer, session, note):
        with closing(self.db()) as db, db:
            db.execute("UPDATE turn SET state='done',answer=? WHERE id=?", (answer, row["id"]))
            if note:
                db.execute("INSERT INTO session_note(session,note,created) VALUES(?,?,?)",
                           (session, note[:400], int(time.time())))

    # ---- control ---------------------------------------------------------

    def control(self, session, action):
        if action not in ("pause", "resume", "cancel"):
            raise ValueError("invalid assistant control action")
        with self.control_lock:
            entry = self.current.get(session)
        now = int(time.time())
        if action == "cancel":
            with closing(self.ledger()) as ledger:
                task = session_ledger.active_task(ledger, session)
                if task is not None:
                    session_ledger.close_task(ledger, task["id"], "stopping", now)
                    session_ledger.cancel_task_deliveries(ledger, task["id"], now)
                    try:
                        with closing(self.process_db()) as process_db:
                            task_process.reap_task(process_db, task["id"], reason="cancelled", now=now)
                    except (OSError, sqlite3.Error):
                        pass
        if not entry:
            if action == "cancel":
                return "当前没有正在执行的助手轮次；已进入外部系统的动作会按账本核对，不会自动重做。"
            return "当前没有可控制的助手轮次；排队消息会在上一轮结束后按顺序处理。"
        native = entry.get("native")
        process = native.client.proc if native and native.client else None
        if process is None and action != "cancel":
            return "当前没有可控制的助手轮次；排队消息会在上一轮结束后按顺序处理。"
        try:
            if action in ("pause", "resume"):
                with self.control_lock:
                    if self.current.get(session) is not entry or process.poll() is not None:
                        return "这轮刚好已经结束；请直接询问结果。"
                    if action == "pause":
                        if not entry.get("paused"):
                            os.killpg(process.pid, signal.SIGSTOP)
                            entry["paused_since"] = time.monotonic()
                            entry["paused"] = True
                        return "已暂停当前助手轮次。进程停在工作区当前状态；发“继续助手”恢复。"
                    if not entry.get("paused"):
                        return "当前轮次未暂停，会继续处理。"
                    os.killpg(process.pid, signal.SIGCONT)
                    entry["pause_extension"] = entry.get("pause_extension", 0) + \
                        time.monotonic() - entry["paused_since"]
                    entry["paused"] = False
                return "已继续当前助手轮次；最终答复以实际返回为准。"
            with self.control_lock:
                entry["cancelled"] = True
                entry["cancel_at"] = time.monotonic()
            if entry.get("paused") and process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGCONT)
            sent = native.cancel() if native else False
            if not sent:
                native.kill() if native else None
            return "已停止当前助手轮次。已有副作用需要核对，不会自动重试。"
        except ProcessLookupError:
            return "这轮刚好已经结束；请直接询问结果。"

    def search_history(self, session, spec):
        """Bounded owner-only recall of original completed QQ turns, with forget filters."""
        if not isinstance(spec, dict):
            raise ValueError("invalid history query")
        query = str(spec.get("query") or "")[:240]
        limit = spec.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("invalid history limit")
        since = spec.get("since"); until = spec.get("until")
        if since is not None and type(since) is not int: raise ValueError("invalid history start")
        if until is not None and type(until) is not int: raise ValueError("invalid history end")
        exclusions = spec.get("exclusions") if isinstance(spec.get("exclusions"), dict) else {}
        source_exclusions = [x for x in exclusions.get("source_message_ids", []) if isinstance(x, dict)][:100]
        fragment_exclusions = [x for x in exclusions.get("fragments", []) if isinstance(x, dict)][:100]
        clauses = ["session=?", "state='done'", "message!=''"]
        args = [session]
        if since is not None:
            clauses.append("created>=?"); args.append(since)
        if until is not None:
            clauses.append("created<=?"); args.append(until)
        compact = "".join(query.split())
        use_fts = len(compact) >= 3
        sql = "SELECT * FROM turn WHERE " + " AND ".join(clauses)
        rows = []
        with closing(self.db()) as db:
            if use_fts:
                token = '"' + compact.replace('"', '""') + '"'
                try:
                    rows = db.execute(sql + " AND id IN (SELECT rowid FROM turn_fts WHERE turn_fts MATCH ?)"
                                      " ORDER BY created DESC,id DESC LIMIT 200", (*args, token)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows and compact:
                rows = db.execute(sql + " AND (message LIKE ? OR answer LIKE ?) ORDER BY created DESC,id DESC LIMIT 200",
                                  (*args, "%" + compact + "%", "%" + compact + "%")).fetchall()
            elif not compact:
                rows = db.execute(sql + " ORDER BY created DESC,id DESC LIMIT 200", args).fetchall()
        out = []
        for row in rows:
            message = row["message"] or ""; answer = row["answer"] or ""; combined = message + "\n" + answer
            excluded = False
            for item in source_exclusions:
                if row["message_id"] and item.get("message_id") == row["message_id"] and row["created"] <= int(item.get("before", 0)):
                    excluded = True; break
            if not excluded:
                for item in fragment_exclusions:
                    text = item.get("text")
                    if isinstance(text, str) and text and text in combined and row["created"] <= int(item.get("before", 0)):
                        excluded = True; break
            if excluded:
                continue
            out.append({"id": row["id"], "created": row["created"], "message_id": row["message_id"],
                        "message": message[:1200], "answer": answer[:1600]})
            if len(out) >= limit:
                break
        return {"status": "ok", "turns": out, "count": len(out), "forget_filtered": bool(source_exclusions or fragment_exclusions)}


    def record_outbound(self, session, spec):
        """Archive one platform-accepted proactive outbound message exactly once."""
        if not valid_session(session) or not isinstance(spec, dict):
            raise ValueError("invalid outbound writeback")
        if spec.get("session") != session:
            raise ValueError("outbound session mismatch")
        outbound_id = str(spec.get("outbound_id") or "")
        if not re.fullmatch(r"[0-9a-f]{16,80}", outbound_id):
            raise ValueError("invalid outbound id")
        kind = str(spec.get("kind") or "notification")[:64]
        source = str(spec.get("source_task_id") or "unknown")[:180]
        summary = str(spec.get("summary") or "")[:420]
        body = str(spec.get("body") or "")[:1800]
        payload_type = str(spec.get("payload_type") or "text")[:20]
        exclusions = spec.get("exclusions") if isinstance(spec.get("exclusions"), dict) else {}
        fragments = [x.get("text") for x in exclusions.get("fragments", []) if isinstance(x, dict)]
        combined = summary + "\n" + body
        redacted = any(isinstance(x, str) and x and x in combined for x in fragments)
        if redacted:
            summary = "一条主动外发已按遗忘要求隐藏内容"
            body = "内容已按遗忘要求隐藏。"
        now = int(time.time())
        created = spec.get("accepted_at") if type(spec.get("accepted_at")) is int else now
        mid = "outbound:" + outbound_id
        marker = f"[主动外发:{kind}] {summary or source}"
        note = f"外发已接受｜类型:{kind}｜来源:{source}｜摘要:{summary or payload_type}"
        context = json.dumps({"automation": {"kind": "outbound_writeback"},
                              "outbound": {"id": outbound_id, "kind": kind, "source_task_id": source,
                                           "payload_type": payload_type, "redacted": redacted}},
                             ensure_ascii=False, separators=(",", ":"))
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("""INSERT OR IGNORE INTO turn(session,message,context,state,answer,created,message_id)
                VALUES(?,?,?,?,?,?,?)""", (session, marker[:1200], context, "done", body[:1800], created, mid))
            if not cur.rowcount:
                return {"status": "duplicate", "redacted": redacted}
            db.execute("INSERT INTO session_note(session,note,created) VALUES(?,?,?)",
                       (session, note[:400], created))
        return {"status": "redacted" if redacted else "recorded", "redacted": redacted}

    # ---- delivery and task status ops -------------------------------------

    def deliver_file(self, session, spec):
        if not isinstance(spec, dict):
            raise ValueError("invalid delivery spec")
        relpath = spec.get("path")
        workspace = self.workspace(session)
        if not isinstance(relpath, str) or not relpath or relpath.startswith("/") or ".." in relpath.split("/"):
            return {"status": "rejected", "error": "path must stay inside the workspace"}
        target = workspace / relpath
        try:
            target.resolve().relative_to(workspace.resolve())
        except ValueError:
            return {"status": "rejected", "error": "path must stay inside the workspace"}
        if target.is_symlink() or not target.is_file():
            return {"status": "not_found", "error": "工作区里没有这个文件"}
        body = target.read_bytes()
        if not 0 < len(body) <= session_ledger.MAX_FILE:
            return {"status": "too_large", "error": "文件超过直传上限"}
        with self.control_lock:
            entry = self.current.get(session)
        with closing(self.ledger()) as ledger:
            task = session_ledger.active_task(ledger, session)
            if task is None:
                return {"status": "task_not_active", "error": "当前没有进行中的任务"}
            revision = task["revision"]
            expected = spec.get("expected_revision")
            if type(expected) is int and expected != revision:
                return {"status": "revision_mismatch", "current_revision": revision}
            filename = spec.get("filename") if isinstance(spec.get("filename"), str) else target.name
            result = session_ledger.register_delivery(
                ledger, delivery_id=uuid4().hex, task_id=task["id"], revision=revision,
                filename=filename, body=body, target="owner", now=int(time.time()), note=spec.get("note"))
            result["task_id"] = task["id"]
            result["current_revision"] = revision
            return result

    def task_status(self, session):
        with closing(self.ledger()) as ledger:
            task = session_ledger.active_task(ledger, session)
            if task is None:
                recent = ledger.execute(
                    "SELECT id FROM task WHERE session=? ORDER BY id DESC LIMIT 1", (session,)).fetchone()
                if recent is None:
                    return {"active": False}
                return {"active": False, "last": session_ledger.task_summary(ledger, recent["id"])}
            return {"active": True, **session_ledger.task_summary(ledger, task["id"])}


def parse_decision(raw):
    if not raw:
        return None
    text = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    match = re.search(r"\{[^{}]*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") not in CLASSIFY_KINDS:
        return None
    return data


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        data = json.loads(self.rfile.readline(qq_images.WIRE_LIMIT))
        session = data["session"]
        if not valid_session(session):
            return
        if set(data) == {"session", "pending_turn"} and type(data["pending_turn"]) is int:
            reply = self.server.runtime.wait_for_turn(session, data["pending_turn"])
        elif set(data) == {"session", "agent_control"}:
            try:
                reply = self.server.runtime.control(session, data["agent_control"])
            except ValueError:
                return
        elif set(data) == {"session", "reset_history"} and data["reset_history"] is True:
            reply = self.server.runtime.reset_history(session)
        elif set(data) == {"session", "history"}:
            try:
                reply = self.server.runtime.search_history(session, data["history"])
            except ValueError as exc:
                reply = {"status": "rejected", "error": str(exc)}
        elif set(data) == {"session", "record_outbound"}:
            try:
                reply = self.server.runtime.record_outbound(session, data["record_outbound"])
            except ValueError as exc:
                reply = {"status": "rejected", "error": str(exc)}
        elif set(data) == {"session", "deliver_file"}:
            try:
                reply = self.server.runtime.deliver_file(session, data["deliver_file"])
            except ValueError as exc:
                reply = {"status": "rejected", "error": str(exc)}
        elif set(data) == {"session", "task_status"} and data["task_status"] is True:
            reply = self.server.runtime.task_status(session)
        else:
            text = data.get("text")
            if not isinstance(text, str) or len(text.encode()) > 6000 or (not text and not data.get("images")):
                return
            reply = self.server.runtime.submit(session, text, json.dumps(data.get("context", {}), ensure_ascii=False),
                                              data.get("images"), message_id=data.get("message_id"))
        self.wfile.write(json.dumps({"reply": reply}, ensure_ascii=False).encode() + b"\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, default=None)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("run under the agent service account")
    Path(SOCKET).unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(SOCKET, Handler) as server:
        os.chmod(SOCKET, 0o660)
        server.runtime = Runtime(args.state, args.ledger)
        server.serve_forever()


if __name__ == "__main__":
    main()
