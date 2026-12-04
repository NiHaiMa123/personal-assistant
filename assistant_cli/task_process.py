"""Task-scoped background process-group registry and reaper.

The assistant may start a bounded background process group for one task.  The
launcher exits immediately after registering the PGID; the owner-agent runtime
reaps the whole group when the task ends, is cancelled, or the timeout expires.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import time

MAX_TIMEOUT = 1800
DEFAULT_TIMEOUT = 900


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=3000")
    db.execute("""CREATE TABLE IF NOT EXISTS process_group(
        task_id INTEGER NOT NULL, pgid INTEGER NOT NULL PRIMARY KEY,
        command TEXT NOT NULL, log_path TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL,
        state TEXT NOT NULL, finished INTEGER)""")
    db.commit()
    return db


def register(db, task_id, pgid, command, log_path, timeout=DEFAULT_TIMEOUT, now=None):
    now = int(time.time()) if now is None else int(now)
    task_id = int(task_id)
    timeout = int(timeout)
    if task_id <= 0 or int(pgid) <= 1 or not 1 <= timeout <= MAX_TIMEOUT:
        raise ValueError("invalid process registration")
    command = str(command)[:500]
    log_path = str(log_path)[:500]
    with db:
        db.execute("""INSERT OR REPLACE INTO process_group(
            task_id,pgid,command,log_path,created,expires,state,finished)
            VALUES(?,?,?,?,?,?, 'running',NULL)""",
                   (task_id, int(pgid), command, log_path, now, now + timeout))
    return {"task_id": task_id, "pgid": int(pgid), "expires": now + timeout,
            "log_path": log_path, "command": command}


def group_exists(pgid):
    pgid = int(pgid)
    # killpg(pid,0) also succeeds for unreaped zombies.  Prefer /proc so a
    # terminated launcher zombie does not make a dead group look alive.
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
                tail = stat.rsplit(")", 1)[1].split()
                if int(tail[2]) == pgid and tail[0] != "Z":
                    return True
                if int(tail[2]) == pgid and tail[0] == "Z" and int(tail[1]) == os.getpid():
                    try:
                        os.waitpid(int(entry.name), os.WNOHANG)
                    except (ChildProcessError, OSError):
                        pass
            except (OSError, ValueError, IndexError):
                continue
        return False
    except OSError:
        pass
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_group(pgid, grace=2.0):
    pgid = int(pgid)
    if not group_exists(pgid):
        return "missing"
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return "missing"
    deadline = time.monotonic() + float(grace)
    while time.monotonic() < deadline:
        if not group_exists(pgid):
            return "terminated"
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return "terminated"
    time.sleep(0.05)
    return "killed" if group_exists(pgid) else "terminated"


def reap_row(db, row, reason, now=None):
    now = int(time.time()) if now is None else int(now)
    result = terminate_group(row["pgid"])
    with db:
        db.execute("UPDATE process_group SET state=?,finished=? WHERE pgid=?",
                   (reason, now, row["pgid"]))
    return {"pgid": row["pgid"], "task_id": row["task_id"], "signal_result": result,
            "reason": reason, "log_path": row["log_path"]}


def reap_task(db, task_id, reason="task_end", now=None):
    rows = db.execute("SELECT * FROM process_group WHERE task_id=? AND state='running'",
                      (int(task_id),)).fetchall()
    return [reap_row(db, row, reason, now) for row in rows]


def reap_expired(db, now=None):
    now = int(time.time()) if now is None else int(now)
    rows = db.execute("SELECT * FROM process_group WHERE state='running' AND expires<=?", (now,)).fetchall()
    return [reap_row(db, row, "timeout", now) for row in rows]


def reap_all(db, reason="service_stop", now=None):
    rows = db.execute("SELECT * FROM process_group WHERE state='running'").fetchall()
    return [reap_row(db, row, reason, now) for row in rows]


def active(db, task_id=None):
    if task_id is None:
        rows = db.execute("SELECT * FROM process_group WHERE state='running' ORDER BY pgid").fetchall()
    else:
        rows = db.execute("SELECT * FROM process_group WHERE task_id=? AND state='running' ORDER BY pgid",
                          (int(task_id),)).fetchall()
    return [dict(row) for row in rows]


def launch(db, task_id, command, log_path, timeout=DEFAULT_TIMEOUT):
    if not command:
        raise ValueError("empty background command")
    log = Path(log_path).resolve()
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    devnull = os.open("/dev/null", os.O_RDONLY)
    output = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        pid = os.posix_spawnp(command[0], list(command), os.environ,
                              file_actions=[(os.POSIX_SPAWN_DUP2, devnull, 0),
                                            (os.POSIX_SPAWN_DUP2, output, 1),
                                            (os.POSIX_SPAWN_DUP2, output, 2)],
                              setsid=True)
    finally:
        os.close(output)
        os.close(devnull)
    return register(db, task_id, pid, " ".join(command), str(log), timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register one task-scoped background process group")
    parser.add_argument("--db", default=os.environ.get("PA_TASK_PROCESS_DB",
                                                       "/var/lib/pa-owner-agent/task-processes.sqlite"))
    parser.add_argument("--task", type=int, required=True)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--log", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing command")
    Path(args.db).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(connect(args.db)) as db:
        result = launch(db, args.task, command, args.log, args.timeout)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
