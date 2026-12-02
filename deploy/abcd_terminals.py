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
CONTINUITY = os.environ.get("PA_GOAL") == "continuity"
STATE = ROOT / ("continuity-run" if CONTINUITY else "abcd-run")
PUBLIC = Path("/var/lib/pa-continuity-alert" if CONTINUITY else "/var/lib/pa-abcd-alert")
PROGRAM = ROOT / "cli-3000.15.14/bin/devin"
WORK = "pa-continuity-worker.service" if CONTINUITY else "pa-abcd-worker.service"
OBSERVED = Path("/var/lib/pa-abcd-dev/observed")
CONTROL = Path("/var/lib/pa-abcd-dev/control")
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
REVIEW = """You are the independent hourly VPS health reviewer (SWE-2 High). Evaluate the measured snapshot
supplied in this message directly, without tools. Compare device health, service states, the worker
terminal and tracked progress with the previous round. An unchanged commit alone is not a fault.
For a genuine issue choose a reason from reason_codes. Complete only if completion is true, the goal
has finished, and the committed progress supports deployed A-D. Keep observing after a latched fault.
Respond with one line containing four space-separated words: PA_REVIEW, the numeric round from the data,
the state (healthy/fault/complete), then the reason (none or one code). Wait here for the next hour."""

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

def launch(role, cwd, model, mode, resume=None):
    # Each server and all native helper processes belong to its own systemd cgroup.
    mux(role, "new-session", "-d", "-s", role, "-x", "145", "-y", "50", "-c", str(cwd),
        str(PROGRAM), "--process-model", "in-process", "--model", model,
        "--permission-mode", mode, "--respect-workspace-trust", "false",
        *(["--resume", resume] if resume else [])).check_returncode()
    for _ in range(90):
        terminal = screen(role)
        if "Ask Devin" in terminal or (resume and "Guide Devin while it works" in terminal):
            return
        time.sleep(1)
    raise RuntimeError(role + " did not reach the editor")

def git(*args):
    return run(["git", "-C", str(REPO), *args]).stdout.strip()

def worker():
    # A restart after loss of the worker must be reviewed, never replay the goal blindly.
    if (STATE / "finished").exists():
        return
    resume = None
    if (STATE / "incident").exists() or (STATE / "started").exists():
        # An operator supplies the matching incident and native session after fixing the fault.
        request = get(STATE / "resume-request.json", {})
        incident = get(STATE / "incident", {})
        if not incident or request.get("round") != incident.get("round"):
            return
        resume = request.get("session", "")
        if not re.fullmatch("[a-zA-Z0-9_-]{1,96}", resume):
            raise ValueError("invalid native session for recovery")
        archive = STATE / ("incident-" + str(incident["round"]))
        archive.mkdir(exist_ok=True)
        for item in (PUBLIC / "incident.json", STATE / "worker-issue", STATE / "started",
                     STATE / "resume-request.json", STATE / "incident"):
            if item.exists():
                item.rename(archive / item.name)
    (STATE / "started").write_text(str(int(time.time())))
    launch("abcd", REPO, "swe-2-1-max", "dangerous", resume)
    objective = TASK if not resume else (
        "Resume the A-D goal from your original session. Read the newest docs/progress.md first. "
        "The administrator has resolved the deployment block; check the live version. Keep the six "
        "unrelated edits. Verify remaining natural-language A-D acceptance, including paraphrases beyond "
        "the writing fixture and forgetting in the same conversation. Address actual gaps; record the "
        "commit, real verification and any needed targeted rollout in docs/progress.md. Do not repeat "
        "the fixed-account migration. Stay within A-D. Complete per the original completion protocol.")
    if CONTINUITY:
        objective = ("Implement and deploy all four slices of docs/goal-qq-task-continuity.md on main. "
                     "Read that goal, plan.md and docs/progress.md first. Start now with actual code. "
                     "Use the current daily model for acceptance. Follow that document's completion and incident protocol.")
    send("abcd", "/goal " + " ".join(objective.split()))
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
    info = dict(round=int(time.time()), free_mib=shutil.disk_usage(REPO).free // 1048576,
                avail_mib=mem["MemAvailable"] // 1024, total_mib=mem["MemTotal"] // 1024,
                load=os.getloadavg(), cpu=os.cpu_count(), head=head, origin=git("rev-parse","origin/main"),
                dirty=len(git("status","--porcelain").splitlines()),
                worker=run(["systemctl","is-active",WORK]).stdout.strip(),
                qq=run(["systemctl","is-active","pa-qq.service"]).stdout.strip(),
                goal_running="goal running" in " ".join(pane.strip().splitlines()[-5:]).lower(),
                goal_paused="goal paused" in " ".join(pane.strip().splitlines()[-5:]).lower(),
                tool_events_in_view=sum(l.lstrip().startswith("✓") for l in pane.splitlines()),
                approval_wait="↵ confirm" in pane[-1200:] and "Deny" in pane[-1200:],
                worker_cpu=run(["systemctl","show",WORK,"-p","CPUUsageNSec","--value"]).stdout.strip(),
                recent_commits=git("log","-4","--format=%h %s")[:520],
                progress_evidence=git("log","-1","-p","--format=","--","docs/progress.md")[-2600:] if marker else "",
                screen_digest=hashlib.sha256(pane.encode()).hexdigest()[:16],
                completion=bool(marker and re.fullmatch("[0-9a-f]{40}", marker) and marker == head == git("rev-parse","origin/main")),
                reason_codes=sorted(CODES))
    if os.environ.get("PA_ISOLATED_REVIEW"):
        report = get(OBSERVED / "worker.json", {})
        for key in ("head","origin","dirty","goal_running","goal_paused","tool_events_in_view",
                    "approval_wait","recent_commits","progress_evidence","screen_digest","completion"):
            if key in report:
                info[key] = report[key]
    return info

