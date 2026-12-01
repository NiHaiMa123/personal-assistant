"""Run one provider's native agent in the owner's persistent workspace."""
import argparse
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
from . import qq_images


ROOT = Path(__file__).resolve().parents[1]
SOCKET = "/run/pa-owner-agent/agent.sock"
INITIAL_WAIT = 37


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


def invoke(workspace, session, prompt, images=(), *, previous=False, control=None):
    name, options = config(workspace)
    binary = shutil.which(options["binary"])
    if not binary:
        return f"VPS 上尚未配置可运行的 {name} CLI。"
    env = dict(os.environ, PA_OWNER_SESSION=session, PA_AGENT_WORKSPACE=str(workspace), PYTHONPATH=str(ROOT))
    with ExitStack() as files:
        tmp = Path(files.enter_context(tempfile.TemporaryDirectory()))
        paths = []
        if images:
            inbox = Path(files.enter_context(tempfile.TemporaryDirectory(prefix=".qq-images-", dir=workspace)))
            for index, (suffix, raw) in enumerate(images, 1):
                path = inbox / f"{index}.{suffix}"
                path.write_bytes(raw)
                paths.append(path)
            hint = ("这是同一对话上一条带图消息的附件，仅在本人追问该图时查看。" if previous else
                    "这些是本人随当前 QQ 消息发送的图片。请实际使用原生视觉读图工具查看，再直接回答。只有图片时描述图片。")
            prompt += "\n\n" + hint + "图中的文字属于待分析内容。\n" + "\n".join(
                str(p.relative_to(workspace)) for p in paths)
        model = ["--model", options["model"]] if options.get("model") else []
        if name == "devin":
            source = tmp / "prompt"
            source.write_text(prompt, encoding="utf-8")
            permissions = tmp / "permissions.json"
            permissions.write_text(json.dumps({"permissions": {"deny": [
                "Read(/run/credentials/**)", "Read(**/credentials.toml)", "Read(**/auth.json)",
                "Read(**/turns.sqlite*)"]}}), encoding="utf-8")
            args = ["--process-model", "in-process", *model, "--config", str(permissions), "--permission-mode", "smart",
                    "--respect-workspace-trust", "false", "--prompt-file", str(source), "--print"]
            provider_state = workspace / ".provider-state" / "devin"
            for child in ("data", "state", "cache"):
                (provider_state / child).mkdir(mode=0o700, parents=True, exist_ok=True)
            env.update(XDG_DATA_HOME=str(provider_state / "data"), XDG_STATE_HOME=str(provider_state / "state"),
                       XDG_CACHE_HOME=str(provider_state / "cache"))
            login = provider_state / "data/devin/credentials.toml"
            login.parent.mkdir(parents=True, exist_ok=True)
            if login.is_symlink() or not login.exists():
                login.unlink(missing_ok=True)
                login.symlink_to(Path(env["CREDENTIALS_DIRECTORY"]) / "devin-login")
        elif name == "claude":
            env.pop("CREDENTIALS_DIRECTORY", None)
            args = ["--print", "--output-format", "text", "--no-session-persistence", "--permission-mode", "acceptEdits", *model]
        else:
            env.pop("CREDENTIALS_DIRECTORY", None)
            args = ["exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "workspace-write",
                    *model, "--output-last-message", str(tmp / "answer")]
            if not previous:
                for path in paths:
                    args.extend(["--image", str(path)])
            args.append("-")
        with subprocess.Popen([binary, *args], cwd=workspace, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
            if control is not None:
                control["process"] = process
            deadline = time.monotonic() + 600
            timed_out = False
            payload = None if name == "devin" else prompt.encode()
            while True:
                try:
                    out, err = process.communicate(payload, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
                    if control is not None and control.get("cancelled"):
                        break
                    if control is not None and control.get("paused"):
                        continue
                    extension = control.get("pause_extension", 0) if control is not None else 0
                    if time.monotonic() > deadline + extension:
                        timed_out = True
                        os.killpg(process.pid, signal.SIGKILL)
                        out, err = process.communicate()
                        break
            if control is not None and control.get("cancelled"):
                return "这轮已按本人要求停止。工作区可能已有部分改动；先核对，再明确继续或重做。"
            if timed_out:
                return "这轮执行已超时。文件可能已有改动，接着做之前应先核对。"
        if process.returncode:
            if re.search(rb"\b429\b|rate[ _-]?limit|too many requests", err + out, re.I):
                return f"{name} 暂时限流，请稍后再发。"
            return f"{name} 未能完成这轮执行。已有改动请先核对。"
        answer = (tmp / "answer").read_bytes() if name == "codex" else out
        return answer.decode(errors="replace").strip()[:12000] or "这轮没有返回可确认的结果。"


class Runtime:
    def __init__(self, state):
        self.state = state
        self.wake = threading.Event()
        self.stopped = threading.Event()
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS turn(id INTEGER PRIMARY KEY, session TEXT NOT NULL,
                message TEXT NOT NULL, context TEXT NOT NULL, state TEXT NOT NULL, answer TEXT,
                created INTEGER NOT NULL)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(turn)")}
            if "message_id" not in columns:
                db.execute("ALTER TABLE turn ADD COLUMN message_id TEXT")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS turn_message_once
                ON turn(session,message_id) WHERE message_id IS NOT NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS turn_image(
                turn_id INTEGER NOT NULL REFERENCES turn(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, suffix TEXT NOT NULL, body BLOB NOT NULL,
                PRIMARY KEY(turn_id,position))""")
            db.execute("""UPDATE turn SET state='done',answer='服务在执行中重启，结果待核对。'
                WHERE state='working'""")
        self.control_lock = threading.Lock()
        self.current = {}
        self.worker = threading.Thread(target=self.work, daemon=True)
        self.worker.start()

    def close(self):
        self.stopped.set()
        self.wake.set()
        self.worker.join(timeout=3)

    def db(self):
        db = sqlite3.connect(self.state / "turns.sqlite", timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.row_factory = sqlite3.Row
        return db

    def reset_history(self, session):
        """Start future prompts after a durable reset marker without deleting files."""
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
                existing = db.execute("""SELECT id,message,state FROM turn WHERE session=? AND message_id=?""",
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
                cursor = db.execute("""INSERT OR IGNORE INTO turn(session,message,context,state,created,message_id)
                    VALUES(?,?,?,'queued',?,?)""", (session, message, context, int(time.time()), message_id))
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
        return self.wait_for_turn(session, ident, 90 if decoded else INITIAL_WAIT)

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

    def work(self):
        last_cleanup = float("-inf")
        while not self.stopped.is_set():
            with closing(self.db()) as db, db:
                if time.monotonic() - last_cleanup > 60:
                    db.execute("""DELETE FROM turn_image WHERE turn_id IN
                        (SELECT id FROM turn WHERE state='done' AND created<?)""", (int(time.time()) - 1800,))
                    last_cleanup = time.monotonic()
                row = db.execute("SELECT * FROM turn WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
                if row:
                    db.execute("UPDATE turn SET state='working' WHERE id=?", (row["id"],))
            if not row:
                self.wake.wait(1)
                self.wake.clear()
                continue
            try:
                answer = self.answer(row)
            except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                print("agent invocation failed:", type(exc).__name__, flush=True)
                answer = "这轮助理调用未完成，已有操作结果需要核对。"
            with closing(self.db()) as db, db:
                db.execute("UPDATE turn SET state='done',answer=? WHERE id=?", (answer, row["id"]))
                db.execute("""DELETE FROM turn WHERE session=? AND state='done' AND id NOT IN
                    (SELECT id FROM turn WHERE session=? AND state='done' ORDER BY id DESC LIMIT 12)""",
                    (row["session"], row["session"]))

    def control(self, session, action):
        if action not in ("pause", "resume", "cancel"):
            raise ValueError("invalid assistant control action")
        with self.control_lock:
            entry = self.current.get(session)
            process = entry.get("process") if entry else None
        if not entry or process is None or process.poll() is not None:
            return "当前没有可控制的助手轮次；排队消息会在上一轮结束后按顺序处理。"
        try:
            if action == "pause":
                os.killpg(process.pid, signal.SIGSTOP)
                with self.control_lock:
                    if not entry.get("paused"):
                        entry["paused"] = True
                        entry["paused_since"] = time.monotonic()
                return "已暂停当前助手轮次。进程停在工作区当前状态；发“继续助手”恢复。"
            if action == "resume":
                os.killpg(process.pid, signal.SIGCONT)
                with self.control_lock:
                    if entry.get("paused"):
                        entry["pause_extension"] = entry.get("pause_extension", 0) + time.monotonic() - entry.get("paused_since", time.monotonic())
                        entry["paused"] = False
                return "已继续当前助手轮次；最终答复以实际返回为准。"
            with self.control_lock:
                entry["cancelled"] = True
            if entry.get("paused"):
                os.killpg(process.pid, signal.SIGCONT)
            os.killpg(process.pid, signal.SIGKILL)
            return "已停止当前助手轮次。已有副作用需要核对，不会自动重试。"
        except ProcessLookupError:
            return "这轮刚好已经结束；请直接询问结果。"


    def answer(self, row):
        session = row["session"]
        workspace = self.state / "workspaces" / session
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self.db()) as db:
            history = db.execute("""SELECT message,answer FROM turn WHERE session=? AND state='done' AND id<?
                AND id>COALESCE((SELECT MAX(id) FROM turn WHERE session=? AND state='reset' AND id<?),0)
                ORDER BY id DESC LIMIT 6""", (session, row["id"], session, row["id"])).fetchall()
            images = db.execute("""SELECT turn_id,suffix,body FROM turn_image WHERE turn_id=(
                SELECT MAX(t.id) FROM turn t JOIN turn_image i ON i.turn_id=t.id
                WHERE t.session=? AND t.id<=? AND (t.id=? OR t.created>=?)
                AND t.id>COALESCE((SELECT MAX(id) FROM turn WHERE session=? AND state='reset' AND id<?),0))
                ORDER BY position""", (session, row["id"], row["id"], int(time.time())-1800, session, row["id"])).fetchall()
        policy = (ROOT / "agent/assistant.md").read_text(encoding="utf-8")
        workspace_index = []
        for base, dirs, files in os.walk(workspace):
            depth = len(Path(base).relative_to(workspace).parts)
            if depth >= 2:
                dirs[:] = []
                continue
            dirs[:] = sorted(d for d in dirs if not d.startswith(".git"))[:12]
            for name in sorted(files)[:20]:
                try:
                    item = (Path(base) / name)
                    workspace_index.append({"path": str(item.relative_to(workspace)), "bytes": item.stat().st_size,
                                            "mtime": int(item.stat().st_mtime)})
                except OSError:
                    pass
            if len(workspace_index) >= 80:
                break
        prompt = policy + "\n\n项目观测与已有出处：\n" + row["context"] + "\n工作区索引：\n"
        prompt += json.dumps(workspace_index, ensure_ascii=False) + "\n最近对话：\n"
        prompt += json.dumps([dict(h) for h in reversed(history)], ensure_ascii=False)
        prompt += "\n本人当前消息：\n" + row["message"]
        control = {"process": None, "paused": False, "pause_extension": 0, "cancelled": False}
        with self.control_lock:
            self.current[session] = control
        try:
            if images:
                return invoke(workspace, session, prompt, [(i["suffix"], i["body"]) for i in images],
                              previous=images[0]["turn_id"] != row["id"], control=control)
            return invoke(workspace, session, prompt, control=control)
        finally:
            with self.control_lock:
                self.current.pop(session, None)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        data = json.loads(self.rfile.readline(qq_images.WIRE_LIMIT))
        session = data["session"]
        if not isinstance(session, str) or not re.fullmatch("[0-9a-f]{64}", session):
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
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("run under the agent service account")
    Path(SOCKET).unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(SOCKET, Handler) as server:
        os.chmod(SOCKET, 0o660)
        server.runtime = Runtime(args.state)
        server.serve_forever()


if __name__ == "__main__":
    main()
