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




def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def read_control(path, now):
    try:
        raw = path.read_bytes()
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError:
        return {"action": "invalid", "token": "", "error": "unreadable"}
    try:
        if len(raw) > 1024:
            raise ValueError("oversize")
        data = json.loads(raw)
        if (data.get("action") not in ("pause", "resume") or not re.fullmatch("[0-9a-f]{16}", data.get("token", ""))
                or not isinstance(data.get("requested"), int) or not 0 <= now - data["requested"] <= 300):
            raise ValueError("invalid")
        return data
    except (AttributeError, TypeError, ValueError):
        return {"action": "invalid", "token": "", "error": "invalid"}


def control_decision(action, state, accepts_guidance):
    if action == "pause":
        if state in ("running", "processing"):
            return "interrupt", "accepted", "暂停请求已送到终端；确认暂停前仍按运行中处理。"
        if state == "paused":
            return None, "already", "项目已经处于暂停状态。"
        if state == "waiting_permission":
            return None, "rejected", "终端正在等待权限确认；不能用暂停代替权限决定。"
        return None, "rejected", "当前没有正在运行、可暂停的项目回合。"
    if action == "resume":
        if state == "paused" and accepts_guidance:
            return "resume", "accepted", "继续请求已送到终端。"
        if state in ("running", "processing"):
            return None, "already", "项目已经在运行。"
        if state == "waiting_permission":
            return None, "rejected", "终端正在等待权限确认；请先处理权限，不能用它代替继续。"
        return None, "rejected", "项目不在可恢复的暂停状态。"
    return None, "rejected", "控制请求格式无效。"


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
              "--permission-mode", os.environ.get("PA_PROJECT_PERMISSION_MODE", "smart"),
              "--respect-workspace-trust", "false", "--resume", args.session]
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
                paused = "Goal paused" in footer
                state["state"] = "paused" if paused else "running" if running else "idle"
                if "Approval required" in screen and "confirm" in footer:
                    state["state"] = "waiting_permission"
                    accepts_guidance = ready = False
                elif not running and not paused and "❭ Guide Devin while it works" in footer:
                    state["state"] = "processing"
                control = read_control(status.with_name("control.json"), now)
                if control:
                    effect, control_status, detail = control_decision(control["action"], state["state"], accepts_guidance)
                    if effect == "interrupt":
                        mux("send-keys", "-t", target, "C-c")
                    elif effect == "resume":
                        send("/goal resume")
                    result = {"action": control["action"], "token": control["token"], "status": control_status,
                              "detail": detail, "observed": now}
                    write_json(status.with_name("control-result.json"), result)
                    state.update(control_action=control["action"], control_status=control_status, control_detail=detail)
                if running:
                    activate = False
                if activate and ready and not running:
                    send("/goal Continue the open deliveries in docs/devin-goal.md from the last committed checkpoint. Make the next concrete code change.")
                    activate = False
                elif empty >= 2 and state["state"] not in ("waiting_permission", "paused"):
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
        write_json(status, state)
        time.sleep(20)


if __name__ == "__main__":
    main()