def fault(reason, info):
    if (STATE / "incident").exists():
        return
    put(STATE / "incident", {"reason": reason, "round": info["round"]})

def publish_alert():
    incident = get(STATE / "incident")
    if os.environ.get("PA_ISOLATED_REVIEW") and incident and not (CONTROL / "stop.json").exists():
        put(CONTROL / "stop.json", incident)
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
        if ((STATE / "incident").exists() or "goal running" in screen("abcd").lower()
                or (os.environ.get("PA_ISOLATED_REVIEW") and (OBSERVED / "worker.json").exists())):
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
            info["previous"] = {k: previous.get(k) for k in ("round","head","dirty","screen_digest","worker_cpu")}
            info["incident"] = get(STATE / "incident")
            put(folder / "snapshot.json", info)
            for condition, reason in [(info["free_mib"] < 512, "disk"), (info["avail_mib"] < 80, "memory"),
                                      (info["qq"] != "active", "service_failure")]:
                if condition:
                    fault(reason, info)
            review = REVIEW.replace("deployed A-D", "deployed QQ session recovery, steering, stop/resume and file delivery") if CONTINUITY else REVIEW
            send("hourly", " ".join(review.split()) + " Snapshot: " + json.dumps(info,ensure_ascii=False))
            pending = (info, now)
            next_round += HOUR
        if now-ready > 120 and not (STATE / "finished").exists():
            isolated = bool(os.environ.get("PA_ISOLATED_REVIEW"))
            report = get(OBSERVED / "worker.json", {}) if isolated else {}
            issue = report.get("issue") or line(STATE / "worker-issue")
            if issue in CODES:
                fault(issue, {"round":int(time.time())})
            if not report.get("completion") and run(["systemctl","is-active",WORK]).stdout.strip() in ("inactive","failed"):
                fault("worker_stopped", {"round":int(time.time())})
        if pending:
            info, started = pending
            answer = {}
            pattern = rf"(?m)^\s*PA_REVIEW {info['round']} (healthy|fault|complete) ([a-z_]+)\s*$"
            match = re.search(pattern, screen("hourly"))
            if match:
                answer = {"round":info["round"],"state":match[1],"reason":match[2]}
                put(folder / "verdict.json", answer)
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
