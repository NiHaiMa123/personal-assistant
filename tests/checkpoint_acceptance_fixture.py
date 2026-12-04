"""Strictly isolated, zero-side-effect acceptance fixture for checkpointed background orders."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch

from assistant_cli import goal_checkpoint, project_control, project_requests, qq_chat
from deploy import project_goal_watch

STEPS = ["step-1-prepare", "step-2-verify", "step-3-finalize"]
OWNER_SESSION = "a" * 64
GOAL_SESSION = "isolated-goal-acceptance-1"
CHECKPOINT_CODE = "/opt/pa-goal-checkpoint/isolated-fixture-v1"


def _publish_snapshot(root, checkpoint_db, job_id, *, observed):
    with closing(goal_checkpoint.connect_readonly(checkpoint_db)) as db:
        identity = goal_checkpoint.identity_binding(db, job_id, session_id=GOAL_SESSION)
        state = goal_checkpoint.job_status(db, job_id, session_id=GOAL_SESSION, now=observed)["state"]
    payload = {
        "observed": observed,
        "state": "running",
        "checkpoint_state": state,
        "checkpoint_job": dict(identity, state=state),
    }
    (Path(root) / "status.json").write_text(json.dumps(payload), encoding="utf-8")


def run_isolated_acceptance():
    """Verify one test work order pauses at a step boundary and resumes without re-running step 1."""
    with TemporaryDirectory(prefix="pa-isolated-checkpoint-") as tmp:
        root = Path(tmp)
        runtime_dir = root / "runtime"
        runtime_dir.mkdir(mode=0o700)
        checkpoint_db = root / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox_db = root / "qq-inbox" / "requests.sqlite"
        inbox_db.parent.mkdir(parents=True, exist_ok=True)
        public_db = root / "public.sqlite"

        test_job_id = project_requests.submit_checkpoint_order(
            inbox_db, checkpoint_db, OWNER_SESSION, GOAL_SESSION,
            "isolated synthetic acceptance order", "run three synthetic steps", STEPS,
            checkpoint_code=CHECKPOINT_CODE,
        )
        # Seed a separate isolated order in the same queue to prove strict per-order isolation.
        unrelated_id = project_requests.submit(inbox_db, "b" * 64, "unrelated", "isolated unrelated order")

        step_runs = {step: 0 for step in STEPS}
        entered_step1 = threading.Event()
        release_step1 = threading.Event()
        qq_replies = {}
        now = int(time.time())

        env = {"PA_PROJECT_GOAL_DIR": str(runtime_dir), "PA_GOAL_INBOX": str(inbox_db)}
        with patch.dict(os.environ, env):
            chat = qq_chat.Conversation("/unused", public_db)
            chat.agent_socket = None

            selected1 = project_goal_watch.select_dispatch_order(inbox_db, checkpoint_db, GOAL_SESSION, now=now)
            assert selected1 and selected1.ident == test_job_id and selected1.checkpointed
            claimed1 = project_requests.take_request(inbox_db, test_job_id, checkpoint_path=checkpoint_db, now=now)
            assert not claimed1["checkpoint_resumed"]

            def worker_round_1():
                with closing(goal_checkpoint.connect(checkpoint_db)) as cdb:
                    b1 = goal_checkpoint.begin_step(cdb, test_job_id, "step-1-prepare", session_id=GOAL_SESSION, now=now)
                    assert b1["status"] == "started"
                    step_runs["step-1-prepare"] += 1
                    entered_step1.set()
                    assert release_step1.wait(timeout=5)
                    digest = hashlib.sha256(b"step-1-prepare").hexdigest()
                    c1 = goal_checkpoint.complete_step(
                        cdb, test_job_id, "step-1-prepare", session_id=GOAL_SESSION, result_sha256=digest, now=now + 1
                    )
                    assert c1["job_state"] == "paused"
                    b2 = goal_checkpoint.begin_step(cdb, test_job_id, "step-2-verify", session_id=GOAL_SESSION, now=now + 1)
                    assert b2["status"] == "paused"
                project_requests.checkpoint_pause(
                    inbox_db, test_job_id, "paused at boundary after step-1-prepare", checkpoint_path=checkpoint_db
                )

            t1 = threading.Thread(target=worker_round_1)
            t1.start()
            try:
                assert entered_step1.wait(timeout=5)

                _publish_snapshot(runtime_dir, checkpoint_db, test_job_id, observed=now)
                qq_replies["status_running"] = chat.reply(OWNER_SESSION, "后台任务状态", message_id="acc-s1")
                assert qq_replies["status_running"] == "后台检查点工单正在运行。"

                qq_replies["pause_request"] = chat.reply(OWNER_SESSION, "暂停后台任务", message_id="acc-p1")
                assert "暂停请求已写入" in qq_replies["pause_request"]

                pause_res = project_goal_watch.process_checkpoint_controls(
                    runtime_dir, GOAL_SESSION, int(time.time()), project_root=root
                )
                assert pause_res and pause_res[0]["job_state"] == "waiting_to_pause"
                _publish_snapshot(runtime_dir, checkpoint_db, test_job_id, observed=int(time.time()))
                qq_replies["status_waiting"] = chat.reply(OWNER_SESSION, "后台任务状态", message_id="acc-s2")
                assert qq_replies["status_waiting"] == "后台任务正在收尾当前步骤，结束后暂停。"
            finally:
                release_step1.set()
                t1.join(timeout=5)

            _publish_snapshot(runtime_dir, checkpoint_db, test_job_id, observed=int(time.time()))
            qq_replies["status_paused"] = chat.reply(OWNER_SESSION, "后台任务状态", message_id="acc-s3")
            assert qq_replies["status_paused"] == "后台任务已停在检查点。"

            # Suppressed dispatch while paused at checkpoint.
            assert project_goal_watch.checkpoint_suppressed(root, GOAL_SESSION) is True
            paused_claim_rejected = False
            try:
                project_requests.take_request(inbox_db, test_job_id, checkpoint_path=checkpoint_db, now=int(time.time()))
            except ValueError:
                paused_claim_rejected = True
            assert paused_claim_rejected is True

            qq_replies["resume_request"] = chat.reply(OWNER_SESSION, "继续后台任务", message_id="acc-r1")
            assert "继续请求已写入" in qq_replies["resume_request"]
            qq_replies["resume_duplicate"] = chat.reply(OWNER_SESSION, "继续后台任务", message_id="acc-r1")
            assert "没有再次" in qq_replies["resume_duplicate"]

            resume_res = project_goal_watch.process_checkpoint_controls(runtime_dir, GOAL_SESSION, int(time.time()), project_root=root)
            assert resume_res and resume_res[0]["job_state"] == "running"

            # Re-claim same test work order and verify step 1 is skipped (runs stay == 1).
            selected2 = project_goal_watch.select_dispatch_order(inbox_db, checkpoint_db, GOAL_SESSION, now=now + 4)
            assert selected2 and selected2.ident == test_job_id and selected2.checkpointed
            claimed2 = project_requests.take_request(inbox_db, test_job_id, checkpoint_path=checkpoint_db, now=now + 4)
            assert claimed2["checkpoint_resumed"] is True

            with closing(goal_checkpoint.connect(checkpoint_db)) as cdb:
                for idx, step_id in enumerate(STEPS):
                    res = goal_checkpoint.begin_step(cdb, test_job_id, step_id, session_id=GOAL_SESSION, now=now + 5 + idx)
                    if res["status"] == "skipped_checkpointed":
                        continue
                    assert res["status"] == "started"
                    step_runs[step_id] += 1
                    digest = hashlib.sha256(step_id.encode()).hexdigest()
                    goal_checkpoint.complete_step(
                        cdb, test_job_id, step_id, session_id=GOAL_SESSION, result_sha256=digest, now=now + 5 + idx
                    )
                final_state = goal_checkpoint.job_status(cdb, test_job_id, session_id=GOAL_SESSION, now=now + 9)["state"]
            assert final_state == "done"

            with closing(project_requests.connect(inbox_db)) as qdb:
                qdb.execute("UPDATE owner_request SET state='done', result='isolated done' WHERE id=?", (test_job_id,))
                qdb.commit()
                rows = {r["id"]: r["state"] for r in qdb.execute("SELECT id,state FROM owner_request").fetchall()}

        assert rows[test_job_id] == "done"
        assert rows[unrelated_id] == "queued"
        assert step_runs == {"step-1-prepare": 1, "step-2-verify": 1, "step-3-finalize": 1}
        return {
            "status": "passed",
            "same_job_id": test_job_id,
            "unrelated_order_id": unrelated_id,
            "unrelated_order_state": rows[unrelated_id],
            "step_runs": step_runs,
            "qq_replies": qq_replies,
        }


if __name__ == "__main__":
    print(json.dumps(run_isolated_acceptance(), ensure_ascii=False, indent=2))
