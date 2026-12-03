"""Verified-only addendum for the existing daily QQ report, never a second sender."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from .daily_brief import MAX_REPORT, _read_nofollow, validate_report
from .public_brief import BEIJING, OFFERS, public_offers

MARK = "官方权益核验（仅列首次或状态变化）"
MAX_CACHE = 16 * 1024
ALLOWED = {o.plan for o in OFFERS}
STATES = {"current", "hidden", "unavailable", "changed", "stale"}


def atomic(path, body, *, mode=0o640, owner=None):
    if path.is_symlink():
        raise ValueError("symlink destination refused")
    fd, name = tempfile.mkstemp(prefix=".official-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if owner is not None:
                os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def load(cache):
    try:
        data = json.loads(_read_nofollow(cache, MAX_CACHE))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("bad official cache")
    return data


def collect(cache, now, fetch=public_offers):
    day = now.astimezone(BEIJING).date()
    stamp = day.isoformat()
    previous = load(cache)
    if previous.get("day") == stamp:
        return previous
    old_states = previous.get("states", {})
    rows = fetch(day)
    states = {}
    entries = []
    for row in rows:
        if row.plan not in ALLOWED:
            continue
        status = row.status(day)
        if status not in STATES:
            continue
        states[row.plan] = status
        if old_states.get(row.plan) == status or status == "hidden":
            continue
        if status == "current" and row.source_status == "matched":
            detail = f"{row.benefit}。地区：{row.region}。条件：{row.conditions}。"
            if row.ends:
                detail += f"截至 {row.ends.isoformat()}，时区以官方为准。"
        elif status == "changed":
            detail = "官方文件有变化，旧数字不引用，待核对新条款。"
        elif status == "unavailable":
            detail = "官方来源暂不可读取，不沿用旧数字。"
        else:
            continue
        entries.append(f"• {row.plan}：{detail}")
    result = {"day":stamp, "states":states, "entries":entries}
    data = json.dumps(result, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_CACHE:
        raise ValueError("official offer cache exceeds budget")
    atomic(cache, data)
    return result


def add(report, cache, now):
    data = load(cache)
    if data.get("day") != now.astimezone(BEIJING).date().isoformat():
        return False
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        return False
    if len(entries) > len(ALLOWED) or any(not isinstance(x, str) or not x.startswith("• ")
                                        or len(x) > 450 or not x.isprintable()
                                        or not any(x.startswith("• "+p+"：") for p in ALLOWED)
                                        for x in entries):
        raise ValueError("bad official entry")
    report_body = _read_nofollow(report)
    validate_report(report_body, now)
    lines = report_body.decode("utf-8").splitlines()
    if MARK in lines:
        return False
    insert = next((i for i,l in enumerate(lines) if l.strip("# ") == "模型与工具"), len(lines))
    lines[insert:insert] = [MARK, *entries, ""]
    out = ("\n".join(lines).rstrip()+"\n").encode("utf-8")
    validate_report(out, now)
    attrs = report.stat(follow_symlinks=False)
    if not stat.S_ISREG(attrs.st_mode):
        raise ValueError("report must be regular")
    atomic(report, out, mode=stat.S_IMODE(attrs.st_mode), owner=(attrs.st_uid, attrs.st_gid))
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("collect","add"))
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    now = datetime.now(BEIJING)
    try:
        if a.action == "collect":
            result = collect(a.cache, now)
            print(json.dumps({"statuses":list(result["states"].values()), "entries":len(result["entries"])}))
        elif a.report:
            print("official addendum appended" if add(a.report, a.cache, now) else "no official addendum needed")
        else:
            p.error("add requires --report")
    except (OSError, ValueError, TypeError) as exc:
        print("official addendum skipped: " + type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
