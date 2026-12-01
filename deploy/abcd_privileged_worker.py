"""Run the owner-authorized native A-D session in its own systemd unit identity."""
import hashlib
import os
import re
import subprocess
import time

from abcd_terminals import (CODES, CONTROL, OBSERVED, REPO, STATE, git, launch, line,
                            mux, put, screen, send)

def main():
    session = os.environ["PA_NATIVE_SESSION"]
    if not re.fullmatch("[a-zA-Z0-9_-]{1,96}", session):
        raise ValueError("invalid native session")
    subprocess.run(["sudo", "-n", "id", "-u"], check=True, timeout=5)
    launch("abcd", REPO, "swe-2-1-max", "dangerous", session)
    instruction = (
        "Continue ONLY the existing A-D goal from this checkpoint. You now have temporary "
        "noninteractive sudo in this dedicated worker for A-D installation, deployment and validation. "
        "Your working checkout is the current directory. Never change sudoers, create other admin "
        "accounts, or establish persistent privileged access. Preserve unrelated edits. "
        "Continue the natural-language memory and forgetting checks, commit and push main. "
        "Record the installed revision, oneshot and true production status in docs/progress.md. "
        "After all A-D acceptance write the pushed final SHA to ../abcd-run/completion, then finish. "
        "Report a blocking fault in ../abcd-run/worker-issue. Do not work on other phases."
    )
    footer = screen("abcd").strip().splitlines()[-5:]
    send("abcd", instruction if "goal running" in " ".join(footer).lower() else "/goal " + instruction)
    ever_running = False
    idle_since = None
    while True:
        pane = screen("abcd")
        footer = " ".join(pane.strip().splitlines()[-5:]).lower()
        running = "goal running" in footer
        paused = "goal paused" in footer
        if running:
            ever_running = True
            idle_since = None
        elif idle_since is None:
            idle_since = time.monotonic()
        head = git("rev-parse","HEAD")
        origin = git("rev-parse","origin/main")
        marker = line(STATE / "completion")
        complete = bool(re.fullmatch("[a-f0-9]{40}", marker) and marker == head == origin)
        issue = line(STATE / "worker-issue")
        absent = not pane.strip()
        expired = idle_since is not None and time.monotonic()-idle_since > (15 if ever_running else 120)
        halt = paused or absent or expired or complete or issue in CODES or (CONTROL / "stop.json").exists()
        report = dict(head=head,origin=origin,dirty=len(git("status","--porcelain").splitlines()),
                      goal_running=running and not halt,goal_paused=paused,completion=complete,
                      tool_events_in_view=sum(l.lstrip().startswith("✓") for l in pane.splitlines()),
                      approval_wait="↵ confirm" in footer, recent_commits=git("log","-4","--format=%h %s")[:520],
                      progress_evidence=git("log","-1","-p","--format=","--","docs/progress.md")[-2600:] if complete else "",
                      issue=issue if issue in CODES else "", screen_digest=hashlib.sha256(pane.encode()).hexdigest()[:16])
        put(OBSERVED / "worker.json",report)
        if halt:
            return
        time.sleep(5)

if __name__ == "__main__":
    main()
