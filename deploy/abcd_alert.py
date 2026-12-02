"""Deliver one goal fault through the existing owner C2C sender."""
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import sys
from zoneinfo import ZoneInfo

CONTINUITY = os.environ.get("PA_GOAL") == "continuity"
SOURCE = Path("/var/lib/pa-continuity-alert/incident.json" if CONTINUITY else "/var/lib/pa-abcd-alert/incident.json")
REASONS = {"disk":"磁盘空间不足", "memory":"可用内存过低", "worker_stopped":"开发进程异常退出",
           "goal_stalled":"开发 Goal 停滞", "rate_limit":"模型限流", "service_failure":"相关服务异常",
           "provider_error":"开发模型异常", "monitor_unavailable":"监控模型未能完成巡检",
           "deployment_blocked":"开发发布受阻", "sync_failure":"Git 同步异常"}

def main():
    if not SOURCE.is_file():
        return
    issue = json.loads(SOURCE.read_text())
    stamp = int(issue["round"])
    when = datetime.fromtimestamp(stamp, ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
    goal = "QQ 连续任务" if CONTINUITY else "A–D"
    body = f"{goal}开发告警（北京时间 {when}）：{REASONS[issue['reason']]}。SWE-2.1 Max 已停止，已写入的进度保留；每小时巡检继续。"
    owner = Path("/var/lib/pa-qq/owner").read_text().strip()
    if not re.fullmatch("[A-Za-z0-9_-]{12,128}", owner):
        raise ValueError("owner binding unavailable")
    cfg = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "config").read_text())
    sender = runpy.run_path("/opt/personal-assistant/qq-digest-send.py")["send"]
    ledger = "continuity-alert.sqlite" if CONTINUITY else "abcd-alert.sqlite"
    with sqlite3.connect(Path("/var/lib/pa-qq") / ledger) as db:
        db.execute("CREATE TABLE IF NOT EXISTS sent(stamp INTEGER PRIMARY KEY, state TEXT)")
        if not db.execute("INSERT OR IGNORE INTO sent VALUES (?, 'sending')", (stamp,)).rowcount:
            return
        db.commit()
        try:
            receipt = asyncio.run(sender(body,owner,cfg))
        except Exception as error:
            # A returned API rejection is distinct from an ambiguous network timeout.
            db.execute("UPDATE sent SET state=? WHERE stamp=?", ("unconfirmed:"+type(error).__name__,stamp))
            db.commit()
            raise RuntimeError("QQ delivery unconfirmed") from None
        db.execute("UPDATE sent SET state=? WHERE stamp=?", ("accepted" if receipt else "unconfirmed",stamp))
        db.commit()
        print("QQ API accepted" if receipt else "QQ returned no receipt",flush=True)
        if not receipt:
            sys.exit(2)

if __name__ == "__main__":
    main()
