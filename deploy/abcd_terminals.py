"""Run the two Devin terminals for the owner-approved A-D delivery on Lightsail."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

ROOT = Path(os.environ["PA_PROJECT_ROOT"])
REPO = ROOT / "repo"
STATE = ROOT / "abcd-run"
PUBLIC = Path("/var/lib/pa-abcd-alert")
PROGRAM = ROOT / "cli-3000.15.14/bin/devin"
WORK = "pa-abcd-worker.service"
HOUR = 3600
CODES = {"disk", "memory", "worker_stopped", "goal_stalled", "rate_limit", "service_failure",
         "provider_error", "monitor_unavailable", "deployment_blocked", "sync_failure"}
TASK = """Implement ONLY A+B+C+D in the current main plan.md including first-batch fixed user and prompt cutover.
Read plan.md, README.md and docs/progress.md first. Use the existing foundations. Preserve the six pre-existing
uncommitted public-brief changes, including when touching deployment files. Commit by path/hunk on main for
each delivery, sync and record the VPS oneshot and actual deployment status. Use synthetic data for verification.
No real account material, databases, transcripts, signed URLs or credentials in Git. Use shell and tools
directly. Do not touch the monitoring system. Do not move on to later phases. If unable to deploy due to
host privileges, report the precise failing step and persist an issue to the monitor; never mark it complete.
For a blocking fault write one code to ../abcd-run/worker-issue (deployment_blocked, provider_error,
rate_limit, sync_failure). Only after verifying all four deliveries, update docs/progress.md, commit and
push, then write the final full commit SHA to ../abcd-run/completion and finish the goal."""
REVIEW = """You are the independent hourly VPS health reviewer (SWE-2 High). Review snapshot.json,
the worker tmux window and repository progress if needed. No changes to code, services, or Git.
Check equipment, disk, memory, service health, worker activity, recent tool progress, Git and the A-D
oneshot evidence. Read-only investigation of ambiguous symptoms is expected. A routine tool retry or
short pause alone is not a fault. For a genuine issue select a reason from the list in snapshot.json.
For completion verify all A-D are evidenced in committed progress, pushed and deployed, and the worker
has finished; otherwise keep watching or flag a genuine stall. If an incident is already latched,
continue observing without restarting the worker. Write verdict.json in your current directory with JSON
fields round (copy exact value from snapshot), state (healthy, fault or complete), reason (code if fault).
Keep this interactive session open; the supervisor will ask again in an hour."""

def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=25, **kwargs)

def put(path, value):
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)

def get(path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default

def line(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""

def mux(role, *args):
    return run(["tmux", "-S", str(STATE / (role + ".sock")), *args])

def screen(role):
    return mux(role, "capture-pane", "-pt", role, "-S", "-80").stdout

def send(role, value):
    mux(role, "send-keys", "-t", role, "-l", value).check_returncode()
    time.sleep(.6)
    mux(role, "send-keys", "-t", role, "Enter").check_returncode()

def launch(role, cwd, model, mode):
    # Each server and all native helper processes belong to its own systemd cgroup.
    mux(role, "new-session", "-d", "-s", role, "-x", "145", "-y", "50", "-c", str(cwd),
        str(PROGRAM), "--process-model", "in-process", "--model", model,
        "--permission-mode", mode, "--respect-workspace-trust", "false").check_returncode()
    for _ in range(90):
        if "Ask Devin" in screen(role):
            return
        time.sleep(1)
    raise RuntimeError(role + " did not reach the editor")

def git(*args):
    return run(["git", "-C", str(REPO), *args]).stdout.strip()

def worker():
    # A restart after loss of the worker must be reviewed, never replay the goal blindly.
    if any((STATE / name).exists() for name in ("incident", "finished", "started")):
        return
    (STATE / "started").write_text(str(int(time.time())))
    launch("abcd", REPO, "swe-2-1-max", "dangerous")
    send("abcd", "/goal " + " ".join(TASK.split()))
    while not (STATE / "incident").exists() and not (STATE / "finished").exists():
        if mux("abcd", "has-session", "-t", "abcd").returncode:
            raise RuntimeError("worker terminal exited")
        time.sleep(2)
    mux("abcd", "send-keys", "-t", "abcd", "C-c")
    time.sleep(2)
    # Exiting the service also reaps its tmux server and the worker process tree.

def snapshot():
    mem = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines() if l.startswith(("MemAvailable:", "MemTotal:"))}
    pane = screen("abcd")
    head = git("rev-parse", "HEAD")
    marker = line(STATE / "completion")
    return dict(round=int(time.time()), free_mib=shutil.disk_usage(REPO).free // 1048576,
                avail_mib=mem["MemAvailable"] // 1024, total_mib=mem["MemTotal"] // 1024,
                load=os.getloadavg(), cpu=os.cpu_count(), head=head, origin=git("rev-parse","origin/main"),
                dirty=len(git("status","--porcelain").splitlines()),
                worker=run(["systemctl","is-active",WORK]).stdout.strip(),
                qq=run(["systemctl","is-active","pa-qq.service"]).stdout.strip(),
                goal_running="goal running" in pane.lower(), goal_paused="goal paused" in pane.lower(),
                screen_digest=hashlib.sha256(pane.encode()).hexdigest()[:16],
                completion=bool(marker and re.fullmatch("[0-9a-f]{40}", marker) and marker == head == git("rev-parse","origin/main")),
                reason_codes=sorted(CODES))

def fault(reason, info):
    if (STATE / "incident").exists():
        return
    put(STATE / "incident", {"reason": reason, "round": info["round"]})

def publish_alert():
    incident = get(STATE / "incident")
    if not incident or (PUBLIC / "incident.json").exists():
        return
    # Only publish a stopped claim after systemd has reaped the entire worker unit.
    if run(["systemctl", "is-active", WORK]).stdout.strip() in ("active", "activating", "deactivating"):
        return
    put(PUBLIC / "incident.json", incident)

def monitor():
    if (STATE / "finished").exists():
        return
    folder = STATE / "monitor"
    folder.mkdir(exist_ok=True)
    launch("hourly", folder, "swe-2-high", "accept-edits")
    for _ in range(60):
        if (STATE / "incident").exists() or "goal running" in screen("abcd").lower():
            break
        time.sleep(1)
    ready = time.monotonic()
    next_round = ready
    pending = None
    while True:
        now = time.monotonic()
        publish_alert()
        if mux("hourly","has-session","-t","hourly").returncode:
            fault("monitor_unavailable", {"round": int(time.time())})
            raise RuntimeError("monitor terminal exited")
        if now >= next_round:
            info = snapshot()
            previous = get(folder / "snapshot.json", {})
            info["previous"] = {k: previous.get(k) for k in ("round","head","dirty","screen_digest")}
            info["incident"] = get(STATE / "incident")
            put(folder / "snapshot.json", info)
            for condition, reason in [(info["free_mib"] < 512, "disk"), (info["avail_mib"] < 80, "memory"),
                                      (info["qq"] != "active", "service_failure")]:
                if condition:
                    fault(reason, info)
            send("hourly", " ".join(REVIEW.split()) + " Inspect round " + str(info["round"]) + " now.")
            pending = (info, now)
            next_round += HOUR
        if now-ready > 120 and not (STATE / "finished").exists():
            issue = line(STATE / "worker-issue")
            if issue in CODES:
                fault(issue, {"round":int(time.time())})
            if run(["systemctl","is-active",WORK]).stdout.strip() in ("inactive","failed"):
                fault("worker_stopped", {"round":int(time.time())})
        if pending:
            info, started = pending
            answer = get(folder / "verdict.json", {})
            if isinstance(answer, dict) and answer.get("round") == info["round"]:
                state, reason = answer.get("state"), answer.get("reason")
                if state == "healthy":
                    pending = None
                elif state == "fault" and reason in CODES:
                    fault(reason, info)
                    pending = None
                elif state == "complete" and not (STATE / "incident").exists():
                    fresh = snapshot()
                    if fresh["completion"] and not fresh["goal_running"] and not fresh["goal_paused"]:
                        put(STATE / "finished", {"head":fresh["head"], "round":info["round"]})
                        return
            if pending and now-started >= 600:
                fault("monitor_unavailable", info)
                pending = None
        time.sleep(5)

if __name__ == "__main__":
    action = argparse.ArgumentParser()
    action.add_argument("role", choices=("worker","monitor"))
    role = action.parse_args().role
    if role == "worker":
        worker()
    else:
        try:
            monitor()
        except Exception:
            fault("monitor_unavailable", {"round":int(time.time())})
            time.sleep(6)
            publish_alert()
            raise
