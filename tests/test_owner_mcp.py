import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

from assistant_cli.agent_runtime import Runtime
from assistant_cli.provider_print import write_print_mode_mcp_config
from tests.acp_fixture import install as install_fake_acp

SESSION = "d" * 64


class UnixEcho:
    def __init__(self, path, reply):
        self.path = str(path); self.reply = reply; self.requests = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path); self.sock.listen(4); self.sock.settimeout(5)
        self.thread = threading.Thread(target=self.run, daemon=True); self.thread.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except (OSError, socket.timeout):
                return
            with conn:
                data = b""
                while b"\n" not in data and len(data) < 300000:
                    part = conn.recv(65536)
                    if not part: break
                    data += part
                if data:
                    try: self.requests.append(json.loads(data.splitlines()[0]))
                    except ValueError: pass
                conn.sendall((json.dumps(self.reply, ensure_ascii=False) + "\n").encode())

    def close(self):
        try: self.sock.close()
        finally: self.thread.join(2)


def read_mcp_message(proc):
    first = proc.stdout.readline()
    if not first:
        raise AssertionError("MCP server exited")
    if first.lstrip().startswith(b"{"):
        return json.loads(first.decode("utf-8"))
    headers = {}
    line = first
    while line not in (b"\r\n", b"\n"):
        if not line:
            raise AssertionError("MCP server exited")
        key, value = line.decode().split(":", 1)
        headers[key.lower()] = value.strip()
        line = proc.stdout.readline()
    return json.loads(proc.stdout.read(int(headers["content-length"])))


def read_framed_mcp_message(proc):
    headers = {}
    while True:
        line = proc.stdout.readline()
        if not line:
            raise AssertionError("MCP server exited")
        if line in (b"\r\n", b"\n"):
            break
        key, value = line.decode().split(":", 1)
        headers[key.lower()] = value.strip()
    return json.loads(proc.stdout.read(int(headers["content-length"])))


def send_mcp(proc, obj):
    proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
    proc.stdin.flush()


class OwnerMcpTests(unittest.TestCase):
    def test_initialize_tools_and_socket_routed_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = UnixEcho(root / "chat.sock", {"reply": json.dumps({"status": "ok", "records": []})})
            agent = UnixEcho(root / "agent.sock", {"status": "ok", "delivery_id": 3})
            self.addCleanup(chat.close); self.addCleanup(agent.close)
            env = dict(os.environ)
            env.update(PA_OWNER_SESSION=SESSION, PA_OWNER_CHAT_SOCK=chat.path,
                       PA_OWNER_AGENT_SOCK=agent.path, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            proc = subprocess.Popen([sys.executable, "-m", "assistant_cli.owner_mcp_server"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.addCleanup(proc.kill)
            send_mcp(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            init = read_mcp_message(proc)
            self.assertEqual(init["result"]["serverInfo"]["name"], "pa-owner")
            send_mcp(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            send_mcp(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = read_mcp_message(proc)["result"]["tools"]
            names = {row["name"] for row in tools}
            self.assertTrue({"memory", "profile", "reminders", "schedule", "brief", "knowledge", "reset", "follow",
                             "ops", "progress", "project-control", "project-message", "project_control", "project_message", "orders", "location",
                             "history", "deliver_file"} <= names)
            send_mcp(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "memory", "arguments": {"action": "query", "query": "写作"}}})
            response = read_mcp_message(proc)
            self.assertFalse(response["result"]["isError"])
            self.assertEqual(json.loads(response["result"]["content"][0]["text"])["status"], "ok")
            self.assertEqual(chat.requests[-1], {"session": SESSION, "tool": "memory", "text": '{"action":"query","query":"写作"}'})
            memory_schema = next(row["inputSchema"] for row in tools if row["name"] == "memory")
            self.assertIn("write", memory_schema["properties"]["action"]["enum"])
            self.assertFalse(memory_schema["additionalProperties"])
            send_mcp(proc, {"jsonrpc": "2.0", "id": 35, "method": "tools/call", "params": {
                "name": "project-message", "arguments": {"instruction": "继续处理项目验收"}}})
            read_mcp_message(proc)
            self.assertEqual(chat.requests[-1]["tool"], "project-message")
            self.assertEqual(chat.requests[-1]["text"], "继续处理项目验收")
            send_mcp(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "deliver_file", "arguments": {"path": "notes/report.md", "mime": "text/markdown"}}})
            response = read_mcp_message(proc)
            self.assertEqual(json.loads(response["result"]["content"][0]["text"])["delivery_id"], 3)
            self.assertEqual(agent.requests[-1]["deliver_file"]["path"], "notes/report.md")
            self.assertEqual(set(agent.requests[-1]), {"session", "deliver_file"})
            proc.stdin.close(); proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)

    def test_fake_acp_session_new_and_load_receive_owner_mcp_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_state = install_fake_acp(self, root)
            runtime = Runtime(root / "state")
            self.addCleanup(runtime.close)
            answer = runtime.submit(SESSION, "ping", "{}", message_id="mcp-1")
            self.assertIn("echo:", answer)
            state = json.loads((fake_state / "fake-session-1.json").read_text())
            servers = state["mcpServers"]
            self.assertEqual(len(servers), 1)
            server = servers[0]
            self.assertEqual(server["name"], "pa-owner")
            self.assertEqual(server["args"], ["-m", "assistant_cli.owner_mcp_server"])
            env = {row["name"]: row["value"] for row in server["env"]}
            self.assertEqual(env["PA_OWNER_SESSION"], SESSION)
            self.assertEqual(env["PA_OWNER_CHAT_SOCK"], "/run/pa-qq-chat/chat.sock")
            self.assertEqual(env["PA_OWNER_AGENT_SOCK"], "/run/pa-owner-agent/agent.sock")

    def test_print_mode_writes_claude_and_codex_mcp_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            claude = write_print_mode_mcp_config("claude", home / "claude-home", SESSION)
            self.assertIn("--mcp-config", claude["args"])
            config = json.loads(Path(claude["args"][-1]).read_text())
            server = config["mcpServers"]["pa-owner"]
            self.assertEqual(server["env"]["PA_OWNER_SESSION"], SESSION)
            codex = write_print_mode_mcp_config("codex", home / "codex-home", SESSION)
            toml = (home / "codex-home" / "codex" / "config.toml").read_text()
            self.assertIn("[mcp_servers.pa-owner]", toml)
            self.assertIn("assistant_cli.owner_mcp_server", toml)
            self.assertEqual(codex["env"]["CODEX_HOME"], str(home / "codex-home" / "codex"))

    def test_content_length_framed_requests_receive_content_length_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ)
            env.update(PA_OWNER_SESSION=SESSION, PA_OWNER_CHAT_SOCK=str(root / "c.sock"),
                       PA_OWNER_AGENT_SOCK=str(root / "a.sock"), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            proc = subprocess.Popen([sys.executable, "-m", "assistant_cli.owner_mcp_server"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.addCleanup(proc.kill)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
            proc.stdin.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            proc.stdin.flush()
            init = read_framed_mcp_message(proc)
            self.assertEqual(init["result"]["serverInfo"]["name"], "pa-owner")
            proc.stdin.close(); proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
