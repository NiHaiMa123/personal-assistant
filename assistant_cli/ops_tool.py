"""Aggregate non-private operational state for the owner agent."""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from . import watchers


def _count(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchone()[0]
    except sqlite3.Error:
        return None


def _open(path):
    if not path:
        return None
    try:
        target = Path(path)
        if not target.is_file():
            return None
        return sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except (OSError, sqlite3.Error, ValueError):
        return None


def _states(db, table):
    try:
        return {state: count for state, count in db.execute(f"SELECT state,count(*) FROM {table} GROUP BY state")}
    except sqlite3.Error:
        return {}


def current_provider():
    try:
        from .agent_runtime import config
        return config()[0]
    except Exception:
        return "unknown"


def snapshot(task_db=None, knowledge_db=None, inbox_db=None, schedule_db=None, delivery_db=None,
             provider=None, now=None, watcher_db=None):
    """Return counts and resumability markers, never titles, text or receipts."""
    now = int(time.time()) if now is None else int(now)
    result = {"now": now, "provider": provider or current_provider(),
              "tasks": {"available": False}, "knowledge": {"available": False},
              "work_orders": {"available": False}, "schedules": {"available": False},
              "deliveries": {"available": False}, "watchers": watchers.summary_readonly(watcher_db)}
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
    db = _open(schedule_db)
    if db is not None:
        try:
            claims = _states(db, "schedule_claim")
            notifications = _states(db, "schedule_notification")
            result["schedules"] = {
                "available": True,
                "active": _count(db, "SELECT count(*) FROM schedule WHERE active=1"),
                "inactive": _count(db, "SELECT count(*) FROM schedule WHERE active=0"),
                "claims": claims,
                "notifications": notifications,
            }
        finally:
            db.close()
    db = _open(delivery_db)
    if db is not None:
        try:
            result["deliveries"] = {
                "available": True,
                "artifacts": _count(db, "SELECT count(*) FROM artifact"),
                "tasks_open": _count(db, "SELECT count(*) FROM task WHERE state IN ('active','stopping')"),
                "states": _states(db, "delivery"),
                "recovery_hold": bool(_count(db, "SELECT count(*) FROM recovery_guard") or 0),
            }
        finally:
            db.close()
    return result


def reply(*, task_db=None, knowledge_db=None, inbox_db=None, schedule_db=None, delivery_db=None,
          watcher_db=None, provider=None, now=None):
    data = snapshot(task_db, knowledge_db, inbox_db, schedule_db, delivery_db, provider, now,
                    watcher_db=watcher_db)
    parts = [f"当前主脑：{data['provider']}。"]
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
    if data["schedules"].get("available"):
        s = data["schedules"]
        parts.append(f"调度：活动 {s['active']}， inactive {s['inactive']}，claims {sum(s['claims'].values())}，通知记录 {sum(s['notifications'].values())}。")
    if data["deliveries"].get("available"):
        d = data["deliveries"]
        parts.append(f"交付账本：artifact {d['artifacts']}，delivery {sum(d['states'].values())}，进行中任务 {d['tasks_open']}。")
    if watcher_db is not None:
        wt = data["watchers"]
        if wt.get("available"):
            parts.append(f"用户动态订阅：启用 {wt['active']}，停用 {wt['paused']}，共 {wt['total']}（不含系统服务/定时器）。")
        else:
            parts.append("用户动态订阅：暂不可读（未确认数量）。")
    if len(parts) == 1:
        return parts[0] + "本机没有可读的运行状态库。"
    if any(section.get("recovery_hold") for section in data.values() if isinstance(section, dict)):
        parts.append("至少一个库处于恢复核对隔离，未完成核对前不会续跑。")
    return "".join(parts)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["backup"]:
        # Unified six-store + selected-workspace wrapper around the existing
        # strict encrypted archive implementation.
        from . import backup_archive
        return backup_archive.main(argv[1:])
    parser = argparse.ArgumentParser(description="Print non-private owner-agent operational counts")
    parser.add_argument("--task-db")
    parser.add_argument("--knowledge-db")
    parser.add_argument("--inbox-db")
    parser.add_argument("--schedule-db")
    parser.add_argument("--delivery-db")
    parser.add_argument("--watcher-db")
    parser.add_argument("--provider")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    data = snapshot(args.task_db, args.knowledge_db, args.inbox_db, args.schedule_db,
                    args.delivery_db, args.provider, watcher_db=args.watcher_db)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, sort_keys=True))
    else:
        print(reply(task_db=args.task_db, knowledge_db=args.knowledge_db, inbox_db=args.inbox_db,
                    schedule_db=args.schedule_db, delivery_db=args.delivery_db,
                    watcher_db=args.watcher_db, provider=args.provider))


if __name__ == "__main__":
    main()
