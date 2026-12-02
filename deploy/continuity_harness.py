"""Shared harness for the continuity oneshots: real daily model, temp state."""
import base64
from contextlib import closing
import os
from pathlib import Path
import secrets
import sqlite3
import socketserver
import struct
import sys
import tempfile
import threading
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assistant_cli import agent_runtime
from assistant_cli.agent_runtime import Runtime
from assistant_cli.qq_chat import Conversation, Handler, request

CLI = os.environ.get("PA_CONTINUITY_DEVIN", "/var/lib/pa-brain/pa-qq-continuity/cli-3000.15.14/bin/devin")
CREDENTIAL = os.environ.get("PA_CONTINUITY_DEVIN_CREDENTIAL", "/var/lib/pa-brain/pa-qq-continuity/data/devin/credentials.toml")


def png_with_markers(width, height, seed):
    """Minimal truecolor PNG whose pixels encode the seed bytes visibly."""
    random = zlib.crc32(seed.encode())
    rows = []
    state = random or 1
    for y in range(height):
        row = bytearray(b"\x00")
        for x in range(width):
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            row += bytes(((state >> 8) & 0xFF, (state >> 16) & 0xFF, (seed[y % len(seed)].encode()[0] + x) & 0xFF))
        rows.append(bytes(row))
    raw = b"".join(rows)
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Harness:
    def __init__(self):
        if not Path(CLI).is_file():
            raise SystemExit("provider_error: continuity Devin CLI is unavailable")
        if not Path(CREDENTIAL).is_file():
            raise SystemExit("provider_error: continuity credential is unavailable")
        agent_runtime.config = lambda workspace=None, selected=None: ("devin", {"binary": CLI, "model": "swe-2-high"})
        self.folder = tempfile.TemporaryDirectory(prefix="pa-continuity-")
        root = Path(self.folder.name)
        self.root = root
        state = root / "agent-state"
        state.mkdir()
        credentials = root / "credentials"
        credentials.mkdir()
        (credentials / "devin-login").symlink_to(CREDENTIAL)
        os.environ["CREDENTIALS_DIRECTORY"] = str(credentials)
        self.agent_socket = root / "agent.sock"
        self.runtime = None
        self.agent_server = None
        self.start_runtime()

    def start_runtime(self):
        self.agent_socket.unlink(missing_ok=True)
        self.runtime = Runtime(self.root / "agent-state")
        self.agent_server = socketserver.ThreadingUnixStreamServer(str(self.agent_socket), agent_runtime.Handler)
        self.agent_server.runtime = self.runtime
        threading.Thread(target=self.agent_server.serve_forever, daemon=True).start()

    def restart_runtime(self):
        """Simulate a service restart: processes die, native sessions reload."""
        self.runtime.close()
        self.agent_server.shutdown()
        self.agent_server.server_close()
        self.agent_socket.unlink(missing_ok=True)
        self.start_runtime()

    def send(self, session, text, label, images=None, wait=600, forget_version=None):
        mid = "continuity-" + label + "-" + secrets.token_hex(4)
        memory = {"available": True, "records": [], "forget_version": 0}
        if forget_version is not None:
            memory["forget_version"] = forget_version
        payload = {"session": session, "text": text,
                   "context": {"message_id": mid, "memory": memory}, "message_id": mid}
        if images:
            payload["images"] = images
        import json as jsonlib, socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(90)
            client.connect(str(self.agent_socket))
            client.sendall(jsonlib.dumps(payload).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(1 << 16)
                if not chunk:
                    break
                data += chunk
        answer = jsonlib.loads(data)["reply"]
        deadline = 0
        while isinstance(answer, dict) and type(answer.get("pending_turn")) is int:
            answer = self.runtime.wait_for_turn(session, answer["pending_turn"], 60)
            deadline += 60
            if deadline > wait:
                raise SystemExit("goal_stalled: turn never finished")
        if not isinstance(answer, str) or not answer.strip():
            raise SystemExit("provider_error: model returned no answer")
        lowered = answer.lower()
        if "限流" in answer or "rate" in lowered and "limit" in lowered:
            raise SystemExit("rate_limit: real model was rate limited")
        print(f"{label}: {answer[:400]}", flush=True)
        return answer

    def workspace(self, session):
        return self.root / "agent-state" / "workspaces" / session

    def ledger(self):
        db = sqlite3.connect(self.root / "agent-state" / "ledger.sqlite")
        db.row_factory = sqlite3.Row
        return db

    def close(self):
        try:
            self.runtime.close()
            self.agent_server.shutdown()
        finally:
            self.folder.cleanup()
