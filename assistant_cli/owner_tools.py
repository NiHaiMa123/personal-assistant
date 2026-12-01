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
    parser.add_argument("tool", choices=("progress", "project-control", "ops", "follow", "orders", "lookup", "brief", "knowledge", "location", "reset", "reminders", "project-message", "select-agent"))
    parser.add_argument("text", nargs="?", help="question or explicit instructions; may also be piped via stdin")
    args = parser.parse_args()
    text = args.text
    if args.tool == "select-agent":
        from .agent_runtime import config
        if text not in ("devin", "claude", "codex"):
            parser.error("choose devin, claude or codex")
        _, options = config(selected=text)
        binary = shutil.which(options["binary"])
        if not binary:
            parser.exit(1, f"{text} 未安装，原主脑继续使用。\n")
        if text != "devin":
            status = ["login", "status"] if text == "codex" else ["auth", "status"]
            try:
                check = subprocess.run([binary, *status], capture_output=True, timeout=20)
            except subprocess.TimeoutExpired:
                parser.exit(1, f"{text} 的登录检查超时，原主脑继续使用。\n")
            if check.returncode:
                parser.exit(1, f"{text} 在 VPS 的助理账号下尚未登录，原主脑继续使用。\n")
        workspace = Path(os.environ["PA_AGENT_WORKSPACE"])
        with tempfile.NamedTemporaryFile(mode="w", dir=workspace, delete=False) as f:
            f.write(text + "\n")
        os.replace(f.name, workspace / ".assistant-provider")
        print(f"已选择 {text}，下一条消息生效。")
        return
    if text is None and args.tool in ("lookup", "knowledge", "reset", "follow", "reminders", "project-message"):
        text = sys.stdin.buffer.read(6001).decode()
    print(exchange("/run/pa-qq-chat/chat.sock", {"tool": args.tool, "session": os.environ["PA_OWNER_SESSION"],
                                                  "text": text or ""}))


if __name__ == "__main__":
    main()
