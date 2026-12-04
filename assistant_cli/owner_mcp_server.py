"""Owner capability MCP server over stdio JSON-RPC 2.0.

The server is deliberately small and dependency-free. It does not open the
owner databases directly: every privileged operation is forwarded through the
existing pa-qq-chat / pa-owner-agent Unix sockets, preserving service-account
and permission separation. Both standard MCP Content-Length frames and plain
newline-delimited JSON messages are accepted for local test fixtures.
"""
import json
import os
from pathlib import Path
import socket
import sys

CHAT_SOCKET = "/run/pa-qq-chat/chat.sock"
AGENT_SOCKET = "/run/pa-owner-agent/agent.sock"
MAX_FRAME = 1024 * 1024
PROTOCOL_VERSION = "2024-11-05"


def acp_server_config(session, root, python="/usr/bin/python3"):
    """ACP v1 stdio MCP server configuration for one owner session."""
    return {"name": "pa-owner", "command": python,
            "args": ["-m", "assistant_cli.owner_mcp_server"],
            "env": [
                {"name": "PA_OWNER_SESSION", "value": str(session)},
                {"name": "PA_OWNER_CHAT_SOCK", "value": CHAT_SOCKET},
                {"name": "PA_OWNER_AGENT_SOCK", "value": AGENT_SOCKET},
                {"name": "PYTHONPATH", "value": str(root)},
            ]}


def process_config(session, root, python="/usr/bin/python3"):
    """Command configuration useful for print-mode MCP client config files."""
    return {"command": python, "args": ["-m", "assistant_cli.owner_mcp_server"],
            "env": {"PA_OWNER_SESSION": str(session), "PA_OWNER_CHAT_SOCK": CHAT_SOCKET,
                    "PA_OWNER_AGENT_SOCK": AGENT_SOCKET, "PYTHONPATH": str(root)}}


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def _any_json(description):
    return {"type": "object", "description": description, "additionalProperties": True}


def action_schema(actions, fields):
    """Action enum plus the complete field vocabulary; the socket validator remains authoritative."""
    properties = {"action": {"type": "string", "enum": sorted(actions)}}
    properties.update(fields)
    return {"type": "object", "properties": properties, "required": ["action"], "additionalProperties": False}


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
TIME = {"type": ["integer", "string"]}
MEMORY = action_schema({"query", "write", "forget", "extract"}, {
    "query": STRING, "limit": INTEGER, "offset": INTEGER, "since": TIME, "until": TIME, "at": TIME, "kind": STRING, "key": STRING, "value": STRING,
    "role": {"type": "string", "enum": ["baseline", "exception"]}, "valid_from": TIME, "valid_to": TIME,
    "source_message_id": STRING, "assertion": {"type": "string", "enum": ["owner_statement", "assistant_inference"]},
    "record_ids": {"type": "array", "items": INTEGER, "maxItems": 20}, "fragment": STRING})
REMINDERS = action_schema({"create", "list", "preview", "reschedule", "complete", "cancel", "unknown"}, {
    "task_id": STRING, "title": STRING, "due": TIME, "expected": INTEGER, "reason": STRING})
SCHEDULE = action_schema({"create", "list", "preview", "edit", "cancel"}, {
    "schedule_id": STRING, "expected": INTEGER, "kind": STRING, "instruction": STRING,
    "condition": {"type": "object"}, "notify_scope": STRING, "cron": STRING,
    "run_at": TIME, "time": STRING, "weekday": STRING, "expression": STRING})
KNOWLEDGE = action_schema({"query", "record"}, {
    "topic": STRING, "version": STRING, "kind": STRING, "url": STRING, "published": TIME,
    "finding": STRING, "signal": STRING, "observed": INTEGER})
RESET = action_schema({"record", "query"}, {
    "product": STRING, "cycle": STRING, "event_type": STRING, "post": {"type": "object"}})
FOLLOW = action_schema({"follow", "unfollow", "seen", "pending"}, {
    "scope": STRING, "topic": STRING, "product": STRING, "token": STRING, "expires": INTEGER})
PROJECT_CONTROL = action_schema({"pause", "resume", "status"}, {})


