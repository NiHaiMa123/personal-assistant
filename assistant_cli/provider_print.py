"""Print-mode provider adapter for Claude Code and Codex CLI.

Unlike Devin's persistent ACP process these CLIs are exposed as bounded
print-mode subprocesses.  The adapter presents the small client surface used by
NativeSession (request/wait/notify/close) while each prompt runs in its own
process group in the same workspace, so cancellation and timeouts can reap it
cleanly.  Provider-specific command arguments remain configurable; fixtures in
tests implement the same stdout JSON-lines shape.
"""

import base64
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import threading
import time

from .dev_session import AcpError, PendingCall, redact
from .owner_mcp_server import process_config

DEFAULT_ARGS = {
    "claude": ["-p", "--output-format", "stream-json", "--verbose"],
    "codex": ["exec", "--json"],
}
MAX_PROVIDER_TIMEOUT = 1800


def _texts(value):
    found = []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        for item in value:
            found.extend(_texts(item))
    elif isinstance(value, dict):
        if value.get("type") == "text" and isinstance(value.get("text"), str):
            found.append(value["text"])
        for key in ("content", "message", "item", "delta", "result"):
            if key in value:
                found.extend(_texts(value[key]))
    return found


def extract_output(line):
    """Extract visible text and tool labels from one stdout line."""
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return line.strip(), None
    if not isinstance(event, dict):
        return "", None
    kind = str(event.get("type") or event.get("event") or "")
    texts = _texts(event)
    text = "".join(texts) if kind in {"assistant", "assistant_message", "message", "item.completed", "result"} else ""
    tool = None
    if kind in {"tool_use", "tool_call", "item.started"}:
        name = event.get("name") or event.get("tool_name") or (event.get("item") or {}).get("name")
        if name:
            tool = redact(str(name), 160)
    if not text and kind in {"result", "final"}:
        text = "".join(_texts(event))
    return text, tool


