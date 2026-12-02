"""Brain-facing tool: hand a workspace file to the owner over QQ.

The brain runs this with the workspace as cwd.  It validates the file,
copies the bytes into the shared delivery ledger under the caller's current
task revision and prints a single JSON line the brain can quote honestly.
The transport daemon performs the actual upload and send; this tool never
claims the file was received."""
import json
import os
from pathlib import Path
import socket
import sys

SOCKET = "/run/pa-owner-agent/agent.sock"


def request(payload, timeout=10):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(os.environ.get("PA_AGENT_SOCKET", SOCKET))
        client.sendall(json.dumps(payload).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(1 << 16)
            if not chunk:
                raise ConnectionError("agent closed the connection")
            data += chunk
    return json.loads(data)["reply"]


def deliver(path, session, *, note=None, expected_revision=None):
    if not os.path.isfile(path) or os.path.islink(path):
        return {"status": "not_found", "error": "没有这个文件"}
    if os.path.getsize(path) == 0:
        return {"status": "empty", "error": "文件是空的"}
    payload = {"path": path}
    if type(expected_revision) is int:
        payload["expected_revision"] = expected_revision
    if isinstance(note, str) and note.strip():
        payload["note"] = note.strip()[:200]
    reply = request({"session": session, "deliver_file": payload})
    return reply if isinstance(reply, dict) else {"status": "error"}


def main(argv):
    session = os.environ.get("PA_QQ_SESSION", "").strip()
    if len(argv) < 2 or not session:
        print(json.dumps({"status": "usage", "error": "usage: pa-deliver <workspace-relative-path>"}, ensure_ascii=False))
        return 2
    expected = None
    args = list(argv[1:])
    if "--expect-revision" in args:
        index = args.index("--expect-revision")
        try:
            expected = int(args[index + 1])
        except (IndexError, ValueError):
            expected = None
        del args[index:index + 2]
    result = deliver(args[0], session, expected_revision=expected)
    if result.get("status") == "registered":
        result["meaning"] = "已登记交付，由传输层实际发出；最终是否送达以账本状态为准"
    elif result.get("status") == "duplicate":
        result["meaning"] = "同一最终版本已登记过，不会重复发送"
    elif result.get("status") == "revision_mismatch":
        result["meaning"] = "任务修订已变化，这次登记被拒绝；需用最新内容重新核对后再交付"
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in ("registered", "duplicate") else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
