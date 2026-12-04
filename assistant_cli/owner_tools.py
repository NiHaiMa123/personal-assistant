"""Project capabilities available to every configured personal agent."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile


def exchange(endpoint, data, timeout=55):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint)
        sock.sendall(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(65536))["reply"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=("progress", "project-control", "ops", "follow", "orders", "lookup", "brief", "knowledge", "location", "reset", "reminders", "schedule", "profile", "memory", "history", "project-message", "host", "jobs", "policy", "watch"))
    parser.add_argument("text", nargs="?", help="question or explicit instructions; may also be piped via stdin")
    args = parser.parse_args()
    text = args.text
    if text is None and args.tool in ("lookup", "knowledge", "reset", "follow", "reminders", "schedule", "profile", "memory", "history", "project-message", "host", "jobs", "policy", "watch"):
        text = sys.stdin.buffer.read(6001).decode()
    endpoint = os.environ.get("PA_OWNER_TOOLS_SOCKET", "/run/pa-qq-chat/chat.sock")
    print(exchange(endpoint, {"tool": args.tool, "session": os.environ["PA_OWNER_SESSION"],
                              "text": text or ""}))


if __name__ == "__main__":
    main()
