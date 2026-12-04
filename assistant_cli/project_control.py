"""Content-free control handshake between owner QQ and the project-goal watcher."""
import json
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4

DEFAULT_DIR = Path("/run/pa-project-goal")
ACTIONS = {"pause", "resume", "status"}
CONTROL_NAME = re.compile(r"([0-9]{15,})-([0-9a-f]{16})\.json")
TOKEN = re.compile(r"[0-9a-f]{16}")
JOB = re.compile(r"[a-z0-9][a-z0-9:_.-]{2,127}")
SESSION = re.compile(r"[0-9A-Za-z:_.-]{8,128}")
SHA256 = re.compile(r"[0-9a-f]{64}")
BINDING_KEYS = {"job_id", "namespace", "session_id", "spec_sha256", "created"}
CONTROL_KEYS = {"action", "token", "requested", "sequence", "binding"}
MAX_CONTROL_BYTES = 2048
INVALID_KEEP = 32
PROCESSED_KEEP = 64


def runtime_dir():
    return Path(os.environ.get("PA_PROJECT_GOAL_DIR", DEFAULT_DIR))


def _write_json(path, data):
    tmp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _json_object_without_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("json object contains a duplicate key")
        out[key] = value
    return out


def _read_bounded_json(path, limit=4096):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb") as f:
            raw = f.read(limit + 1)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    if len(raw) > limit:
        raise ValueError("json input exceeds the fixed byte limit")
    data = json.loads(raw, object_pairs_hook=_json_object_without_duplicates)
    if not isinstance(data, dict):
        raise ValueError("json input is not an object")
    return data


def _read_json(path, max_age, now):
    try:
        data = _read_bounded_json(path)
        observed = data.get("observed", data.get("requested", 0))
        if type(observed) is not int or not 0 <= now - observed <= max_age:
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def valid_binding(binding):
    if not isinstance(binding, dict) or set(binding) != BINDING_KEYS:
        return False
    return (binding["namespace"] == "pa-goal-checkpoint/v1"
            and isinstance(binding["job_id"], str) and JOB.fullmatch(binding["job_id"]) is not None
            and isinstance(binding["session_id"], str) and SESSION.fullmatch(binding["session_id"]) is not None
            and isinstance(binding["spec_sha256"], str) and SHA256.fullmatch(binding["spec_sha256"]) is not None
            and type(binding["created"]) is int and binding["created"] > 0)


def validate_control_data(data, *, filename=None, now=None, max_age=300):
    if not isinstance(data, dict) or set(data) != CONTROL_KEYS:
        raise ValueError("control request schema mismatch")
    if data["action"] not in ("pause", "resume"):
        raise ValueError("control action mismatch")
    if not isinstance(data["token"], str) or TOKEN.fullmatch(data["token"]) is None:
        raise ValueError("control token mismatch")
    if (type(data["requested"]) is not int or data["requested"] < 0
            or type(data["sequence"]) is not int or not 0 < data["sequence"] <= 9223372036854775807):
        raise ValueError("control time or sequence mismatch")
    if now is not None and not 0 <= now - data["requested"] <= max_age:
        raise ValueError("control request is expired or from the future")
    if not valid_binding(data["binding"]):
        raise ValueError("control checkpoint binding is missing or malformed")
    if filename is not None:
        match = CONTROL_NAME.fullmatch(filename)
        if not match or match.group(1) != str(data["sequence"]) or match.group(2) != data["token"]:
            raise ValueError("control filename does not exactly match token and sequence")
    return data


def read_control_request(path, now=None, max_age=300):
    path = Path(path)
    data = _read_bounded_json(path, MAX_CONTROL_BYTES)
    return validate_control_data(data, filename=path.name, now=now, max_age=max_age)


