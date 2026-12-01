"""Aggregate non-private operational state for the owner agent."""
import json
import sqlite3
import time
from pathlib import Path


def _count(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchone()[0]
    except sqlite3.Error:
        return None


def _open(path):
    if not path or not Path(path).exists():
        return None
    try:
        return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except (OSError, sqlite3.Error):
        return None


def snapshot(task_db=None, knowledge_db=None, inbox_db=None, now=None):
    """Return counts and resumability markers, never titles, text or receipts."""
    now = int(time.time()) if now is None else int(now)
    result = {"now": now, "tasks": {"available": False}, "knowledge": {"available": False},
              "work_orders": {"available": False}}
    db = _open(task_db)
    if db is not None:
        try:
            result["tasks"] = {
                "available": True,
                "open": _count(db, "SELECT count(*) FROM task_version WHERE status='open'"),
                "preview": _count(db, "SELECT count(*) FROM task_reminder WHERE state='preview'"),
                "unknown": _count(db, "SELECT count(*) FROM task_reminder WHERE state='unknown'"),
                "accepted": _count(db, "SELECT count(*) FROM task_reminder WHERE state='accepted'"),
                "not_delivered": _count(db, "SELECT count(*) FROM task_reminder WHERE state='not_delivered'"),
                "recovery_hold": bool(_count(db, "SELECT count(*) FROM recovery_guard") or 0),
            }
        finally:
            db.close()
    db = _open(knowledge_db)
    if db is not None:
        try:
            active = _count(db, "SELECT count(*) FROM knowledge_job WHERE completed IS NULL")
            result["knowledge"] = {
                "available": True,
                "pending_evidence": _count(db, "SELECT count(*) FROM knowledge_evidence WHERE job_id IS NULL"),
                "active_jobs": active,
                "completed_jobs": _count(db, "SELECT count(*) FROM knowledge_job WHERE completed IS NOT NULL"),
                "recovery_hold": bool(_count(db, "SELECT count(*) FROM recovery_guard") or 0),
                "resumable_after_restart": bool(active),
            }
        finally:
            db.close()
    db = _open(inbox_db)
    if db is not None:
        try:
            rows = {}
            try:
                rows = {state: count for state, count in db.execute("SELECT state,count(*) FROM owner_request GROUP BY state")}
            except sqlite3.Error:
                pass
            result["work_orders"] = {"available": True, **{key: rows.get(key, 0) for key in ("queued", "claimed", "done", "failed")}}
        finally:
            db.close()
    return result


def reply(**paths):
    data = snapshot(**paths)
    tasks, knowledge, orders = data["tasks"], data["knowledge"], data["work_orders"]
    parts = []
    if tasks.get("available"):
        parts.append(f"待办：打开 {tasks['open']}，待发送 {tasks['preview']}，未知回执 {tasks['unknown']}；"
                     + ("恢复核对中。" if tasks.get("recovery_hold") else "无恢复冻结。"))
    if knowledge.get("available"):
        parts.append(f"知识：待领取证据 {knowledge['pending_evidence']}，进行中 {knowledge['active_jobs']}；"
                     + ("重启后可按原证据续跑。" if knowledge.get("resumable_after_restart") else "没有进行中的核验。"))
    if orders.get("available"):
        parts.append(f"工作单：排队 {orders['queued']}，执行中 {orders['claimed']}，完成 {orders['done']}，失败 {orders['failed']}。")
    return "\n".join(parts) if parts else "本机没有可读的运行状态库。"


def reply(*, task_db=None, knowledge_db=None, inbox_db=None, now=None):
    data = snapshot(task_db, knowledge_db, inbox_db, now)
    parts = []
    if data["tasks"].get("available"):
        t = data["tasks"]
        parts.append(f"待办：打开 {t['open']}，待提醒 {t['preview']}，未知回执 {t['unknown']}，已接受 {t['accepted']}，已核实未投递 {t['not_delivered']}。")
    if data["knowledge"].get("available"):
        k = data["knowledge"]
        state = "可续跑" if k["resumable_after_restart"] else "没有进行中的核验"
        parts.append(f"知识核验：待领取 {k['pending_evidence']}，进行中 {k['active_jobs']}（{state}），已完成 {k['completed_jobs']}。")
    if data["work_orders"].get("available"):
        w = data["work_orders"]
        parts.append(f"工作单：queued {w['queued']}，claimed {w['claimed']}，done {w.get('done',0)}，failed {w.get('failed',0)}。claimed 可能存在外部副作用，不能自动重试。")
    if not parts:
        return "本机没有可读的运行状态库。"
    if any(section.get("recovery_hold") for section in data.values() if isinstance(section, dict)):
        parts.append("至少一个库处于恢复核对隔离，未完成核对前不会续跑。")
    return "".join(parts)
