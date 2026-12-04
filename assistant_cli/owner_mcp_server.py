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


TOOLS = [
    ("memory", "Owner memory write/query/forget maintenance", _any_json("memory action JSON")),
    ("profile", "Read owner profile packet", _schema({"action": {"type": "string"}, "topic": {"type": "string"}})),
    ("reminders", "Create, list, update, or cancel reminders", _any_json("reminder action JSON")),
    ("schedule", "Manage proactive scheduled work", _any_json("schedule action JSON")),
    ("brief", "Read today's published daily brief", _schema({})),
    ("knowledge", "Query or maintain bounded public knowledge", _any_json("knowledge action JSON")),
    ("reset", "Inspect or write reset announcement state", _any_json("reset action JSON")),
    ("follow", "Manage followed public sources", _any_json("follow action JSON")),
    ("ops", "Read local service operations summary", _schema({})),
    ("progress", "Read project progress context", _schema({})),
    ("project-control", "Control the background project runner", _any_json("project control action JSON")),
    ("project-message", "Send a message to the background project runner", _any_json("project message action JSON")),
    ("project_control", "Alias of project-control", _any_json("project control action JSON")),
    ("project_message", "Alias of project-message", _any_json("project message action JSON")),
    ("orders", "List recent owner project orders", _schema({})),
    ("location", "Read latest consented owner phone location", _schema({})),
    ("history", "Search owner QQ history with memory-forget filters", _schema(
        {"query": {"type": "string"}, "since": {"type": "integer"}, "until": {"type": "integer"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, ("query",))),
    ("deliver_file", "Register a workspace file for QQ delivery", _schema(
        {"path": {"type": "string"}, "mime": {"type": "string"}, "name": {"type": "string"}}, ("path",))),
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
    if name == "deliver_file" and set(arguments) - {"path", "mime", "name"}:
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
        if isinstance(arguments.get("name"), str):
            spec["filename"] = arguments["name"]
        return unix_exchange(agent_socket, {"session": session, "deliver_file": spec}, timeout=10)
    routed = ALIASES.get(name, name)
    if routed not in {tool for tool, _, _ in TOOLS} and routed not in {"project-control", "project-message"}:
        raise ValueError("unknown tool")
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

    def read(self):
        first = self.stdin.readline()
        if not first:
            return None
        if first.startswith(b"{"):
            if len(first) > MAX_FRAME:
                raise ValueError("oversize frame")
            return json.loads(first.decode("utf-8"))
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