TOOLS = [
    ("memory", "Owner memory write/query/forget maintenance", MEMORY),
    ("profile", "Read, set, or forget confirmed owner profile attributes", action_schema(
        {"query", "set", "forget", "delete"},
        {"topic": STRING, "attribute": {"type": "string", "enum": ["interest", "preference", "habit", "knowledge_boundary"]},
         "value": STRING, "expires": INTEGER, "status": {"type": "string", "enum": ["confirmed", "candidate"]}})),
    ("reminders", "Create, list, update, or cancel reminders", REMINDERS),
    ("schedule", "Manage proactive scheduled work", SCHEDULE),
    ("brief", "Read today's published daily brief", _schema({})),
    ("knowledge", "Query or maintain bounded public knowledge", KNOWLEDGE),
    ("reset", "Inspect or write reset announcement state", RESET),
    ("follow", "Manage followed public sources", FOLLOW),
    ("ops", "Read local service operations and read-only user dynamic watcher counts", _schema({})),
    ("progress", "Read project progress context", _schema({})),
    ("project-control", "Control the background project runner", PROJECT_CONTROL),
    ("project-message", "Send an instruction to the background project runner", _schema({"instruction": {"type": "string", "minLength": 1, "maxLength": 1800}}, ("instruction",))),
    ("project_control", "Alias of project-control", PROJECT_CONTROL),
    ("project_message", "Alias of project-message", _schema({"instruction": {"type": "string", "minLength": 1, "maxLength": 1800}}, ("instruction",))),
    ("orders", "List recent owner project orders", _schema({})),
    ("location", "Read latest consented owner phone location", _schema({})),
    ("history", "Search owner QQ history with memory-forget filters", _schema(
        {"query": {"type": "string"}, "since": {"type": "integer"}, "until": {"type": "integer"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, ("query",))),
    ("deliver_file", "Register a workspace file for QQ delivery", _schema(
        {"path": {"type": "string"}, "mime": {"type": "string"}, "filename": {"type": "string"}, "name": {"type": "string"}}, ("path",))),
    ("host", "Read live VPS memory, swap, disk, load, system units, and separate read-only work-order / user_watchers counts", _schema({})),
    ("jobs", "Inspect or control registered background jobs and monitor policy", action_schema(
        {"list", "status", "pause", "resume", "restart", "update_monitor_policy", "control"},
        {"job_id": STRING, "control": STRING, "updates": {"type": "object"}})),
    ("policy", "Read or update dynamic runtime and delivery policy", action_schema(
        {"get", "set"},
        {"updates": {"type": "object"}, "digest_time": STRING, "mute_until": {"type": ["integer", "object"]},
         "fast_ack_wait": {"type": "number"}, "compaction_ratio": {"type": "number"},
         "context_window_tokens": INTEGER, "memory_budget_bytes": INTEGER,
         "idle_timeout": INTEGER, "turn_max_limit": INTEGER,
         "swap_fault_mib": INTEGER, "qq_grace_seconds": INTEGER})),
    ("watch", "Subscribe, summarize, pause, update, mute, remove, or check dynamic release/web/JSON watchers (check is manual-only without push sender)", action_schema(
        {"add", "list", "summary", "update", "pause", "resume", "mute", "remove", "check"},
        {"id": STRING, "name": STRING, "kind": {"type": "string", "enum": ["github_release", "webpage_diff", "json_feed"]},
         "target": STRING, "interval_minutes": INTEGER, "rule": STRING, "mute_minutes": INTEGER, "until": TIME, "status": STRING})),
]
ALIASES = {"project_control": "project-control", "project_message": "project-message"}


def unix_exchange(path, payload, timeout=10):
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(data) > 262144:
        raise ValueError("request too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(path)
        client.sendall(data)
        chunks = []
        while sum(map(len, chunks)) <= 262144:
            part = client.recv(65536)
            if not part:
                break
            chunks.append(part)
            if b"\n" in part:
                break
    line = b"".join(chunks).splitlines()[0] if chunks else b""
    return json.loads(line.decode("utf-8"))


def validate_tool_input(name, arguments):
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    if name == "history" and set(arguments) - {"query", "since", "until", "limit"}:
        raise ValueError("invalid history arguments")
    if name == "deliver_file" and set(arguments) - {"path", "mime", "filename", "name"}:
        raise ValueError("invalid delivery arguments")
    if len(json.dumps(arguments, ensure_ascii=False).encode()) > 65536:
        raise ValueError("tool arguments too large")
    return arguments


def call_tool(name, arguments, session, chat_socket, agent_socket):
    arguments = validate_tool_input(name, arguments)
    if name == "deliver_file":
        path = str(arguments.get("path") or "")
        if not path or len(path) > 512 or "\x00" in path:
            raise ValueError("invalid workspace path")
        spec = {"path": path}
        if isinstance(arguments.get("mime"), str):
            spec["mime"] = arguments["mime"]
        filename = arguments.get("filename", arguments.get("name"))
        if isinstance(filename, str):
            spec["filename"] = filename
        return unix_exchange(agent_socket, {"session": session, "deliver_file": spec}, timeout=10)
    routed = ALIASES.get(name, name)
    if routed not in {tool for tool, _, _ in TOOLS} and routed not in {"project-control", "project-message"}:
        raise ValueError("unknown tool")
    if routed == "project-message":
        instruction = arguments.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 1800:
            raise ValueError("project-message requires one bounded instruction")
        text = instruction
    else:
        text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    result = unix_exchange(chat_socket, {"session": session, "tool": routed, "text": text}, timeout=20)
    if isinstance(result, dict) and "reply" in result:
        reply = result["reply"]
        try:
            return json.loads(reply)
        except (TypeError, ValueError):
            return {"text": reply}
    return result


def tool_result(value, error=False):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": value[:60000]}], "isError": bool(error)}


class FramedStdio:
    def __init__(self, stdin, stdout):
        self.stdin = stdin
        self.stdout = stdout
        self.ndjson = False

    def read(self):
        first = self.stdin.readline()
        if not first:
            return None
        if first.startswith(b"{"):
            self.ndjson = True
            if len(first) > MAX_FRAME:
                raise ValueError("oversize frame")
            return json.loads(first.decode("utf-8"))
        self.ndjson = False
        headers = {}
        line = first
        while line not in (b"\r\n", b"\n", b""):
            if len(line) > 8192 or b":" not in line:
                raise ValueError("invalid frame header")
            key, value = line.decode("ascii", "strict").split(":", 1)
            headers[key.strip().lower()] = value.strip()
            line = self.stdin.readline()
        length = int(headers.get("content-length", "0"))
        if not 0 < length <= MAX_FRAME:
            raise ValueError("invalid frame length")
        return json.loads(self.stdin.read(length).decode("utf-8"))

    def write(self, obj):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        if self.ndjson:
            self.stdout.write(body + b"\n")
        else:
            self.stdout.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        self.stdout.flush()


def handle_message(message, session, chat_socket, agent_socket):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "invalid JSON-RPC request"}}
    ident = message.get("id")
    method = message.get("method")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": ident, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "pa-owner", "version": "1"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": ident, "result": {"tools": [
            {"name": name, "description": description, "inputSchema": schema}
            for name, description, schema in TOOLS]}}
    if method == "tools/call":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        name = params.get("name")
        if not isinstance(name, str):
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "invalid tool name"}}
        try:
            if not session:
                raise ValueError("owner session unavailable")
            result = call_tool(name, params.get("arguments") or {}, session, chat_socket, agent_socket)
            return {"jsonrpc": "2.0", "id": ident, "result": tool_result(result)}
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return {"jsonrpc": "2.0", "id": ident, "result": tool_result("owner tool failed: " + detail, error=True)}
    if ident is None:
        return None
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "method not found"}}


def serve():
    session = os.environ.get("PA_OWNER_SESSION", "")
    chat_socket = os.environ.get("PA_OWNER_CHAT_SOCK", CHAT_SOCKET)
    agent_socket = os.environ.get("PA_OWNER_AGENT_SOCK", AGENT_SOCKET)
    transport = FramedStdio(sys.stdin.buffer, sys.stdout.buffer)
    while True:
        try:
            message = transport.read()
        except (ValueError, UnicodeError):
            if not sys.stdout.closed:
                transport.write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if message is None:
            return
        reply = handle_message(message, session, chat_socket, agent_socket)
        if reply is not None:
            transport.write(reply)


if __name__ == "__main__":
    serve()
