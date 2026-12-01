"""Content-free control handshake between owner QQ and the project-goal watcher."""
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

DEFAULT_DIR = Path("/run/pa-project-goal")
ACTIONS = {"pause", "resume", "status"}


def runtime_dir():
    return Path(os.environ.get("PA_PROJECT_GOAL_DIR", DEFAULT_DIR))


def _write_json(path, data):
    tmp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def request(action, root=None, now=None):
    if action not in ACTIONS or action == "status":
        raise ValueError("invalid project control action")
    root = Path(root or runtime_dir())
    now = int(time.time() if now is None else now)
    if not root.is_dir() or root.is_symlink():
        return {"action": action, "status": "unavailable", "observed": now,
                "detail": "后台项目监督服务不可用，控制请求未写入。"}
    token = uuid4().hex[:16]
    data = {"action": action, "token": token, "requested": now}
    try:
        _write_json(root / "control.json", data)
    except OSError:
        return {"action": action, "status": "unavailable", "observed": now,
                "detail": "无法写入后台项目控制请求。"}
    verb = "暂停" if action == "pause" else "继续"
    return {"action": action, "status": "accepted", "token": token, "observed": now,
            "detail": f"{verb}请求已写入；监督服务下一轮检查时执行，执行前不能报成已完成。"}


def _read_json(path, max_age, now):
    try:
        raw = path.read_bytes()
        if len(raw) > 4096:
            return None
        data = json.loads(raw)
        observed = data.get("observed", data.get("requested", 0))
        if not isinstance(observed, int) or not 0 <= now - observed <= max_age:
            return None
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status(root=None, now=None):
    root = Path(root or runtime_dir())
    now = int(time.time() if now is None else now)
    snapshot = _read_json(root / "status.json", 90, now) or {"state": "unavailable", "observed": now}
    result = {"state": snapshot.get("state", "unavailable"), "observed": snapshot.get("observed", now)}
    for key in ("commit", "dirty_files", "empty_replies", "last_tool"):
        if key in snapshot:
            result[key] = snapshot[key]
    control = _read_json(root / "control-result.json", 300, now)
    if control and control.get("action") in ("pause", "resume"):
        result["last_control"] = {key: control[key] for key in ("action", "status", "detail", "observed") if key in control}
    pending = _read_json(root / "control.json", 300, now)
    if pending and pending.get("action") in ("pause", "resume") and re.fullmatch("[0-9a-f]{16}", str(pending.get("token"))):
        result["pending_control"] = {"action": pending["action"], "requested": pending.get("requested")}
    return result


def execute(text, root=None, now=None):
    try:
        data = json.loads(text or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict) or set(data) != {"action"}:
        raise ValueError("project-control expects exactly one action field")
    action = data["action"]
    if action not in ACTIONS:
        raise ValueError("project-control action must be pause, resume or status")
    if action == "status":
        return status(root, now)
    return request(action, root, now)


def exact_command(text):
    normalized = re.sub(r"\s+", "", text.strip())
    if re.fullmatch(r"(暂停|先暂停|停止)(一下)?(项目|开发|目标|后台任务)", normalized):
        return "pause"
    if re.fullmatch(r"(继续|恢复)(一下)?(项目|开发|目标|后台任务)", normalized):
        return "resume"
    if re.fullmatch(r"(项目|工作|开发|目标|后台任务)(进度|状态)", normalized):
        return "status"
    return None


def describe(data):
    labels = {"running": "正在运行", "processing": "正在处理", "idle": "空闲", "paused": "已暂停",
              "recovering": "正在恢复", "waiting_permission": "等待权限确认", "empty_replies": "连续空答",
              "no_recent_activity": "最近没有活动", "unexpected_program": "终端程序不符", "unavailable": "暂时不可读"}
    if data.get("action") in ("pause", "resume"):
        return data["detail"]
    lines = ["后台项目" + labels.get(data.get("state"), data.get("state", "暂时不可读")) + "。"]
    if data.get("commit"):
        lines.append(f"最近提交 {data['commit']}，未提交文件 {data.get('dirty_files', 0)} 个。")
    if data.get("empty_replies"):
        lines.append(f"连续空答 {data['empty_replies']} 次。")
    pending = data.get("pending_control")
    if pending:
        lines.append(("暂停" if pending["action"] == "pause" else "继续") + "请求等待监督服务处理。")
    control = data.get("last_control")
    if control:
        lines.append("最近一次" + ("暂停" if control["action"] == "pause" else "继续") + f"请求：{control.get('detail', control.get('status', ''))}")
    return "\n".join(lines)
