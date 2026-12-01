"""Read-only local reminder echoes for the bound QQ gateway.

These exact commands are answered before the model front door, so private task
titles are displayed locally without entering the native agent context.
"""
from datetime import datetime
import re
import sqlite3
from pathlib import Path

from .backup import on_recovery_hold
from .public_brief import BEIJING

_LIST = re.compile(r"^(?:我的)?待办(?:列表)?[。！!？?]?$|^(?:查看|列出|查询)(?:我的)?待办[。！!？?]?$|^我(?:现在)?有哪些待办[呢吗？?]?$")
_PREVIEW = re.compile(r"^(?:待办复查|复查待办|现在该做什么)[。！!？?]?$")
_UNKNOWN = re.compile(r"^(?:未知回执|待办回执|未确认的提醒)[。！!？?]?$")


def parse(text):
    text = text.strip()
    if _LIST.fullmatch(text): return "list"
    if _PREVIEW.fullmatch(text): return "preview"
    if _UNKNOWN.fullmatch(text): return "unknown"
    return None


def _connect(path):
    path = Path(path).resolve()
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)


def _latest_open(db):
    db.row_factory = sqlite3.Row
    return list(db.execute("""SELECT t.* FROM task_version t
        WHERE t.status='open' AND NOT EXISTS(
            SELECT 1 FROM task_version newer WHERE newer.task_id=t.task_id AND newer.revision>t.revision)
        ORDER BY t.due,t.task_id LIMIT 20"""))


def _stamp(epoch):
    return datetime.fromtimestamp(epoch, BEIJING).strftime("%m-%d %H:%M")


def _task_line(row, index):
    return f"{index}. {row['title']}｜截止北京时间 {_stamp(row['due'])}｜编号 {row['task_id']}｜修订 {row['revision']}"


def _finish(lines, total):
    if total > len(lines) - 1:
        lines.append(f"还有 {total - len(lines) + 1} 条未显示。")
    text = "\n".join(lines)
    return text if len(text.encode()) <= 2400 else text.encode()[:2300].decode(errors="ignore") + "\n（列表过长，已截短。）"


def echo(path, command, now):
    try:
        with _connect(path) as db:
            db.execute("BEGIN")
            if on_recovery_hold(db):
                return "待办库正在恢复核对中。"
            rows = _latest_open(db)
            if command == "list":
                lines = ["当前打开的待办："]
                lines.extend(_task_line(row, n) for n, row in enumerate(rows[:10], 1))
                if len(rows) == 0: lines.append("现在没有打开的待办。")
                return _finish(lines, len(rows))
            if command == "preview":
                due = [row for row in rows if row["changed"] <= now and row["opens"] <= now < row["closes"]]
                lines = ["当前处于复查窗口的待办："]
                lines.extend(_task_line(row, n) for n, row in enumerate(due[:10], 1))
                if not due: lines.append("现在没有处于复查窗口的待办。")
                return _finish(lines, len(due))
            rows = list(db.execute("""SELECT q.task_id,q.revision,q.state,q.changed,q.reason,t.title,t.due
                FROM task_reminder q JOIN task_version t ON t.task_id=q.task_id AND t.revision=q.revision
                WHERE q.state IN ('unknown','not_delivered') ORDER BY q.changed,t.due LIMIT 20"""))
            lines = ["需要核对的提醒回执："]
            for n, row in enumerate(rows[:10], 1):
                label = "结果未知" if row["state"] == "unknown" else "已核实未投递"
                lines.append(f"{n}. {row['title']}｜{label}｜编号 {row['task_id']}｜修订 {row['revision']}")
            if not rows: lines.append("没有需要核对的提醒回执。")
            return _finish(lines, len(rows))
    except (OSError, sqlite3.Error, OverflowError, ValueError):
        return "待办本地库暂时不可读。"
