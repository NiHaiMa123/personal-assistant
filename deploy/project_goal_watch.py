"""Attach-only project terminal watcher with content-free state and opt-in checkpoint control."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import sys

service_pythonlib = Path(__file__).resolve().parent / "pythonlib"
if service_pythonlib.is_dir():
    sys.path.insert(0, str(service_pythonlib))
elif Path(__file__).resolve().parent.name == "deploy":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from assistant_cli import checkpoint_exec, project_control, goal_checkpoint


def run(args, *, check=True):
    return subprocess.run(args, text=True, capture_output=True, timeout=10, check=check)




def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def read_control(path, now):
    try:
        data = project_control._read_bounded_json(path, 1024)
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError:
        return {"action": "invalid", "token": "", "error": "unreadable"}
    except (AttributeError, TypeError, ValueError):
        try:
            path.unlink()
        except OSError:
            pass
        return {"action": "invalid", "token": "", "error": "invalid"}
    try:
        if (data.get("action") not in ("pause", "resume") or not re.fullmatch("[0-9a-f]{16}", data.get("token", ""))
                or not isinstance(data.get("requested"), int) or not 0 <= now - data["requested"] <= 300):
            raise ValueError("invalid")
        return data
    except (AttributeError, TypeError, ValueError):
        return {"action": "invalid", "token": "", "error": "invalid"}


def control_decision(action, state, accepts_guidance):
    """Terminal pause/resume is intentionally unavailable for uninstrumented Goals.

    Real Ctrl+C was observed to cancel a subprocess and leave an idle ``Canceled``
    terminal, not a resumable ``Goal paused`` state.  Checkpointed jobs are handled
    through ``process_checkpoint_controls`` without terminal input.
    """
    if action in ("pause", "resume"):
        return None, "rejected", "未插装检查点的 Goal 不能用终端按键假装暂停或恢复；请使用 opt-in checkpoint 工作项。"
    return None, "rejected", "控制请求格式无效。"


def checkpoint_path(root):
    root = Path(root)
    configured = os.environ.get("PA_GOAL_CHECKPOINT")
    if configured:
        return Path(configured)
    return root / "checkpoint-state" / "goal-checkpoint.sqlite"


def checkpoint_snapshot(root, session, now=None):
    """Return the single unfinished job's immutable binding and effective state.

    The binding is structured local watcher state, never model text or a terminal
    screen scrape.  It is published only in the private runtime status file so the
    enqueue side can bind one request to the exact job that was observed.
    """
    path = checkpoint_path(root)
    if not path.exists():
        return None, None
    try:
        with goal_checkpoint.connect(path) as db:
            rows = db.execute("""SELECT job_id FROM checkpoint_job WHERE session_id=? AND state!='done'
                ORDER BY updated DESC""", (session,)).fetchall()
            if not rows:
                return None, None
            if len(rows) > 1:
                return None, "ambiguous"
            job_id = rows[0]["job_id"]
            identity = goal_checkpoint.identity_binding(db, job_id, session_id=session)
            effective = goal_checkpoint.job_status(db, job_id, session_id=session, now=now)["state"]
            return dict(identity, state=effective), effective
    except (OSError, sqlite3.Error, ValueError):
        return None, "unavailable"


def _load_claimed_control(claim, control, now):
    """Revalidate the exact atomic file after claiming it.

    The pre-claim scan and post-claim processing both validate schema, filename,
    sequence and binding so a replaced or malformed file cannot be interpreted as
    a valid control for a different job.
    """
    loaded = project_control.read_control_request(claim, now)
    if loaded != control:
        raise ValueError("控制文件在认领后发生变化，拒绝处理。")
    return loaded


def process_checkpoint_controls(root, session, now, project_root=None):
    """Consume ordered control inbox entries without terminal input."""
    results = []
    state_root = Path(project_root) if project_root else Path(root)
    path = checkpoint_path(state_root)
    recovered = [(claim, control, claim) for claim, control in project_control.processing_requests(root, now)]
    pending = []
    for request_path, control in project_control.pending_requests(root, now):
        claim = project_control.claim_request(request_path, root)
        if claim is not None:
            pending.append((request_path, control, claim))
    entries = sorted(recovered + pending, key=lambda item: (item[1].get("sequence", 0), item[1].get("token", "")))
    for request_path, control, claim in entries:
        action, token = control["action"], control["token"]
        try:
            control = _load_claimed_control(claim, control, now)
            if not path.exists():
                raise ValueError("检查点状态库不存在，无法证明这是 opt-in 工作项。")
            with goal_checkpoint.connect(path) as db:
                unfinished = db.execute("""SELECT count(*) c FROM checkpoint_job
                    WHERE session_id=? AND state!='done'""", (session,)).fetchone()["c"]
                if unfinished > 1:
                    raise ValueError("同一后台会话存在多个未结束检查点工作项，身份歧义，拒绝控制。")
                job_id = goal_checkpoint.validate_binding(db, control["binding"], session_id=session)
                outcome = goal_checkpoint.request_control(db, job_id, action, session_id=session,
                    token=token, sequence=control.get("sequence"), now=now)
                detail = outcome["detail"]
                if outcome["status"] == "duplicate" and outcome.get("pause_requested"):
                    detail += "已有更新的暂停生效；这个旧重复请求未恢复认领。"
                if (action == "resume" and outcome["status"] in ("accepted", "duplicate", "already")
                        and outcome.get("state") == "running" and not outcome.get("pause_requested")):
                    detail += "同一检查点工单保持原 ID；只有验证无暂停后才能由同 ID 原子认领。"
                result = {"action": action, "token": token, "sequence": control.get("sequence", 0),
                          "status": outcome["status"], "detail": detail, "observed": now,
                          "job_state": outcome.get("state"), "job_id": job_id}
        except (OSError, sqlite3.Error, ValueError) as exc:
            result = {"action": action, "token": token, "sequence": control.get("sequence", 0),
                      "status": "rejected", "detail": str(exc), "observed": now}
        project_control.complete_request(claim, root, result)
        results.append(result)
    return results


def checkpoint_suppressed(root, session):
    path = checkpoint_path(root)
    if not path.exists():
        return False
    try:
        with goal_checkpoint.connect(path) as db:
            return goal_checkpoint.suppress_dispatch(db, session)
    except (OSError, sqlite3.Error):
        return True


def checkpoint_state(root, session):
    return checkpoint_snapshot(root, session)[1]


def _read_queue_candidates(inbox):
    """Read bounded queue state only; never create, migrate or write the inbox."""
    with sqlite3.connect(inbox.as_uri() + "?mode=ro", uri=True, timeout=2) as db:
        db.row_factory = sqlite3.Row
        has_identity = bool(db.execute("""SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='checkpoint_order_identity'""").fetchone())
        if has_identity:
            rows = db.execute("""SELECT o.id,o.state,i.job_id,i.namespace,i.session_id,i.spec_sha256,i.created
                FROM owner_request o LEFT JOIN checkpoint_order_identity i ON i.request_id=o.id
                WHERE o.state IN ('queued','checkpoint_paused') ORDER BY o.rowid LIMIT 20""").fetchall()
        else:
            rows = db.execute("""SELECT id,state,NULL namespace,NULL session_id,NULL spec_sha256,NULL created
                FROM owner_request WHERE state IN ('queued','checkpoint_paused') ORDER BY rowid LIMIT 20""").fetchall()
        return [dict(row) for row in rows]


def _identity_from_queue_row(row):
    if row.get("namespace") is None or row.get("job_id") != row["id"]:
        return None
    return {"job_id": row["job_id"], "namespace": row["namespace"], "session_id": row["session_id"],
            "spec_sha256": row["spec_sha256"], "created": row["created"]}


@dataclass(frozen=True)
class SelectedOrder:
    ident: str
    checkpointed: bool


def select_dispatch_order(inbox, checkpoint_db, session, *, allow_checkpointed=True, now=None):
    """Choose one row using read-only queue access.

    Ordinary queued rows keep the legacy behavior.  A bound checkpointed row is
    selectable only when its exact queue-side identity matches durable checkpoint
    state, the job is running, no pause is desired, and no active/unknown step is
    recorded.  A checkpoint_paused row is therefore selected under the same ID;
    the watcher never rewrites it to queued and never moves work to another row.
    """
    inbox = Path(inbox)
    checkpoint_db = Path(checkpoint_db)
    if not inbox.exists():
        return None
    checkpoint = None
    try:
        rows = _read_queue_candidates(inbox)
        if checkpoint_db.exists():
            checkpoint = goal_checkpoint.connect_readonly(checkpoint_db)
        for row in rows:
            ident = row["id"]
            state = row["state"]
            identity = _identity_from_queue_row(row)
            if identity is None:
                if row.get("namespace") is not None:
                    # A present but row-mismatched identity is corrupt/ambiguous,
                    # never a downgrade to an ordinary uninstrumented order.
                    continue
                if state != "queued":
                    continue
                legacy_bound = False
                if checkpoint is not None and re.fullmatch("[0-9a-f]{32}", ident):
                    legacy_bound = bool(checkpoint.execute(
                        "SELECT 1 FROM checkpoint_job WHERE job_id=? AND session_id=?",
                        (ident, session)).fetchone())
                if not legacy_bound:
                    return SelectedOrder(ident, False)
                # A legacy checkpointed row without structured queue identity is
                # ambiguous and fail-closed; it is not treated as an ordinary row.
                continue
            if not allow_checkpointed or checkpoint is None:
                continue
            try:
                goal_checkpoint.validate_claimable_binding(
                    checkpoint, identity, session_id=session, now=now)
            except (OSError, sqlite3.Error, ValueError):
                continue
            return SelectedOrder(ident, True)
    except (OSError, sqlite3.Error, ValueError):
        return None
    finally:
        if checkpoint is not None:
            checkpoint.close()
    return None



def select_dispatch_id(inbox, checkpoint_db, session, *, allow_checkpointed=True, now=None):
    """ID-only lookup for diagnostics; dispatch must retain the validated kind."""
    order = select_dispatch_order(inbox, checkpoint_db, session,
                                  allow_checkpointed=allow_checkpointed, now=now)
    return order.ident if order else None


def selected_dispatch_instruction(order, *, checkpoint_code=None, inbox=None, checkpoint_db=None):
    return dispatch_instruction(order.ident, order.checkpointed, checkpoint_code=checkpoint_code,
                                inbox=inbox, checkpoint_db=checkpoint_db)


def dispatch_instruction(ident, checkpointed, *, checkpoint_code=None, inbox=None, checkpoint_db=None):
    if checkpointed:
        command = checkpoint_exec.take_command(checkpoint_code, inbox, checkpoint_db, ident)
        return ("Owner QQ work order: run exactly this command line:\n" + command
            + "\nHandle this opt-in checkpointed request in context now. Follow its quiet checkpoint instructions exactly; "
            + "use checkpoint-pause only after a durable held checkpoint, and report finish or failed only for a final outcome. Then continue your goal.")
    return ("Owner QQ work order: run python3 -m assistant_cli.project_requests take " + ident
        + ". Handle this request in context now. Report a brief actual result on stdin to "
        + "python3 -m assistant_cli.project_requests finish " + ident
        + " (or failed with a reason), then continue your goal.")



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
    activate = False
    nudged = 0
    notified = ("", 0)
    while True:
        now = int(time.time())
        state = {"observed": now, "state": "unavailable"}
        suppressed = True
        try:
            state["commit"] = run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"]).stdout.strip()
            state["dirty_files"] = len(run(["git", "-C", str(repo), "status", "--porcelain"]).stdout.splitlines())
            empty, last_tool, last_message = activity(root / "data/devin/cli/sessions.db", args.session)
            state.update(empty_replies=empty, last_tool=last_tool)
            pane = mux("display-message", "-p", "-t", target, "#{pane_dead}:#{pane_current_command}", check=False)
            if pane.returncode or not pane.stdout.startswith("0:"):
                # Attach-only production policy: never create or respawn the Goal terminal.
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
                control_results = process_checkpoint_controls(status.parent, args.session, now, project_root=root)
                if control_results:
                    latest = control_results[-1]
                    if any(result.get("action") == "resume" and result.get("status") in ("accepted", "duplicate", "already")
                            and result.get("job_state") == "running" for result in control_results):
                        notified = ("", 0)
                    state.update(control_action=latest["action"], control_status=latest["status"], control_detail=latest["detail"])
                    if latest.get("job_state"):
                        state["checkpoint_state"] = latest["job_state"]
                suppressed = checkpoint_suppressed(root, args.session)
                snapshot, current_checkpoint = checkpoint_snapshot(root, args.session, now=now)
                if current_checkpoint:
                    state["checkpoint_state"] = current_checkpoint
                if snapshot:
                    state["checkpoint_job"] = snapshot
                if suppressed:
                    state["checkpoint_suppressed"] = True
                if running:
                    activate = False
                if activate and ready and not running and not suppressed:
                    send("/goal Continue the open deliveries in docs/devin-goal.md from the last committed checkpoint. Make the next concrete code change.")
                    activate = False
                elif not suppressed and empty >= 2 and state["state"] not in ("waiting_permission", "paused"):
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
                    code_dir = None
                    try:
                        candidate_code = checkpoint_exec.require_code_dir()
                        if checkpoint_exec.layout_complete(candidate_code):
                            code_dir = candidate_code
                    except ValueError:
                        code_dir = None
                    order = select_dispatch_order(inbox, checkpoint_path(root), args.session,
                                                  allow_checkpointed=code_dir is not None, now=now)
                    if order and (order.ident != notified[0] or now - notified[1] >= 300):
                        instruction = selected_dispatch_instruction(
                            order, checkpoint_code=code_dir, inbox=inbox, checkpoint_db=checkpoint_path(root))
                        send(instruction)
                        notified = (order.ident, now)
            else:
                state["state"] = "unexpected_program"
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            state["state"] = "unavailable"
        write_json(status, state)
        time.sleep(20)


if __name__ == "__main__":
    main()
