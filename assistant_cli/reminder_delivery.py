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


def deliver_due(db, now, sender, *, limit=3):
    """Send at most limit current reminders; ambiguous sends are never retried."""
    if not 1 <= limit <= 10:
        raise ValueError("invalid reminder batch limit")
    counts = {"eligible": 0, "claimed": 0, "accepted": 0, "unknown": 0, "skipped": 0}
    for preview in tasks.sweep(db, now)[:limit]:
        counts["eligible"] += 1
        task = tasks.claim(db, preview["task_id"], preview["revision"], now)
        if task is None:
            counts["skipped"] += 1
            continue
        counts["claimed"] += 1
        try:
            receipt = sender(reminder_text(task), task)
        except Exception:
            receipt = None
        if isinstance(receipt, str) and receipt.strip() and tasks.accepted(
                db, task["task_id"], task["revision"], receipt.strip(), now):
            counts["accepted"] += 1
        else:
            counts["unknown"] += 1
    return counts


def sweep_only(db, now=None):
    return len(tasks.sweep(db, int(time.time()) if now is None else now))