def flatten_blocks(blocks, workspace):
    """Render ACP blocks as provider input; images become workspace files."""
    parts = []
    image_dir = Path(workspace) / "provider-input"
    index = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "image" and block.get("data"):
            try:
                raw = base64.b64decode(block["data"], validate=True)
            except (ValueError, TypeError):
                continue
            if len(raw) > 5 * 1024 * 1024:
                parts.append("[一张图片因超过 5 MiB 未传给 print-mode 主脑]")
                continue
            image_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            mime = str(block.get("mimeType") or "image/png")
            suffix = {"image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(mime, ".png")
            index += 1
            path = image_dir / f"image-{int(time.time())}-{index}{suffix}"
            path.write_bytes(raw)
            path.chmod(0o600)
            parts.append(f"[本人图片已保存为工作区文件 {path.relative_to(workspace)}，请先读取该图片再回答]")
    return "\n\n".join(part for part in parts if part)


def write_print_mode_mcp_config(provider, data_home, session):
    """Write provider-native MCP client configuration and return CLI/env additions."""
    session = session or os.environ.get("PA_OWNER_SESSION", "")
    root = Path(__file__).resolve().parents[1]
    config = process_config(session, root)
    if provider == "claude":
        path = Path(data_home) / "pa-owner-mcp.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"pa-owner": config}}, ensure_ascii=False, indent=2), encoding="utf-8")
        path.chmod(0o600)
        return {"args": ["--mcp-config", str(path)], "env": {}}
    if provider == "codex":
        home = Path(data_home) / "codex"
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env_lines = "".join(f"{key} = {json.dumps(value)}\n" for key, value in config["env"].items())
        text = ("[mcp_servers.pa-owner]\ncommand = " + json.dumps(config["command"]) +
                "\nargs = " + json.dumps(config["args"]) + "\n\n[mcp_servers.pa-owner.env]\n" + env_lines)
        path = home / "config.toml"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return {"args": [], "env": {"CODEX_HOME": str(home)}}
    return {"args": [], "env": {}}


class PrintProviderClient:
    def __init__(self, provider, binary, workspace, data_home, on_notification, on_request, on_close,
                 extra_env=None, args=None, timeout=930):
        if provider not in DEFAULT_ARGS:
            raise ValueError("unsupported print provider")
        self.provider = provider
        self.binary = binary
        self.workspace = Path(workspace)
        self.data_home = Path(data_home)
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_close = on_close
        self.extra_env = dict(extra_env or {})
        self.args = list(args) if args is not None else list(DEFAULT_ARGS[provider])
        self.timeout = min(max(int(timeout), 30), MAX_PROVIDER_TIMEOUT)
        self.proc = None
        self.closed = False
        self.stateless = True
        self.lock = threading.RLock()
        self.next_id = 1

    def is_ready(self):
        return not self.closed

    def start(self):
        binary = shutil.which(self.binary) or self.binary
        if not binary or not Path(binary).exists() and not shutil.which(str(binary)):
            raise AcpError("provider_binary_missing")
        self.binary = str(binary)
        self.data_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner_session = self.extra_env.get("PA_OWNER_SESSION", "")
        mcp = write_print_mode_mcp_config(self.provider, self.data_home, owner_session)
        if mcp["args"] and "--mcp-config" not in self.args:
            self.args.extend(mcp["args"])
        self.extra_env.update(mcp["env"])

    def _environment(self):
        env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TMPDIR")
               if key in os.environ}
        env.update(NO_COLOR="1", TERM="dumb", CI="1",
                   XDG_DATA_HOME=str(self.data_home / "data"),
                   XDG_STATE_HOME=str(self.data_home / "state"),
                   XDG_CACHE_HOME=str(self.data_home / "cache"))
        for directory in (env["XDG_DATA_HOME"], env["XDG_STATE_HOME"], env["XDG_CACHE_HOME"]):
            Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        env.update(self.extra_env)
        return env

    def request(self, method, params):
        if method != "session/prompt":
            raise AcpError("unsupported_provider_method")
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise AcpError("provider_busy")
            ident = self.next_id
            self.next_id += 1
            pending = PendingCall()
            prompt = flatten_blocks(params.get("prompt") or [], self.workspace)
            command = [self.binary, *self.args]
            self.proc = subprocess.Popen(command, cwd=str(self.workspace), env=self._environment(),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                         start_new_session=True)
        worker = threading.Thread(target=self._run_prompt, args=(self.proc, pending, prompt),
                                  name=f"pa-{self.provider}-prompt", daemon=True)
        worker.start()
        return ident, pending

    def _run_prompt(self, proc, pending, prompt):
        output = []
        error = None
        try:
            try:
                proc.stdin.write(prompt + "\n")
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            deadline = time.monotonic() + self.timeout
            while True:
                if time.monotonic() > deadline:
                    error = "provider_timeout"
                    self._kill(proc)
                    break
                ready, _, _ = select.select([proc.stdout], [], [], 0.1)
                line = proc.stdout.readline() if ready else ""
                if line:
                    text, tool = extract_output(line.rstrip("\n"))
                    if text:
                        output.append(text)
                        self.on_notification({"method": "session/update", "params": {"update": {
                            "sessionUpdate": "agent_message_chunk", "content": {"text": text}}}})
                    if tool:
                        self.on_notification({"method": "session/update", "params": {"update": {
                            "sessionUpdate": "tool_call_update", "status": "completed", "title": tool}}})
                    continue
                if proc.poll() is not None:
                    break
                time.sleep(0.03)
            rc = proc.wait(timeout=2)
            if error is None and rc not in (0, -signal.SIGTERM, -signal.SIGKILL):
                error = f"provider_exit_{rc}"
        except Exception as exc:
            error = type(exc).__name__
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        if error:
            pending.message = {"error": {"code": -32000, "message": error}}
        else:
            pending.message = {"result": {"stopReason": "end_turn"}}
        pending.ready.set()
        with self.lock:
            if self.proc is proc:
                self.proc = None

    def wait(self, pending, timeout):
        if not pending.ready.wait(timeout):
            raise TimeoutError("provider_timeout")
        message = pending.message or {}
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            raise AcpError(str(error.get("message") or "provider_error"), error.get("code"))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _kill(self, proc):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def notify(self, method, params):
        if method != "session/cancel":
            return
        with self.lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            self._kill(proc)

    def close(self):
        self.closed = True
        with self.lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            self._kill(proc)

    def respond(self, ident, result):
        return False

    def reject_request(self, ident, message="unsupported client method"):
        return False
