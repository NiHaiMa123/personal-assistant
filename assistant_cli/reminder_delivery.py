"""Claim due local reminders and hand them to an explicitly authorized sender."""
from datetime import datetime
import time

from . import tasks
from .public_brief import BEIJING


def reminder_text(task):
    due = datetime.fromtimestamp(task["due"], BEIJING)
    text = f"提醒：{task['title']}\n时间：北京时间 {due:%Y-%m-%d %H:%M}\n完成后可以直接告诉助理“已完成 {task['title']}”。"
    if len(text.encode()) > 1200:
        raise ValueError("reminder text too large")
    return text


def _gateway_suffix(gateway):
    if gateway is None:
        return ""
    try:
        if gateway.status() == "active":
            return ""
        gateway.recover()
        if gateway.status() == "active":
            return ""
        return "\n（提示：当前接收网关离线，回复可能无法送达。）"
    except Exception:
        return ""


def deliver_due(db, now, sender, *, limit=3, writeback=None, gateway=None, cutoff=0):
    """Send at most limit current reminders; ambiguous sends are never retried."""
    if not 1 <= limit <= 10:
        raise ValueError("invalid reminder batch limit")
    counts = {"eligible": 0, "claimed": 0, "accepted": 0, "unknown": 0, "skipped": 0}
    if writeback is not None:
        counts["writebacks"] = 0
    swept = tasks.sweep(db, now)
    if cutoff:
        swept = [row for row in swept if row["changed"] > cutoff and row["opens"] > cutoff]
    due = swept[:limit]
    gw_note = _gateway_suffix(gateway) if due else ""
    for preview in due:
        counts["eligible"] += 1
        task = tasks.claim(db, preview["task_id"], preview["revision"], now)
        if task is None:
            counts["skipped"] += 1
            continue
        counts["claimed"] += 1
        body = reminder_text(task)
        if gw_note and len((body + gw_note).encode("utf-8")) <= 1200:
            body = body + gw_note
        try:
            receipt = sender(body, task)
        except Exception:
            receipt = None
        if isinstance(receipt, str) and receipt.strip() and tasks.accepted(
                db, task["task_id"], task["revision"], receipt.strip(), now):
            counts["accepted"] += 1
            if writeback is not None:
                try:
                    if writeback(task, receipt.strip(), body):
                        counts["writebacks"] += 1
                except Exception:
                    pass
        else:
            counts["unknown"] += 1
    return counts


def sweep_only(db, now=None):
    return len(tasks.sweep(db, int(time.time()) if now is None else now))
