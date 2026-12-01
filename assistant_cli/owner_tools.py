"""Project capabilities available to every configured personal agent."""
import argparse
import json
import os
import socket
import sys


def exchange(endpoint, data, timeout=55):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint)
        sock.sendall(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(65536))["reply"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=("progress", "orders", "lookup", "project-message"))
    parser.add_argument("text", nargs="?", help="question or explicit instructions; may also be piped via stdin")
    args = parser.parse_args()
    text = args.text
    if text is None and args.tool in ("lookup", "project-message"):
        text = sys.stdin.buffer.read(6001).decode()
    print(exchange("/run/pa-qq-chat/chat.sock", {"tool": args.tool, "session": os.environ["PA_OWNER_SESSION"],
                                                  "text": text or ""}))


if __name__ == "__main__":
    main()
