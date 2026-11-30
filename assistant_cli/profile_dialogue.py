"""Explicit owner commands for reviewing a topic-scoped profile."""
from contextlib import closing
from datetime import datetime
import json
import re
import sqlite3
import time

from . import profile
from .public_brief import BEIJING

ATTRIBUTES = {"兴趣": "interest", "偏好": "preference", "习惯": "habit", "知识边界": "knowledge_boundary"}
LABELS = {key: label for label, key in ATTRIBUTES.items()}
TOPIC = r"([^\s\x00-\x1f]{1,48})"
ATTRIBUTE = "(" + "|".join(ATTRIBUTES) + ")"


def parse(text):
    if len(text) > 256 or not text.isprintable():
        return None
    if m := re.fullmatch(r"(确认画像|拒绝画像) ([0-9a-f]{16})", text):
        return {"decision": "accept" if m[1] == "确认画像" else "reject", "token": m[2]}
    if m := re.fullmatch("查画像 " + TOPIC, text):
        return {"topic": m[1]}
    if m := re.fullmatch("审核画像 " + TOPIC + " " + ATTRIBUTE, text):
        return {"topic": m[1], "attribute": ATTRIBUTES[m[2]]}
    if m := re.fullmatch("提议画像 " + TOPIC + " " + ATTRIBUTE + r" (.{1,160})", text):
        if m[3].isprintable() and m[3].strip():
            return {"topic": m[1], "attribute": ATTRIBUTES[m[2]], "proposed": m[3]}
    return None


def describe(row):
    def quote(value):
        return "".join(c if c.isprintable() else ascii(c)[1:-1]
                       for c in json.dumps(value, ensure_ascii=False))
    until = datetime.fromtimestamp(row["expires"], BEIJING) if row["expires"] is not None else None
    validity = f"有效至北京时间 {until:%Y-%m-%d %H:%M:%S}" if until else "长期保留"
    return f"{quote(row['value'])}（来源 {quote(row['source'])}，{validity}）"


def reply(path, scope, session_key, command):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if "decision" in command:
            result = profile.decide(db, scope=scope, session_key=session_key, **command)
            return {"accepted": "已确认，之后会按这条画像使用。", "rejected": "已拒绝这条候选。",
                    "stale": "这次确认已失效，请重新审核当前候选。",
                    "recovery_hold": "这份画像正在恢复核对中。"}[result["status"]]
        topic = command["topic"]
        if "attribute" not in command:
            db.execute("BEGIN")
            result = profile.packet(db, scope=scope, topic=topic, now=int(time.time()))
            if result.get("recovery_hold"):
                return "这份画像正在恢复核对中。"
            lines = [f"{LABELS[r['attribute']]}　{describe(r)}" for r in result["entries"]]
            if result["omitted"]:
                lines.append("部分画像超出显示长度。")
            return "\n".join(lines) or "这个主题还没有已确认的画像。"
        result = profile.examine(db, scope=scope, session_key=session_key, **command)
        if result["status"] == "recovery_hold":
            return "这份画像正在恢复核对中。"
        if result["status"] == "no_candidate":
            return "这个主题和属性没有待确认的画像。"
        token = result["token"]
        current = describe(result["current"]) if result["current"] else "尚无已确认值"
        text = (f"{topic} · {LABELS[command['attribute']]}\n当前：{current}\n"
                f"提议：{describe(result['candidate'])}\n十分钟内回复以下任一条：\n"
                f"确认画像 {token}\n拒绝画像 {token}")
        if len(text.encode()) > 2400:
            return "这条画像的值或出处过长，请用本地画像命令查看全文后决定。"
        return text
