"""Send newly observed public follow-up changes through the bound owner QQ channel."""
import asyncio
import json
import os
from pathlib import Path
import re
import sys

from assistant_cli.owner_tools import exchange
from deploy.qq_digest import send

STATE = Path("/var/lib/pa-qq")
SERVICE_SESSION = "f" * 64
CHAT_SOCKET = "/run/pa-qq-chat/chat.sock"


def notify(payload):
    return exchange(CHAT_SOCKET, {"tool": "follow-delivery", "session": SERVICE_SESSION,
                                  "text": json.dumps(payload, separators=(",", ":"))}, timeout=20)


def notification_text(items):
    lines = ["关注的公开更新："]
    for n, item in enumerate(items, 1):
        line = f"{n}. {item['topic']}｜{item['text']}"
        if item.get("citations"):
            line += "\n" + item["citations"][0]["url"]
        lines.append(line)
    text = "\n".join(lines)
    if len(text.encode()) > 1800:
        text = text.encode()[:1750].decode(errors="ignore").rsplit("\n", 1)[0] + "\n（更新过多，打开对话查看。）"
    return text


def deliver_once(call=notify, sender=None, *, writeback=None, gateway=None):
    claimed = json.loads(call({"action": "claim"}))
    items = claimed.get("items", [])
    counts = {"claimed": len(items), "accepted": 0, "unknown": 0}
    if not items:
        return counts
    body = notification_text(items)
    if gateway is not None:
        try:
            if gateway.status() != "active":
                gateway.recover()
                if gateway.status() != "active":
                    body += "\n（提示：当前接收网关离线，回复可能无法送达。）"
        except Exception:
            pass
    try:
        receipt = sender(body) if sender else None
    except Exception:
        receipt = None
    if not isinstance(receipt, str) or not receipt.strip():
        counts["unknown"] = len(items)
        return counts
    for item in items:
        try:
            result = json.loads(call({"action": "accept", "token": item["token"], "receipt": receipt.strip()}))
        except Exception:
            continue
        if result.get("status") in ("accepted", "duplicate_accepted"):
            counts["accepted"] += 1
    counts["unknown"] = len(items) - counts["accepted"]
    if counts["accepted"] > 0 and writeback is not None:
        try:
            writeback(items, receipt.strip(), body)
        except Exception:
            pass
    return counts


def main():
    owner = (STATE / "owner").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("invalid owner")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    from assistant_cli import outbound_bus
    import hashlib, time
    def _wb(items, receipt, body):
        if not Path(CHAT_SOCKET).exists():
            return False
        tokens = ",".join(str(i.get("token", "")) for i in items)
        oid = hashlib.sha256(("follow:" + tokens).encode()).hexdigest()
        row = {"id": oid, "kind": "follow", "source_task_id": "follow-batch",
               "session": outbound_bus.owner_session(owner), "payload_type": "text",
               "summary": "关注的公开更新（" + str(len(items)) + "条）", "body": body,
               "accepted_at": int(time.time()), "receipt": receipt}
        return outbound_bus.writeback_via_chat(CHAT_SOCKET, row, timeout=5)
    counts = deliver_once(sender=lambda body: asyncio.run(send(body, owner, cfg)),
                          writeback=_wb, gateway=outbound_bus.SystemdGateway())
    print("QQ follow notifications " + json.dumps(counts, separators=(",", ":")), flush=True)
    return 0 if counts["unknown"] == 0 else 3


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("QQ follow notifications failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(4)
