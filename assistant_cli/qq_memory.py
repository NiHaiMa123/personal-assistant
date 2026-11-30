"""Owner-only, read-only QQ memory commands. No vendor or model calls."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hmac
import re
import sqlite3

from .context import build_context
from .backup import on_recovery_hold

_UNAVAILABLE = "记忆暂时不可用，请稍后再试。"
_COMMAND = re.compile(r"(查记忆|查旧记忆) ([^\s\x00-\x1f]{1,48})")


class MemoryReplies:
    """Claim each inbound request once, even if a send has an ambiguous result."""

    def __init__(self, memory_path, receipt_path, *, scope):
        self.path, self.receipts, self.scope = memory_path, receipt_path, scope

    def reply(self, event, owner, now):
        if (not owner or event.chat_scope != "c2c" or event.chat_id != owner
                or not hmac.compare_digest(event.user_id, owner)):
            return None
        match = _COMMAND.fullmatch(event.content.strip())
        mid = event.message_id
        if not match or not isinstance(mid, str) or not 1 <= len(mid) <= 256:
            return None
        try:
            with closing(sqlite3.connect(self.receipts, timeout=1)) as receipt, receipt:
                if on_recovery_hold(receipt):
                    return None
                receipt.execute("""CREATE TABLE IF NOT EXISTS qq_memory_claim(
                    message_id TEXT PRIMARY KEY, claimed INTEGER NOT NULL)""")
                receipt.execute("DELETE FROM qq_memory_claim WHERE claimed<?", (now - 7 * 86400,))
                if receipt.execute("INSERT OR IGNORE INTO qq_memory_claim VALUES (?,?)",
                                   (mid, now)).rowcount != 1:
                    return None
        except sqlite3.Error:
            return None
        command, key = match.groups()
        prior = command == "查旧记忆"
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                if on_recovery_hold(db):
                    return None
                db.row_factory = sqlite3.Row
                result = build_context(db, scope=self.scope, query=key, focus=key,
                                       prior=prior, now=now, max_bytes=2400)
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            return _UNAVAILABLE
        if not result["evidence"]:
            if result["status"] == "budget_exceeded":
                return "这条记录太长，QQ 查询不会截断记忆原文。"
            return "没找到对应的旧记录。" if prior else "没找到对应的当前记录。"
        lines = ["旧记录" if prior else "当前记录"]
        for record in result["evidence"]:
            date = datetime.fromtimestamp(record["since"], timezone(timedelta(hours=8)))
            lines.append(f'{record["key"]}：{record["value"]}\n记录日期：{date:%Y-%m-%d}｜来源：{record["source"]}')
        if result["omitted"]:
            lines.append("部分记录过长，未显示。")
        return "\n\n".join(lines)
