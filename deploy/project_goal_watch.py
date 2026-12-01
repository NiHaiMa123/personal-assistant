"""Recover a lost project terminal and publish content-free state for owner chat."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time


def run(args, *, check=True):
    return subprocess.run(args, text=True, capture_output=True, timeout=10, check=check)


def activity(path, session):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2) as db:
        rows = db.execute("""SELECT created_at, chat_message FROM message_nodes
            WHERE session_id=? ORDER BY row_id DESC LIMIT 32""", (session,)).fetchall()
    empty = 0
    last_tool = 0
    for stamp, raw in rows:
        message = json.loads(raw)
        if message.get("role") == "tool" or message.get("tool_calls"):
            last_tool = stamp
            break
        if message.get("role") == "assistant":
            meta = message.get("metadata") or {}
            if meta.get("finish_reason") == "max_tokens" and not message.get("content"):
                empty += 1
            else:
                break
    return empty, last_tool, rows[0][0] if rows else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("session")
    parser.add_argument("binary", type=Path)
    parser.add_argument("status", type=Path)
    args = parser.parse_args()
    root, status = args.root, args.status
    repo = root / "repo"
    target = "=goal:"
    tmux = ["tmux", "-S", str(root / "control.sock")]
    def mux(*parts, check=True):
        return run([*tmux, *parts], check=check)
    def send(command):
        mux("send-keys", "-t", target, "-l", command)
        time.sleep(0.5)
        mux("send-keys", "-t", target, "Enter")
    launch = [str(args.binary), "--process-model", "in-process", "--model", "swe-2-1-max",
              "--permission-mode", "smart", "--respect-workspace-trust", "false", "--resume", args.session]
    launched = 0
    activate = False
    nudged = 0
    notified = ("", 0)
    while True:
        now = int(time.time())
        state = {"observed": now, "state": "unavailable"}
        try:
            state["commit"] = run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"]).stdout.strip()
            state["dirty_files"] = len(run(["git", "-C", str(repo), "status", "--porcelain"]).stdout.splitlines())
            empty, last_tool, last_message = activity(root / "data/devin/cli/sessions.db", args.session)
            state.update(empty_replies=empty, last_tool=last_tool)
            pane = mux("display-message", "-p", "-t", target, "#{pane_dead}:#{pane_current_command}", check=False)
            if pane.returncode or not pane.stdout.startswith("0:"):
                if now - launched >= 180:
                    launched = now
                    mux("set-option", "-g", "default-shell", "/bin/bash")
                    if mux("has-session", "-t", "=goal", check=False).returncode:
                        mux("new-session", "-d", "-s", "goal", "-x", "125", "-y", "45", "-c", str(repo), *launch)
                    elif pane.stdout.startswith("1:"):
                        mux("respawn-pane", "-t", target, "-c", str(repo), *launch)
                    activate = True
                state["state"] = "recovering"
            elif pane.stdout.strip() == "0:devin":
                screen = mux("capture-pane", "-p", "-t", target).stdout
                footer = "\n".join(screen.strip().splitlines()[-5:])
                ready = ("Ask Devin to build" in footer and "SWE-2.1 Max" in footer
                         and not re.search(r"confirm|allow once|permission required", footer, re.I))
                accepts_guidance = (ready or "❭ Guide Devin while it works" in footer) and "SWE-2.1 Max" in footer
                running = "Goal running" in footer
                state["state"] = "running" if running else "idle"
                if "Approval required" in screen and "confirm" in footer:
                    state["state"] = "waiting_permission"
                    accepts_guidance = ready = False
                elif not running and "❭ Guide Devin while it works" in footer:
                    state["state"] = "processing"
                if running:
                    activate = False
                if activate and ready and not running:
                    send("/goal Continue the open deliveries in docs/devin-goal.md from the last committed checkpoint. Make the next concrete code change.")
                    activate = False
                elif empty >= 2 and state["state"] != "waiting_permission":
                    state["state"] = "empty_replies"
                    # One bounded redirection per idle period, only at the normal editor.
                    # Never dismiss a permission prompt or resubmit a tool action.
                    if running and accepts_guidance and now - nudged >= 900 and now - last_message > 60:
                        send("Work in one small step. Use a single targeted file edit or command now; resume the larger plan after committing that step.")
                        nudged = now
                elif running and (not last_message or now - last_message > 900):
                    state["state"] = "no_recent_activity"
                inbox = root / "qq-inbox/requests.sqlite"
                if accepts_guidance and "Goal paused" not in footer and inbox.exists():
                    with sqlite3.connect(inbox.as_uri() + "?mode=ro", uri=True, timeout=2) as db:
                        row = db.execute("SELECT id FROM owner_request WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
                    if row and re.fullmatch("[0-9a-f]{32}", row[0]) and (row[0] != notified[0] or now - notified[1] >= 300):
                        # Send only a generated ID through the terminal. The original text
                        # is data in the private inbox and cannot become terminal keystrokes.
                        send("Owner QQ work order: run python3 -m assistant_cli.project_requests take " + row[0]
                             + ". Handle this request in context now. Report a brief actual result on stdin to "
                             + "python3 -m assistant_cli.project_requests finish " + row[0]
                             + " (or failed with a reason), then continue your goal.")
                        notified = (row[0], now)
            else:
                state["state"] = "unexpected_program"
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            state["state"] = "unavailable"
        tmp = status.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, status)
        time.sleep(20)


if __name__ == "__main__":
    main()