def _quarantine(path, root, reason):
    root = Path(root)
    invalid = root / "control-invalid"
    invalid.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = invalid / (reason + "-" + uuid4().hex[:12] + ".json")
    try:
        os.replace(path, target)
    except (FileNotFoundError, OSError):
        return
    try:
        files = sorted((item for item in invalid.iterdir()
                        if stat.S_ISREG(item.lstat().st_mode) or stat.S_ISLNK(item.lstat().st_mode)),
                       key=lambda item: item.lstat().st_mtime_ns)
        while len(files) > INVALID_KEEP:
            files.pop(0).unlink()
    except OSError:
        pass


def _valid_request_files(root, subdir, now, max_age):
    valid = []
    directory = Path(root) / subdir
    try:
        entries = [item for item in directory.iterdir()
                   if stat.S_ISREG(item.lstat().st_mode) or stat.S_ISLNK(item.lstat().st_mode)]
        files = []
        for item in entries:
            if item.name.endswith(".tmp"):
                try:
                    if now - int(item.lstat().st_mtime) > max_age:
                        item.unlink()
                except OSError:
                    pass
                continue
            files.append(item)
        files.sort(key=lambda item: item.name)
    except OSError:
        return []
    for path in files:
        try:
            valid.append((path, read_control_request(path, now, max_age)))
        except (OSError, ValueError, TypeError):
            _quarantine(path, root, "invalid")
    return valid


def current_checkpoint_binding(root, now=None, max_age=30):
    """Read the watcher-published immutable binding from a fresh local status snapshot."""
    root = Path(root)
    now = int(time.time() if now is None else now)
    snapshot = _read_json(root / "status.json", max_age, now)
    if snapshot is None:
        return None, "stale"
    state = snapshot.get("checkpoint_state")
    if state == "ambiguous":
        return None, "ambiguous"
    if state in (None, "done", "unavailable"):
        return None, "absent"
    if state not in {"running", "waiting_to_pause", "paused", "unknown_step"}:
        return None, "malformed"
    published = snapshot.get("checkpoint_job")
    if not isinstance(published, dict) or published.get("state") != state:
        return None, "malformed"
    binding = {key: published.get(key) for key in sorted(BINDING_KEYS)}
    if not valid_binding(binding):
        return None, "malformed"
    return binding, None


def request(action, root=None, now=None):
    if action not in ACTIONS or action == "status":
        raise ValueError("invalid project control action")
    root = Path(root or runtime_dir())
    now = int(time.time() if now is None else now)
    if not root.is_dir() or root.is_symlink():
        return {"action": action, "status": "unavailable", "observed": now,
                "detail": "后台项目监督服务不可用，控制请求未写入。"}
    binding, binding_error = current_checkpoint_binding(root, now)
    if binding_error:
        if binding_error == "stale":
            return {"action": action, "status": "unavailable", "observed": now,
                    "detail": "本地监督状态不是新鲜的，拒绝写入可能绑错工作项的控制请求。"}
        return {"action": action, "status": "rejected", "observed": now,
                "detail": "当前没有唯一且绑定可验证的检查点工作项，控制请求未写入。"}
    token = uuid4().hex[:16]
    data = {"action": action, "token": token, "requested": now, "sequence": time.time_ns(), "binding": binding}
    try:
        inbox = root / "control-inbox"
        inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        validate_control_data(data, filename=f"{data['sequence']}-{token}.json", now=now)
        _write_json(inbox / f"{data['sequence']}-{token}.json", data)
    except (OSError, ValueError):
        return {"action": action, "status": "unavailable", "observed": now,
                "detail": "无法写入后台项目控制请求。"}
    verb = "暂停" if action == "pause" else "继续"
    return {"action": action, "status": "accepted", "token": token, "observed": now,
            "detail": f"{verb}请求已写入；监督服务下一轮检查时执行，执行前不能报成已完成。"}


def pending_requests(root, now=None, max_age=300):
    now = int(time.time() if now is None else now)
    return _valid_request_files(root, "control-inbox", now, max_age)


