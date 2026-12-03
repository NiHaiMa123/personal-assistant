"""Opt-in cooperative checkpoint protocol for pausable background work items.

Pause never freezes a running step.  It only prevents additional steps after
an indivisible step completes.  Unknown partially applied steps block resume.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

ID = re.compile(r"[a-z0-9][a-z0-9:_.-]{2,127}")
SESSION = re.compile(r"[0-9A-Za-z:_.-]{8,128}")
STATES = {"running", "waiting_to_pause", "paused", "done", "unknown_step"}
NAMESPACE = "pa-goal-checkpoint/v1"


def connect(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS checkpoint_job(
        job_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, session_id TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
        state TEXT NOT NULL, desired_pause INTEGER NOT NULL DEFAULT 0,
        active_step TEXT, heartbeat INTEGER, created INTEGER NOT NULL, updated INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS checkpoint_step(
        job_id TEXT NOT NULL, step_id TEXT NOT NULL, state TEXT NOT NULL,
        completed INTEGER, result_sha256 TEXT, PRIMARY KEY(job_id,step_id));
    CREATE TABLE IF NOT EXISTS checkpoint_control(
        token TEXT PRIMARY KEY, job_id TEXT NOT NULL, session_id TEXT NOT NULL,
        action TEXT NOT NULL, sequence INTEGER NOT NULL, requested INTEGER NOT NULL,
        status TEXT NOT NULL, detail TEXT NOT NULL, processed INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS checkpoint_control_job ON checkpoint_control(job_id,sequence);
    """)
    job_columns = {row[1] for row in db.execute("PRAGMA table_info(checkpoint_job)")}
    if "namespace" not in job_columns:
        db.execute("ALTER TABLE checkpoint_job ADD COLUMN namespace TEXT NOT NULL DEFAULT 'pa-goal-checkpoint/v1'")
        db.commit()
    columns = {row[1] for row in db.execute("PRAGMA table_info(checkpoint_control)")}
    if "session_id" not in columns:
        db.execute("ALTER TABLE checkpoint_control ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
        db.execute("""UPDATE checkpoint_control SET session_id=COALESCE((
            SELECT checkpoint_job.session_id FROM checkpoint_job
            WHERE checkpoint_job.job_id=checkpoint_control.job_id),'')
            WHERE session_id=''""")
        db.commit()
    try:
        os.chmod(path, 0o600)
    except OSError:
        db.close()
        raise
    return db


def connect_readonly(path):
    """Open durable checkpoint state without creating, migrating or writing it."""
    path = Path(path).absolute()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _spec(steps):
    return hashlib.sha256(json.dumps(steps, separators=(",", ":")).encode()).hexdigest()


def register_job(db, job_id, session_id, steps, now=None):
    now = int(time.time() if now is None else now)
    if (not _valid_id(job_id) or not isinstance(session_id, str) or SESSION.fullmatch(session_id) is None
            or not isinstance(steps, list) or not 0 < len(steps) <= 128
            or len(set(steps)) != len(steps) or any(not _valid_id(step) for step in steps)):
        raise ValueError("invalid checkpoint job identity or step list")
    spec = _spec(steps)
    db.execute("BEGIN IMMEDIATE")
    with db:
        row = db.execute("SELECT namespace,session_id,spec_sha256 FROM checkpoint_job WHERE job_id=?", (job_id,)).fetchone()
        if row:
            if (row["namespace"], row["session_id"], row["spec_sha256"]) != (NAMESPACE, session_id, spec):
                raise ValueError("job ID is immutable and cannot be reused")
            return {"status": "already_registered", "job_id": job_id}
        db.execute("""INSERT INTO checkpoint_job
            (job_id,namespace,session_id,spec_sha256,state,desired_pause,active_step,heartbeat,created,updated)
            VALUES(?,?,?,?,?,0,NULL,NULL,?,?)""",
                   (job_id, NAMESPACE, session_id, spec, "running", now, now))
        db.executemany("INSERT INTO checkpoint_step VALUES(?,?,'pending',NULL,NULL)",
                       [(job_id, step) for step in steps])
    return {"status": "registered", "job_id": job_id, "steps": len(steps)}


def _job(db, job_id):
    row = db.execute("SELECT * FROM checkpoint_job WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        raise ValueError("unknown checkpoint job")
    return row


def _stale_active(job, now):
    return bool(job["active_step"] and (job["heartbeat"] is None or now - job["heartbeat"] > 120))


def request_control(db, job_id, action, *, session_id, token=None, sequence=None, now=None):
    if action not in ("pause", "resume"):
        raise ValueError("checkpoint control action must be pause or resume")
    now = int(time.time() if now is None else now)
    if token is None:
        token = uuid4().hex[:16]
    if not re.fullmatch(r"[0-9a-f]{16}", token):
        raise ValueError("checkpoint control token is malformed")
    if sequence is None:
        sequence = time.time_ns()
    if type(sequence) is not int or not 0 < sequence <= 9223372036854775807:
        raise ValueError("checkpoint control sequence is malformed")
    db.execute("BEGIN IMMEDIATE")
    with db:
        job = _job(db, job_id)
        if job["session_id"] != session_id:
            raise ValueError("checkpoint session identity does not match")
        prior = db.execute("""SELECT job_id,session_id,action,sequence,status,detail
            FROM checkpoint_control WHERE token=?""", (token,)).fetchone()
        if prior:
            if ((prior["job_id"], prior["session_id"], prior["action"], prior["sequence"])
                    != (job_id, session_id, action, sequence)):
                raise ValueError("checkpoint control token reuse conflicts with its recorded job, session, action or sequence")
            return {"action": action, "token": token, "status": "duplicate", "detail": prior["detail"],
                    "state": job["state"], "pause_requested": bool(job["desired_pause"])}
        latest = db.execute("""SELECT sequence,token FROM checkpoint_control WHERE job_id=?
            ORDER BY sequence DESC,token DESC LIMIT 1""", (job_id,)).fetchone()
        state = job["state"]
        desired = job["desired_pause"]
        superseded = latest is not None and (sequence, token) < (latest["sequence"], latest["token"])
        if superseded:
            status, detail = "superseded", "已有更新的控制请求生效；这个乱序请求不会改变状态。"
        elif action == "pause":
            if _stale_active(job, now):
                state, status, detail = "unknown_step", "rejected", "活动步骤心跳过期，无法确认副作用状态；拒绝继续声称等待暂停。"
            elif desired or state in ("waiting_to_pause", "paused"):
                status, detail = "already", "该检查点任务已有暂停请求或已经暂停。"
            elif state == "done":
                status, detail = "rejected", "任务已经完成，不能暂停。"
            elif state == "unknown_step":
                status, detail = "rejected", "存在结果未知的步骤，拒绝把不确定状态标成暂停。"
            elif state == "running":
                desired = 1
                if job["active_step"]:
                    if job["heartbeat"] is None or now - job["heartbeat"] > 120:
                        state, status, detail = "unknown_step", "rejected", "活动步骤心跳过期，无法确认副作用状态；拒绝标成等待暂停。"
                    else:
                        state, status, detail = "waiting_to_pause", "accepted", "暂停已登记；当前不可分割步骤仍在执行，任务正在等待暂停。"
                else:
                    state, status, detail = "paused", "accepted", "当前没有执行中的不可分割步骤；任务已停在检查点。"
            else:
                status, detail = "rejected", "任务当前状态未知，拒绝暂停。"
        else:
            if state == "unknown_step" or job["active_step"] and state == "paused" or _stale_active(job, now):
                if state != "unknown_step":
                    state = "unknown_step"
                status, detail = "rejected", "存在结果未知的步骤，拒绝盲目恢复或重试。"
            elif state == "waiting_to_pause":
                if job["active_step"] and (job["heartbeat"] is None or now - job["heartbeat"] > 120):
                    state, status, detail = "unknown_step", "rejected", "活动步骤心跳过期，拒绝取消暂停或盲目恢复。"
                else:
                    desired, state, status, detail = 0, "running", "accepted", "较新的继续请求已取消等待中的暂停；当前步骤继续完成。"
            elif state == "paused":
                desired, state, status, detail = 0, "running", "accepted", "任务已从同一身份和同一检查点恢复。"
            elif state == "running":
                status, detail = "already", "任务已经在运行。"
            elif state == "done":
                status, detail = "rejected", "任务已经完成，拒绝把旧控制重定向或重放。"
            else:
                status, detail = "rejected", "任务当前状态未知，拒绝恢复。"
        db.execute("UPDATE checkpoint_job SET state=?,desired_pause=?,updated=? WHERE job_id=?",
                   (state, desired, now, job_id))
        db.execute("""INSERT INTO checkpoint_control
            (token,job_id,session_id,action,sequence,requested,status,detail,processed)
            VALUES(?,?,?,?,?,?,?,?,?)""",
                   (token, job_id, session_id, action, sequence, now, status, detail, now))
    return {"action": action, "token": token, "status": status, "detail": detail,
            "state": state, "waiting_to_pause": state == "waiting_to_pause", "pause_requested": bool(desired)}


def identity_binding(db, job_id, *, session_id):
    """Return the immutable structural identity used by local control binding."""
    job = _job(db, job_id)
    if job["session_id"] != session_id:
        raise ValueError("checkpoint session identity does not match")
    namespace = job["namespace"] if "namespace" in job.keys() else NAMESPACE
    return {"job_id": job["job_id"], "namespace": namespace, "session_id": job["session_id"],
            "spec_sha256": job["spec_sha256"], "created": job["created"]}


def validate_binding(db, binding, *, session_id):
    """Fail closed unless a control file binding exactly matches durable identity."""
    if not isinstance(binding, dict) or set(binding) != {"job_id", "namespace", "session_id", "spec_sha256", "created"}:
        raise ValueError("控制请求缺少精确的 checkpoint 绑定；旧版无身份请求不能重定向。")
    if (binding["namespace"] != NAMESPACE
            or not _valid_id(binding["job_id"]) or not isinstance(binding["session_id"], str)
            or SESSION.fullmatch(binding["session_id"]) is None
            or not isinstance(binding["spec_sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", binding["spec_sha256"]) is None
            or type(binding["created"]) is not int or binding["created"] <= 0):
        raise ValueError("控制请求的 checkpoint 绑定格式无效，拒绝执行。")
    job = _job(db, binding["job_id"])
    expected = identity_binding(db, job["job_id"], session_id=session_id)
    if binding != expected:
        raise ValueError("控制请求绑定的 checkpoint 工作项身份已变化或不匹配，拒绝执行。")
    return job["job_id"]


def validate_claimable_binding(db, binding, *, session_id, now=None):
    """Require exact identity plus a durable unpaused, non-active running state.

    This is the checkpoint-side precondition for claiming either an initial
    queued checkpointed row or the same checkpoint_paused row after resume.
    """
    validate_binding(db, binding, session_id=session_id)
    status = job_status(db, binding["job_id"], session_id=session_id, now=now)
    if status["active_step"] is not None or status["state"] == "unknown_step":
        raise ValueError("checkpoint step state is active or unknown; refusing to claim possible side effects")
    if status["pause_requested"] or status["state"] in ("waiting_to_pause", "paused"):
        raise ValueError("durable checkpoint pause is still held; refusing stale resume claim")
    if status["state"] != "running":
        raise ValueError("checkpoint job is not in a durable running no-pause state")
    return True


def validate_pause_hold(db, binding, *, session_id, now=None):
    """Require exact identity plus a fully held checkpoint before queueing a hold."""
    validate_binding(db, binding, session_id=session_id)
    status = job_status(db, binding["job_id"], session_id=session_id, now=now)
    if status["active_step"] is not None or status["state"] == "unknown_step":
        raise ValueError("checkpoint step state is active or unknown; refusing to mark the order held")
    if not status["pause_requested"] or status["state"] != "paused":
        raise ValueError("checkpoint pause is not durably held; refusing stale pause state")
    return True


def begin_step(db, job_id, step_id, *, session_id, now=None):
    now = int(time.time() if now is None else now)
    db.execute("BEGIN IMMEDIATE")
    with db:
        job = _job(db, job_id)
        if job["session_id"] != session_id:
            raise ValueError("checkpoint session identity does not match")
        step = db.execute("SELECT * FROM checkpoint_step WHERE job_id=? AND step_id=?", (job_id, step_id)).fetchone()
        if not step:
            raise ValueError("step is outside the immutable job specification")
        if step["state"] == "completed":
            return {"status": "skipped_checkpointed", "step": step_id}
        if job["active_step"]:
            if job["active_step"] == step_id:
                return {"status": "ambiguous_active", "step": step_id,
                        "detail": "该步骤可能已经产生效果；不能盲目重入。"}
            return {"status": "busy", "step": step_id}
        if job["desired_pause"] or job["state"] in ("paused", "waiting_to_pause"):
            return {"status": "paused", "step": step_id, "detail": "暂停已生效或正在等待；不开始新的步骤。"}
        if job["state"] != "running":
            return {"status": "refused_unknown", "step": step_id}
        db.execute("UPDATE checkpoint_job SET active_step=?,heartbeat=?,updated=? WHERE job_id=?", (step_id, now, now, job_id))
        db.execute("UPDATE checkpoint_step SET state='active' WHERE job_id=? AND step_id=?", (job_id, step_id))
    return {"status": "started", "step": step_id}


def complete_step(db, job_id, step_id, *, session_id, result_sha256, now=None):
    now = int(time.time() if now is None else now)
    if not isinstance(result_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", result_sha256):
        raise ValueError("completed step requires a result digest")
    db.execute("BEGIN IMMEDIATE")
    with db:
        job = _job(db, job_id)
        if job["session_id"] != session_id:
            raise ValueError("checkpoint session identity does not match")
        if job["active_step"] != step_id:
            raise ValueError("step is not the recorded active indivisible step")
        old = db.execute("SELECT result_sha256 FROM checkpoint_step WHERE job_id=? AND step_id=?", (job_id, step_id)).fetchone()
        if old["result_sha256"] and old["result_sha256"] != result_sha256:
            raise ValueError("checkpoint result digest changed")
        db.execute("UPDATE checkpoint_step SET state='completed',completed=?,result_sha256=? WHERE job_id=? AND step_id=?",
                   (now, result_sha256, job_id, step_id))
        remaining = db.execute("SELECT count(*) c FROM checkpoint_step WHERE job_id=? AND state!='completed'", (job_id,)).fetchone()["c"]
        state = "done" if not remaining else "paused" if job["desired_pause"] else "running"
        db.execute("UPDATE checkpoint_job SET state=?,active_step=NULL,heartbeat=NULL,updated=? WHERE job_id=?", (state, now, job_id))
    return {"status": "completed", "step": step_id, "job_state": state, "waiting_to_pause": state == "waiting_to_pause"}


def heartbeat(db, job_id, step_id, *, session_id, now=None):
    now = int(time.time() if now is None else now)
    with db:
        job = _job(db, job_id)
        if job["session_id"] != session_id or job["active_step"] != step_id:
            raise ValueError("heartbeat does not match the active checkpoint step")
        db.execute("UPDATE checkpoint_job SET heartbeat=?,updated=? WHERE job_id=?", (now, now, job_id))
    return {"status": "ok", "heartbeat": now}


def next_step(db, job_id, *, session_id):
    job = _job(db, job_id)
    if job["session_id"] != session_id:
        raise ValueError("checkpoint session identity does not match")
    row = db.execute("SELECT step_id FROM checkpoint_step WHERE job_id=? AND state!='completed' ORDER BY rowid LIMIT 1", (job_id,)).fetchone()
    return row["step_id"] if row else None


def job_status(db, job_id, *, session_id, now=None):
    now = int(time.time() if now is None else now)
    job = _job(db, job_id)
    if job["session_id"] != session_id:
        raise ValueError("checkpoint session identity does not match")
    done = db.execute("SELECT count(*) c FROM checkpoint_step WHERE job_id=? AND state='completed'", (job_id,)).fetchone()["c"]
    total = db.execute("SELECT count(*) c FROM checkpoint_step WHERE job_id=?", (job_id,)).fetchone()["c"]
    effective = "unknown_step" if job["active_step"] and (job["heartbeat"] is None or now - job["heartbeat"] > 120) else job["state"]
    return {"job_id": job_id, "state": effective, "recorded_state": job["state"], "active_step": job["active_step"],
            "completed": done, "total": total, "waiting_to_pause": effective == "waiting_to_pause",
            "pause_requested": bool(job["desired_pause"]), "heartbeat": job["heartbeat"]}


def job_suppressed(db, job_id, session_id):
    row = db.execute("""SELECT desired_pause,state,active_step,heartbeat FROM checkpoint_job
        WHERE job_id=? AND session_id=?""", (job_id, session_id)).fetchone()
    if not row:
        return False
    stale = row["active_step"] and (row["heartbeat"] is None or int(time.time()) - row["heartbeat"] > 120)
    return bool(row["desired_pause"] or row["active_step"] or stale or row["state"] in ("waiting_to_pause", "paused", "unknown_step"))


def suppress_dispatch(db, session_id):
    rows = db.execute("""SELECT desired_pause,state,active_step,heartbeat FROM checkpoint_job
        WHERE session_id=? AND state!='done'""", (session_id,)).fetchall()
    now = int(time.time())
    for row in rows:
        stale = row["active_step"] and (row["heartbeat"] is None or now - row["heartbeat"] > 120)
        if row["desired_pause"] or stale or row["state"] in ("waiting_to_pause", "paused", "unknown_step"):
            return True
    return False


def default_path():
    return Path(os.environ.get("PA_GOAL_CHECKPOINT", Path.cwd().parent / "checkpoint-state" / "goal-checkpoint.sqlite"))


def main(argv=None):
    import argparse, sys
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--job", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--steps", help="comma-separated immutable step IDs for register")
    parser.add_argument("--step")
    parser.add_argument("--result-sha256")
    parser.add_argument("--action", required=True,
        choices=("register", "begin", "complete", "heartbeat", "next", "status", "pause", "resume"))
    args = parser.parse_args(argv)
    db = connect(args.db or default_path())
    try:
        if args.action == "register":
            if not args.steps: parser.error("register requires --steps")
            result = register_job(db, args.job, args.session, args.steps.split(","))
        elif args.action == "begin":
            result = begin_step(db, args.job, args.step, session_id=args.session)
        elif args.action == "complete":
            result = complete_step(db, args.job, args.step, session_id=args.session,
                                   result_sha256=args.result_sha256 or "")
        elif args.action == "heartbeat":
            result = heartbeat(db, args.job, args.step, session_id=args.session)
        elif args.action == "next":
            result = {"next": next_step(db, args.job, session_id=args.session)}
        elif args.action == "status":
            result = job_status(db, args.job, session_id=args.session)
        else:
            result = request_control(db, args.job, args.action, session_id=args.session)
    except (ValueError, sqlite3.Error) as exc:
        parser.exit(2, "checkpoint failed: " + str(exc) + "\n")
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
