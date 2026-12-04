"""Controlled local operations broker for host health, background jobs, and dynamic policy.

Runs outside the model sandbox on a peercred-authenticated Unix socket so the
assistant can inspect host health, control registered background jobs, and adjust
runtime policies using strict allowlists—without exposing raw shell or secrets.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import threading
import time

SOCKET = "/run/pa-ops-broker/ops.sock"
STATE_DIR = Path("/var/lib/pa-ops")

CORE_UNITS = (
    "pa-qq.service",
    "pa-qq-chat.service",
    "pa-owner-agent.service",
    "pa-qq-delivery.service",
    "pa-ops-broker.service",
    "pa-owner-schedule.timer",
)

MUTE_CATEGORIES = {"all", "digest", "reminders", "follows", "watchers", "alerts", "schedules"}

DEFAULT_POLICY = {
    "digest_time": "08:30",
    "mute_until": {},
    "fast_ack_wait": 6,
    "compaction_ratio": 0.60,
    "context_window_tokens": 262144,
    "memory_budget_bytes": 2400,
    "idle_timeout": 300,
    "turn_max_limit": 1800,
    "swap_fault_mib": 256,
    "qq_grace_seconds": 180,
}

_FILE_LOCK = threading.Lock()


def read_policy(path=None):
    target = Path(path) if path else Path(os.environ.get("PA_POLICY_PATH", STATE_DIR / "policy.json"))
    policy = dict(DEFAULT_POLICY)
    try:
        if target.is_file():
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                policy.update(raw)
    except (OSError, ValueError):
        pass
    return policy


def _atomic_write_json(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    tmp.replace(path)


def validate_policy_updates(updates):
    if not isinstance(updates, dict) or not updates:
        raise ValueError("policy updates must be a non-empty object")
    unknown = set(updates) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError("unsupported policy keys: " + ", ".join(sorted(unknown)))
    clean = {}
    for key, val in updates.items():
        if key == "digest_time":
            if not isinstance(val, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", val):
                raise ValueError("digest_time must be HH:MM")
            clean[key] = val
        elif key == "mute_until":
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                clean[key] = {"all": val}
            elif isinstance(val, dict):
                m = {}
                for cat, ts in val.items():
                    if cat not in MUTE_CATEGORIES or type(ts) is not int or ts < 0:
                        raise ValueError("invalid mute_until category or timestamp")
                    m[cat] = ts
                clean[key] = m
            else:
                raise ValueError("mute_until must be unix timestamp or category map")
        elif key == "fast_ack_wait":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not 1 <= float(val) <= 30:
                raise ValueError("fast_ack_wait must be between 1 and 30")
            clean[key] = float(val)
        elif key == "compaction_ratio":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not 0.3 <= float(val) <= 0.9:
                raise ValueError("compaction_ratio must be between 0.3 and 0.9")
            clean[key] = float(val)
        elif key == "context_window_tokens":
            if type(val) is not int or not 16384 <= val <= 1048576:
                raise ValueError("context_window_tokens out of range")
            clean[key] = val
        elif key == "memory_budget_bytes":
            if type(val) is not int or not 512 <= val <= 16384:
                raise ValueError("memory_budget_bytes must be 512..16384")
            clean[key] = val
        elif key == "idle_timeout":
            if type(val) is not int or not 60 <= val <= 1800:
                raise ValueError("idle_timeout must be 60..1800")
            clean[key] = val
        elif key == "turn_max_limit":
            if type(val) is not int or not 120 <= val <= 7200:
                raise ValueError("turn_max_limit must be 120..7200")
            clean[key] = val
        elif key == "swap_fault_mib":
            if type(val) is not int or not 64 <= val <= 1800:
                raise ValueError("swap_fault_mib must be 64..1800")
            clean[key] = val
        elif key == "qq_grace_seconds":
            if type(val) is not int or not 30 <= val <= 600:
                raise ValueError("qq_grace_seconds must be 30..600")
            clean[key] = val
    return clean


def _read_meminfo():
    vals = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                k = parts[0].rstrip(":")
                if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    vals[k] = int(parts[1]) // 1024
    except OSError:
        pass
    swap_total = vals.get("SwapTotal", 0)
    swap_free = vals.get("SwapFree", 0)
    return {
        "mem_total_mib": vals.get("MemTotal", 0),
        "mem_avail_mib": vals.get("MemAvailable", 0),
        "swap_total_mib": swap_total,
        "swap_free_mib": swap_free,
        "swap_used_mib": max(0, swap_total - swap_free),
    }


def _tail_text(path_str, max_lines=5, max_chars=600):
    if not path_str:
        return ""
    try:
        p = Path(path_str)
        if not p.is_file():
            return ""
        lines = [l.strip() for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
        return "\n".join(lines[-max_lines:])[-max_chars:]
    except OSError:
        return ""


class OpsBroker:
    def __init__(self, state_dir=STATE_DIR, *, runner=subprocess.run, unit_list=CORE_UNITS):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.runner = runner
        self.unit_list = tuple(unit_list)
        self.policy_path = self.state_dir / "policy.json"
        self.jobs_path = self.state_dir / "jobs.json"

    def _systemctl(self, *args, timeout=15):
        return self.runner(["systemctl", *args], capture_output=True, text=True, timeout=timeout, check=False)

    def _unit_state(self, unit):
        if not unit or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", unit):
            return "invalid"
        try:
            res = self._systemctl("is-active", unit, timeout=5)
            return (res.stdout or "").strip() or ("inactive" if res.returncode else "unknown")
        except (OSError, subprocess.SubprocessError):
            return "unavailable"

    def _unit_enabled(self, unit):
        if not unit or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", unit):
            return "invalid"
        try:
            res = self._systemctl("is-enabled", unit, timeout=5)
            return (res.stdout or "").strip() or (res.stderr or "").strip() or ("disabled" if res.returncode else "enabled")
        except (OSError, subprocess.SubprocessError):
            return "unavailable"

    def _load_jobs(self):
        if not self.jobs_path.is_file():
            return {}
        try:
            raw = json.loads(self.jobs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        return jobs if isinstance(jobs, dict) else {}

    def host_health(self):
        disk = shutil.disk_usage("/")
        units = {unit: self._unit_state(unit) for unit in self.unit_list}
        return {
            "status": "ok",
            "observed": int(time.time()),
            "memory": _read_meminfo(),
            "disk": {
                "free_mib": disk.free // 1048576,
                "total_mib": disk.total // 1048576,
                "used_pct": round((disk.used / disk.total) * 100, 1) if disk.total else 0.0,
            },
            "load": [round(x, 2) for x in os.getloadavg()],
            "units": units,
            "policy": read_policy(self.policy_path),
        }

    def job_status(self, job_id):
        jobs = self._load_jobs()
        if job_id not in jobs:
            raise ValueError("unknown job_id")
        spec = jobs[job_id]
        unit = spec.get("unit")
        monitor_unit = spec.get("monitor_unit")
        comp_path = spec.get("completion_file")
        inc_path = spec.get("incident_file")
        return {
            "job_id": job_id,
            "description": spec.get("description") or spec.get("title") or "",
            "unit": unit,
            "unit_state": self._unit_state(unit) if unit else None,
            "monitor_unit": monitor_unit,
            "monitor_state": self._unit_state(monitor_unit) if monitor_unit else None,
            "completed": bool((comp_path and Path(comp_path).is_file()) or spec.get("status") == "completed"),
            "completion_sha": _tail_text(comp_path, 1, 64),
            "incident": _tail_text(inc_path, 2, 300),
            "progress_tail": _tail_text(spec.get("progress_file"), 5, 600),
        }

    def jobs_list(self):
        jobs = self._load_jobs()
        return {"status": "ok", "jobs": [self.job_status(jid) for jid in sorted(jobs)]}

    def job_control(self, job_id, action, *, updates=None):
        if action not in ("pause", "resume", "restart", "update_monitor_policy"):
            raise ValueError("unsupported job action")
        jobs = self._load_jobs()
        if job_id not in jobs:
            raise ValueError("unknown job_id")
        spec = jobs[job_id]
        unit = spec.get("unit")
        monitor_unit = spec.get("monitor_unit")
        if action == "update_monitor_policy":
            clean = validate_policy_updates(updates or {})
            allowed_keys = {"swap_fault_mib", "qq_grace_seconds"}
            if set(clean) - allowed_keys:
                raise ValueError("update_monitor_policy only accepts swap_fault_mib and qq_grace_seconds")
            with _FILE_LOCK:
                policy = read_policy(self.policy_path)
                policy.update(clean)
                _atomic_write_json(self.policy_path, policy)
            return {"status": "updated", "job_id": job_id, "policy": policy}
        if not unit or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", unit):
            raise ValueError("job has no controllable unit")
        if action == "pause":
            res = self._systemctl("stop", unit)
            if monitor_unit:
                self._systemctl("stop", monitor_unit)
            return {"status": "paused" if res.returncode == 0 else "error",
                    "job_id": job_id, "unit_state": self._unit_state(unit)}
        if action == "resume":
            inc_path = spec.get("incident_file")
            if inc_path and Path(inc_path).is_file():
                bak = Path(inc_path + f".resumed-{int(time.time())}.bak")
                Path(inc_path).replace(bak)
            res = self._systemctl("start", unit)
            if monitor_unit:
                self._systemctl("start", monitor_unit)
            return {"status": "resumed" if res.returncode == 0 else "error",
                    "job_id": job_id, "unit_state": self._unit_state(unit)}
        res = self._systemctl("restart", unit)
        return {"status": "restarted" if res.returncode == 0 else "error",
                "job_id": job_id, "unit_state": self._unit_state(unit)}

    def policy_get(self):
        return {"status": "ok", "policy": read_policy(self.policy_path)}

    def policy_set(self, updates):
        clean = validate_policy_updates(updates)
        with _FILE_LOCK:
            policy = read_policy(self.policy_path)
            if "mute_until" in clean and isinstance(policy.get("mute_until"), dict) and isinstance(clean["mute_until"], dict):
                merged = dict(policy["mute_until"])
                merged.update(clean["mute_until"])
                clean["mute_until"] = merged
            policy.update(clean)
            _atomic_write_json(self.policy_path, policy)
        return {"status": "updated", "policy": policy}

    def handle(self, req):
        if not isinstance(req, dict):
            raise ValueError("request must be an object")
        action = req.get("action")
        if action == "host_health":
            return self.host_health()
        if action == "project_goal_status":
            return {
                "status": "ok",
                "unit": "pa-project-goal.service",
                "active_state": self._unit_state("pa-project-goal.service"),
                "enabled_state": self._unit_enabled("pa-project-goal.service"),
            }
        if action == "jobs_list":
            return self.jobs_list()
        if action == "job_status":
            return {"status": "ok", "job": self.job_status(str(req.get("job_id") or ""))}
        if action == "job_control":
            return self.job_control(str(req.get("job_id") or ""), str(req.get("control") or ""),
                                    updates=req.get("updates"))
        if action == "policy_get":
            return self.policy_get()
        if action == "policy_set":
            return self.policy_set(req.get("updates"))
        raise ValueError("unknown broker action")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            uid = struct.unpack("3i", creds)[1]
            if uid not in self.server.allowed_uids:
                self.wfile.write(b'{"status":"forbidden","error":"unauthorized peer uid"}\n')
                return
            raw = self.rfile.readline(32768)
            req = json.loads(raw.decode("utf-8"))
            reply = self.server.broker.handle(req)
        except (ValueError, OSError) as exc:
            reply = {"status": "error", "error": str(exc)}
        try:
            self.wfile.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError:
            pass


def default_allowed_uids():
    uids = {os.geteuid()}
    for name in ("pa-brain",):
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    return uids


def serve(socket_path=SOCKET, state_dir=STATE_DIR, *, allowed_uids=None):
    sock_path = Path(socket_path)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()
    broker = OpsBroker(state_dir=state_dir)
    with socketserver.ThreadingUnixStreamServer(str(sock_path), Handler) as server:
        os.chmod(sock_path, 0o660)
        server.broker = broker
        server.allowed_uids = set(allowed_uids) if allowed_uids is not None else default_allowed_uids()
        server.serve_forever()


def exchange_broker(endpoint, payload, timeout=10):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(endpoint))
        sock.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(65536).decode("utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    srv = sub.add_parser("serve")
    srv.add_argument("--socket", default=SOCKET)
    srv.add_argument("--state-dir", type=Path, default=STATE_DIR)
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        serve(args.socket, args.state_dir)


if __name__ == "__main__":
    main()