def claim_request(path, root):
    """Atomically move one inbox request; only one watcher can win the claim."""
    root = Path(root)
    processing = root / "control-processing"
    processing.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = processing / path.name
    try:
        os.replace(path, target)
        return target
    except FileNotFoundError:
        return None


def processing_requests(root, now=None, max_age=300):
    """Return already claimed requests preserved for single-watcher restart recovery."""
    now = int(time.time() if now is None else now)
    return _valid_request_files(root, "control-processing", now, max_age)


def complete_request(claim, root, result):
    root = Path(root)
    processed = root / "control-processed"
    processed.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = result.get("token", "")
    if not re.fullmatch("[0-9a-f]{16}", token):
        raise ValueError("processed control result needs a token")
    _write_json(processed / (token + ".json"), result)
    try:
        Path(claim).unlink()
    except FileNotFoundError:
        pass
    try:
        files = sorted((item for item in processed.iterdir()
                        if stat.S_ISREG(item.lstat().st_mode) or stat.S_ISLNK(item.lstat().st_mode)),
                       key=lambda item: item.lstat().st_mtime_ns)
        while len(files) > PROCESSED_KEEP:
            files.pop(0).unlink()
    except OSError:
        pass


def processed_results(root, now=None, max_age=300):
    root = Path(root)
    now = int(time.time() if now is None else now)
    out = []
    try:
        files = sorted((root / "control-processed").glob("*.json"), key=lambda path: path.stat().st_mtime_ns)
    except OSError:
        return []
    for path in files:
        data = _read_json(path, max_age, now)
        if data and data.get("action") in ("pause", "resume"):
            out.append(data)
    return sorted(out, key=lambda data: (data.get("sequence", 0), data.get("token", "")))


def status(root=None, now=None):
    root = Path(root or runtime_dir())
    now = int(time.time() if now is None else now)
    status_path = root / "status.json"
    if not root.exists():
        sample_status = "runtime_dir_missing"
        snapshot = None
    elif not status_path.exists():
        sample_status = "status_missing"
        snapshot = None
    else:
        try:
            raw = _read_bounded_json(status_path)
        except (OSError, ValueError, TypeError):
            sample_status = "sample_corrupt"
            snapshot = None
        else:
            observed = raw.get("observed", raw.get("requested", 0))
            if type(observed) is not int or not 0 <= now - observed <= 90:
                sample_status = "sample_stale"
                snapshot = None
            else:
                sample_status = "fresh"
                snapshot = raw
    snapshot = snapshot or {"state": "unavailable", "observed": now}
    result = {"state": snapshot.get("state", "unavailable"), "observed": snapshot.get("observed", now),
              "sample_status": sample_status}
    for key in ("commit", "dirty_files", "empty_replies", "last_tool", "checkpoint_state", "checkpoint_suppressed"):
        if key in snapshot:
            result[key] = snapshot[key]
    processed = processed_results(root, now)
    control = processed[-1] if processed else _read_json(root / "control-result.json", 300, now)
    if control and control.get("action") in ("pause", "resume"):
        result["last_control"] = {key: control[key] for key in ("action", "status", "detail", "observed") if key in control}
    pending = sorted(pending_requests(root, now) + processing_requests(root, now),
                     key=lambda item: (item[1].get("sequence", 0), item[1].get("token", "")))
    if pending:
        data = pending[-1][1]
        result["pending_control"] = {"action": data["action"], "requested": data.get("requested")}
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
    checkpoint_labels = {"waiting_to_pause": "正在等待当前不可分割步骤完成后暂停", "paused": "已停在检查点",
                         "running": "运行中", "done": "已完成", "unknown_step": "存在未知步骤，已拒绝自动恢复",
                         "ambiguous": "存在歧义，已拒绝自动控制", "unavailable": "暂时不可读"}
    if data.get("checkpoint_state"):
        lines.append("检查点任务" + checkpoint_labels.get(data["checkpoint_state"], data["checkpoint_state"]) + "。")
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
