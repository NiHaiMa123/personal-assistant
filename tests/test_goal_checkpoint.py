import json
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from assistant_cli import project_control, project_requests
from assistant_cli.goal_checkpoint import (
    begin_step, complete_step, connect, identity_binding, job_status, next_step, register_job, request_control,
)
from deploy.project_goal_watch import checkpoint_suppressed, process_checkpoint_controls, select_dispatch_id, dispatch_instruction, checkpoint_state, checkpoint_snapshot

SESSION = "session-exact-1"
OWNER = "o" * 64
DIGEST = "0" * 64
CHECKPOINT_CODE = "/opt/pa-goal-checkpoint/test-v1"


def checkpoint_db(root):
    return Path(root) / "checkpoint-state" / "goal-checkpoint.sqlite"


def publish_checkpoint_status(root, db_path, job_id="job-1", session=SESSION, observed=20):
    """Synthetic watcher snapshot: structured local state, not terminal text."""
    db = connect(db_path)
    try:
        identity = identity_binding(db, job_id, session_id=session)
        state = job_status(db, job_id, session_id=session, now=observed)["state"]
    finally:
        db.close()
    payload = {"observed": observed, "state": "running", "checkpoint_state": state,
               "checkpoint_job": dict(identity, state=state)}
    (Path(root) / "status.json").write_text(json.dumps(payload), encoding="utf-8")


class GoalCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = connect(self.root / "checkpoint-state" / "goal-checkpoint.sqlite")
        self.addCleanup(self.db.close)
        register_job(self.db, "job-1", SESSION, ["step-a", "step-b"], now=10)

    def control(self, action, sequence, now=20, token=None):
        return request_control(
            self.db, "job-1", action, session_id=SESSION, token=token, sequence=sequence, now=now
        )

    def test_cooperative_pause_waits_for_step_then_resume_skips_completed(self):
        self.assertEqual(begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=20)["status"], "started")
        pause = self.control("pause", 100, 30)
        self.assertEqual((pause["status"], pause["state"]), ("accepted", "waiting_to_pause"))
        self.assertIn("等待", pause["detail"])
        done = complete_step(self.db, "job-1", "step-a", session_id=SESSION, result_sha256=DIGEST, now=40)
        self.assertEqual(done["job_state"], "paused")
        self.assertEqual(begin_step(self.db, "job-1", "step-b", session_id=SESSION, now=50)["status"], "paused")
        resume = self.control("resume", 200, 60)
        self.assertEqual((resume["status"], resume["state"]), ("accepted", "running"))
        self.assertEqual(
            begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=70)["status"],
            "skipped_checkpointed",
        )
        self.assertEqual(next_step(self.db, "job-1", session_id=SESSION), "step-b")
        self.assertEqual(begin_step(self.db, "job-1", "step-b", session_id=SESSION, now=80)["status"], "started")

    def test_duplicate_newer_resume_and_out_of_order_pause_are_deterministic(self):
        begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=20)
        self.control("pause", 100, 30, token="a" * 16)
        duplicate = request_control(
            self.db, "job-1", "pause", session_id=SESSION, token="a" * 16, sequence=100, now=31
        )
        self.assertEqual(duplicate["status"], "duplicate")
        resume = self.control("resume", 200, 32)
        self.assertEqual((resume["status"], resume["state"]), ("accepted", "running"))
        old = self.control("pause", 50, 33)
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=33)["state"], "running")

    def test_stale_active_step_is_unknown_and_never_blindly_retried(self):
        begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=100)
        pause = self.control("pause", 100, 110)
        self.assertEqual(pause["state"], "waiting_to_pause")
        # Simulate watcher/worker restart after the indivisible step stopped heartbeating.
        resume = self.control("resume", 200, 100 + 121)
        self.assertEqual(resume["status"], "rejected")
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION)["state"], "unknown_step")
        retry = begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=300)
        self.assertEqual(retry["status"], "ambiguous_active")

    def test_deterministic_concurrent_pause_resume_race_uses_request_order(self):
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(action, sequence):
            db = connect(self.root / "checkpoint-state" / "goal-checkpoint.sqlite")
            barrier.wait()
            outcomes[action] = request_control(
                db, "job-1", action, session_id=SESSION, sequence=sequence, now=30
            )
            db.close()

        threads = [
            threading.Thread(target=worker, args=("pause", 100)),
            threading.Thread(target=worker, args=("resume", 200)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION)["state"], "running")
        self.assertTrue({item["status"] for item in outcomes.values()} <= {"accepted", "superseded", "already"})

    def test_cli_entry_points_for_checkpoint_and_checkpoint_pause_order(self):
        db = self.root / "checkpoint-state" / "goal-checkpoint.sqlite"
        job = "c" * 32
        base = [sys.executable, "-B", "-m", "assistant_cli.goal_checkpoint", "--db", str(db),
                "--job", job, "--session", SESSION]

        def run(*extra):
            return subprocess.run(base + list(extra), text=True, capture_output=True, check=True)

        registered = json.loads(run("--steps", "step-a,step-b", "--action", "register").stdout)
        self.assertEqual(registered["status"], "registered")
        self.assertEqual(json.loads(run("--step", "step-a", "--action", "begin").stdout)["status"], "started")
        completed = json.loads(run("--step", "step-a", "--action", "complete", "--result-sha256", DIGEST).stdout)
        self.assertEqual(completed["job_state"], "running")

        inbox = self.root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        checkpoint = connect(db)
        identity = identity_binding(checkpoint, job, session_id=SESSION)
        with project_requests.connect(inbox) as queue:
            queue.execute("INSERT INTO owner_request VALUES(?,?,?,?, 'claimed', NULL, 1)", (job, SESSION, "o", "t"))
            queue.execute("INSERT INTO checkpoint_order_identity VALUES(?,?,?,?,?,?)",
                          (job, job, identity["namespace"], identity["session_id"], identity["spec_sha256"], identity["created"]))
        # checkpoint-pause is a hold receipt, not a way to invent a stale pause.
        paused = request_control(checkpoint, job, "pause", session_id=SESSION, sequence=100, now=20)
        self.assertEqual(paused["state"], "paused")
        checkpoint.close()
        missing_proof = subprocess.run(
            [sys.executable, "-B", "-m", "assistant_cli.project_requests", "--db", str(inbox), "checkpoint-pause", job],
            input="paused at checkpoint", text=True, capture_output=True,
        )
        self.assertNotEqual(missing_proof.returncode, 0)
        done = subprocess.run(
            [sys.executable, "-B", "-m", "assistant_cli.project_requests", "--db", str(inbox),
             "--checkpoint-db", str(db), "checkpoint-pause", job],
            input="paused at checkpoint", text=True, capture_output=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        with project_requests.connect(inbox) as queue:
            state = queue.execute("SELECT state FROM owner_request WHERE id=?", (job,)).fetchone()["state"]
        self.assertEqual(state, "checkpoint_paused")

        submitted = subprocess.run(
            [sys.executable, "-B", "-m", "assistant_cli.project_requests", "--db", str(inbox),
             "--checkpoint-db", str(db), "--checkpoint-code", CHECKPOINT_CODE,
             "--owner-session", OWNER, "--goal-session", SESSION, "--original", "private original",
             "--task", "synthetic work", "--steps", "step-one", "submit-checkpoint"],
            text=True, capture_output=True,
        )
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        task = project_requests.recent(inbox, OWNER)[0]["task"]
        self.assertIn("quiet-checkpoint-protocol", task)
        self.assertIn("checkpoint_launcher.py", task)
        self.assertNotIn("python3 -m assistant_cli.goal_checkpoint", task)

    def test_complete_pause_commit_race_always_finishes_paused_not_running(self):
        now = int(time.time())
        begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=now)
        barrier = threading.Barrier(2)
        errors = []

        def pauser():
            try:
                db = connect(self.root / "checkpoint-state" / "goal-checkpoint.sqlite")
                barrier.wait()
                request_control(db, "job-1", "pause", session_id=SESSION, sequence=100, now=now + 1)
                db.close()
            except Exception as exc:
                errors.append(exc)

        def completer():
            try:
                db = connect(self.root / "checkpoint-state" / "goal-checkpoint.sqlite")
                barrier.wait()
                complete_step(db, "job-1", "step-a", session_id=SESSION, result_sha256=DIGEST, now=now + 1)
                db.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=pauser), threading.Thread(target=completer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=now + 2)["state"], "paused")
        self.assertEqual(begin_step(self.db, "job-1", "step-b", session_id=SESSION, now=now + 3)["status"], "paused")

    def test_identity_and_immutable_job_are_enforced(self):
        with self.assertRaises(ValueError):
            register_job(self.db, "job-1", "other-session", ["step-a"], now=20)
        with self.assertRaises(ValueError):
            register_job(self.db, "job-safe", "bad session\nnewline", ["step-a"], now=20)
        with self.assertRaises(ValueError):
            job_status(self.db, "job-1", session_id="wrong")
        with self.assertRaises(ValueError):
            begin_step(self.db, "job-1", "step-x", session_id=SESSION, now=20)

    def test_watcher_inbox_race_restart_and_no_terminal_input(self):
        publish_checkpoint_status(self.root, checkpoint_db(self.root), observed=20)
        first = project_control.request("pause", self.root, now=20)
        second = project_control.request("resume", self.root, now=20)
        self.assertEqual((first["status"], second["status"]), ("accepted", "accepted"))
        results = process_checkpoint_controls(self.root, SESSION, 21)
        self.assertEqual([item["action"] for item in results], ["pause", "resume"])
        self.assertEqual([item["status"] for item in results], ["accepted", "accepted"])
        self.assertFalse(project_control.pending_requests(self.root, 21))
        processed = project_control.processed_results(self.root, 21)
        self.assertEqual([item["action"] for item in processed], ["pause", "resume"])
        self.assertFalse(checkpoint_suppressed(self.root, SESSION))
        # Restart recovery uses only durable SQLite state.
        self.db.close()
        self.db = connect(self.root / "checkpoint-state" / "goal-checkpoint.sqlite")
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION)["state"], "running")

    def test_checkpoint_order_same_id_is_claimable_after_resume_without_queue_rewrite(self):
        isolated = TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        self.root = Path(isolated.name)
        inbox = self.root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        cp = checkpoint_db(self.root)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "owner original", "do deploy", ["step-a", "step-b"], checkpoint_code=CHECKPOINT_CODE
        )
        self.assertEqual(len(ident), 32)
        task = project_requests.recent(inbox, OWNER)[0]["task"]
        self.assertIn("quiet-checkpoint-protocol", task)
        self.assertIn("allowed_steps=step-a,step-b", task)
        self.assertIn("checkpoint_launcher.py", task)
        self.assertNotIn(SESSION, task)
        claimed = project_requests.take_request(inbox, ident, checkpoint_path=cp, now=20)
        self.assertFalse(claimed["checkpoint_resumed"])
        publish_checkpoint_status(self.root, cp, job_id=ident, observed=20)
        project_control.request("pause", self.root, now=20)
        results = process_checkpoint_controls(self.root, SESSION, 21)
        self.assertEqual(results[0]["status"], "accepted")
        self.assertTrue(checkpoint_suppressed(self.root, SESSION))
        checkpoint = connect(cp)
        self.assertEqual(begin_step(checkpoint, ident, "step-a", session_id=SESSION, now=22)["status"], "paused")
        project_requests.checkpoint_pause(inbox, ident, "paused before step-a", checkpoint_path=cp, now=22)
        publish_checkpoint_status(self.root, cp, job_id=ident, observed=30)
        project_control.request("resume", self.root, now=30)
        results = process_checkpoint_controls(self.root, SESSION, 31)
        self.assertEqual(results[0]["status"], "accepted")
        self.assertNotIn("requeued", results[0])
        with project_requests.connect(inbox) as queue:
            row = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()
        self.assertEqual(row["state"], "checkpoint_paused")
        self.assertEqual(select_dispatch_id(inbox, cp, SESSION, now=31), ident)
        resumed = project_requests.take_request(inbox, ident, checkpoint_path=cp, now=31)
        self.assertTrue(resumed["checkpoint_resumed"])
        with project_requests.connect(inbox) as queue:
            state = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()["state"]
        self.assertEqual(state, "claimed")
        self.assertFalse(checkpoint_suppressed(self.root, SESSION))
        checkpoint.close()

    def test_split_runtime_and_project_roots_and_paused_optin_does_not_block_ordinary_order(self):
        runtime_tmp = TemporaryDirectory()
        project_tmp = TemporaryDirectory()
        self.addCleanup(runtime_tmp.cleanup)
        self.addCleanup(project_tmp.cleanup)
        runtime = Path(runtime_tmp.name)
        project = Path(project_tmp.name)
        inbox = project / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        ident = project_requests.submit_checkpoint_order(
            inbox, project / "checkpoint-state" / "goal-checkpoint.sqlite", OWNER, SESSION, "owner original", "checkpointed", ["step-a"], checkpoint_code=CHECKPOINT_CODE
        )
        ordinary = project_requests.submit(inbox, SESSION, "ordinary original", "ordinary task")
        # Pausing the opt-in order suppresses that row but leaves the ordinary queued order eligible.
        publish_checkpoint_status(runtime, project / "checkpoint-state" / "goal-checkpoint.sqlite", job_id=ident, observed=20)
        project_control.request("pause", runtime, now=20)
        result = process_checkpoint_controls(runtime, SESSION, 21, project_root=project)[0]
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(select_dispatch_id(inbox, project / "checkpoint-state" / "goal-checkpoint.sqlite", SESSION), ordinary)
        # If the ordinary row is removed, the paused opt-in row is not dispatched.
        with project_requests.connect(inbox) as queue:
            queue.execute("UPDATE owner_request SET state='done' WHERE id=?", (ordinary,))
        self.assertIsNone(select_dispatch_id(inbox, project / "checkpoint-state" / "goal-checkpoint.sqlite", SESSION))

    def test_claimed_control_survives_watcher_restart_without_repeating_effect(self):
        publish_checkpoint_status(self.root, checkpoint_db(self.root), observed=20)
        project_control.request("pause", self.root, now=20)
        request_path = next((self.root / "control-inbox").glob("*.json"))
        claim = project_control.claim_request(request_path, self.root)
        self.assertIsNotNone(claim)
        # Simulate watcher termination after the atomic claim but before a processed result.
        results = process_checkpoint_controls(self.root, SESSION, 21)
        self.assertEqual(len(results), 1)
        self.assertIn(results[0]["status"], ("accepted", "duplicate"))
        self.assertFalse(list((self.root / "control-processing").glob("*.json")))
        self.assertEqual(len(project_control.processed_results(self.root, 21)), 1)
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=22)["state"], "paused")


    def test_dispatch_instruction_is_checkpoint_aware_and_never_terminal_control(self):
        ident = "d" * 32
        inbox = self.root / "qq-inbox" / "requests.sqlite"
        cp = checkpoint_db(self.root)
        ordinary = dispatch_instruction(ident, False)
        checkpointed = dispatch_instruction(ident, True, checkpoint_code=CHECKPOINT_CODE, inbox=inbox, checkpoint_db=cp)
        self.assertIn("finish " + ident, ordinary)
        self.assertNotIn("checkpoint-pause", ordinary)
        self.assertIn("checkpoint_launcher.py", checkpointed)
        self.assertIn(" -I -B ", checkpointed)
        self.assertIn(" take " + ident + "\n", checkpointed)
        self.assertIn("quiet checkpoint instructions", checkpointed)
        self.assertNotIn("python3 -m assistant_cli.project_requests take " + ident, checkpointed)
        for text in (ordinary, checkpointed):
            self.assertNotIn("Ctrl+C", text)
            self.assertNotIn("SIGSTOP", text)
            self.assertNotIn("/goal resume", text)


    def test_watcher_status_reports_waiting_to_pause_every_tick(self):
        now = int(time.time())
        begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=now)
        request_control(self.db, "job-1", "pause", session_id=SESSION, sequence=100, now=now + 1)
        self.assertEqual(checkpoint_state(self.root, SESSION), "waiting_to_pause")


    def test_recovered_duplicate_resume_keeps_same_row_and_active_job_is_not_redispatched(self):
        isolated = TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        root = Path(isolated.name)
        inbox = root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        cp = checkpoint_db(root)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "owner original", "checkpointed", ["step-a", "step-b"], checkpoint_code=CHECKPOINT_CODE
        )
        project_requests.take_request(inbox, ident, checkpoint_path=cp, now=19)
        checkpoint = connect(cp)
        request_control(checkpoint, ident, "pause", session_id=SESSION, sequence=100, now=20)
        project_requests.checkpoint_pause(inbox, ident, "paused before step-a", checkpoint_path=cp, now=20)

        # Simulate a crash after the checkpoint resume commit but before the control result.
        publish_checkpoint_status(root, cp, job_id=ident, observed=30)
        project_control.request("resume", root, now=30)
        request_path = next((root / "control-inbox").glob("*.json"))
        control = json.loads(request_path.read_text())
        claim = project_control.claim_request(request_path, root)
        self.assertIsNotNone(claim)
        first = request_control(
            checkpoint, ident, "resume", session_id=SESSION, token=control["token"],
            sequence=control["sequence"], now=31,
        )
        self.assertEqual(first["status"], "accepted")
        recovered = process_checkpoint_controls(root, SESSION, 32, project_root=root)
        self.assertEqual(recovered[0]["status"], "duplicate")
        self.assertNotIn("requeued", recovered[0])
        with project_requests.connect(inbox) as queue:
            state = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()["state"]
        self.assertEqual(state, "checkpoint_paused")
        self.assertEqual(select_dispatch_id(inbox, cp, SESSION, now=32), ident)
        resumed = project_requests.take_request(inbox, ident, checkpoint_path=cp, now=32)
        self.assertTrue(resumed["checkpoint_resumed"])

        # A fresh active step must not be dispatched as a second concurrent attempt.
        now = int(time.time())
        self.assertEqual(begin_step(checkpoint, ident, "step-a", session_id=SESSION, now=now)["status"], "started")
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION, now=now))
        self.assertFalse(checkpoint_suppressed(root, SESSION))
        checkpoint.close()

    def test_readonly_watcher_selects_same_checkpoint_paused_row_only_when_unpaused(self):
        isolated = TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        root = Path(isolated.name)
        inbox = root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        cp = checkpoint_db(root)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "owner original", "checkpointed", ["step-a"], checkpoint_code=CHECKPOINT_CODE
        )
        project_requests.take_request(inbox, ident, checkpoint_path=cp, now=20)
        checkpoint = connect(cp)
        request_control(checkpoint, ident, "pause", session_id=SESSION, sequence=100, now=21)
        project_requests.checkpoint_pause(inbox, ident, "paused", checkpoint_path=cp, now=21)
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION, now=21))
        request_control(checkpoint, ident, "resume", session_id=SESSION, sequence=200, now=22)
        checkpoint.close()
        inbox.chmod(0o444)
        try:
            self.assertEqual(select_dispatch_id(inbox, cp, SESSION, now=22), ident)
            with project_requests.connect(inbox) as queue:
                state = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()["state"]
            self.assertEqual(state, "checkpoint_paused")
        finally:
            inbox.chmod(0o600)

    def test_old_control_schema_backfills_session_and_still_rejects_conflicting_reuse(self):
        path = self.root / "legacy-checkpoint.sqlite"
        raw = sqlite3.connect(path)
        raw.executescript("""
        CREATE TABLE checkpoint_job(
            job_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
            state TEXT NOT NULL, desired_pause INTEGER NOT NULL DEFAULT 0,
            active_step TEXT, heartbeat INTEGER, created INTEGER NOT NULL, updated INTEGER NOT NULL);
        CREATE TABLE checkpoint_control(
            token TEXT PRIMARY KEY, job_id TEXT NOT NULL, action TEXT NOT NULL,
            sequence INTEGER NOT NULL, requested INTEGER NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL, processed INTEGER NOT NULL);
        """)
        raw.execute("INSERT INTO checkpoint_job VALUES(?,?,?,?,0,NULL,NULL,?,?)",
                    ("job-legacy", SESSION, "e" * 64, "paused", 10, 20))
        raw.execute("INSERT INTO checkpoint_control VALUES(?,?,?,?,?,?,?,?)",
                    ("c" * 16, "job-legacy", "pause", 100, 20, "accepted", "paused", 20))
        raw.commit()
        raw.close()
        migrated = connect(path)
        duplicate = request_control(migrated, "job-legacy", "pause", session_id=SESSION,
                                    token="c" * 16, sequence=100, now=30)
        self.assertEqual(duplicate["status"], "duplicate")
        with self.assertRaises(ValueError):
            request_control(migrated, "job-legacy", "resume", session_id=SESSION,
                            token="c" * 16, sequence=100, now=31)
        migrated.close()



    def test_checkpoint_state_directory_and_database_are_private(self):
        path = checkpoint_db(self.root)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_watcher_published_snapshot_can_bind_real_control_request(self):
        snapshot, state = checkpoint_snapshot(self.root, SESSION, now=20)
        self.assertEqual(state, "running")
        self.assertIsNotNone(snapshot)
        (self.root / "status.json").write_text(json.dumps(
            {"observed": 20, "state": "running", "checkpoint_state": state, "checkpoint_job": snapshot}), encoding="utf-8")
        made = project_control.request("pause", self.root, now=20)
        self.assertEqual(made["status"], "accepted")
        control = json.loads(next((self.root / "control-inbox").glob("*.json")).read_text())
        self.assertEqual(control["binding"]["job_id"], "job-1")
        self.assertEqual(control["binding"]["session_id"], SESSION)
        self.assertNotIn(SESSION, json.dumps(made, ensure_ascii=False))

    def test_delayed_pause_bound_to_finished_job_cannot_pause_next_job(self):
        begin_step(self.db, "job-1", "step-a", session_id=SESSION, now=19)
        publish_checkpoint_status(self.root, checkpoint_db(self.root), observed=20)
        made = project_control.request("pause", self.root, now=20)
        self.assertEqual(made["status"], "accepted")
        # The originally observed job finishes before the watcher consumes the request.
        with self.db:
            self.db.execute("""UPDATE checkpoint_job SET state='done',active_step=NULL,heartbeat=NULL,updated=21
                WHERE job_id='job-1'""")
        register_job(self.db, "job-2", SESSION, ["step-c"], now=22)

        results = process_checkpoint_controls(self.root, SESSION, 25)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["job_id"], "job-1")
        self.assertEqual(results[0]["status"], "rejected")
        self.assertIn("已经完成", results[0]["detail"])
        completed_resume = request_control(self.db, "job-1", "resume", session_id=SESSION, sequence=time.time_ns(), now=26)
        self.assertEqual(completed_resume["status"], "rejected")
        replacement = job_status(self.db, "job-2", session_id=SESSION, now=26)
        self.assertEqual(replacement["state"], "running")
        self.assertFalse(replacement["pause_requested"])
        visible = json.dumps(results[0], ensure_ascii=False) + project_control.describe(project_control.status(self.root, now=26))
        self.assertNotIn(SESSION, visible)

    def test_legacy_unbound_control_is_quarantined_and_never_redirected(self):
        with self.db:
            self.db.execute("UPDATE checkpoint_job SET state='done',updated=21 WHERE job_id='job-1'")
        register_job(self.db, "job-2", SESSION, ["step-c"], now=22)
        inbox = self.root / "control-inbox"
        inbox.mkdir()
        sequence = 1000000000000000
        token = "0" * 16
        legacy = {"action": "pause", "token": token, "requested": 20, "sequence": sequence}
        (inbox / f"{sequence}-{token}.json").write_text(json.dumps(legacy), encoding="utf-8")

        results = process_checkpoint_controls(self.root, SESSION, 25)
        self.assertEqual(results, [])
        self.assertFalse((inbox / f"{sequence}-{token}.json").exists())
        self.assertEqual(len(list((self.root / "control-invalid").iterdir())), 1)
        self.assertEqual(job_status(self.db, "job-2", session_id=SESSION, now=26)["state"], "running")

    def test_control_token_cannot_be_reused_for_different_job_action_or_sequence(self):
        first = self.control("pause", 100, 30, token="b" * 16)
        self.assertEqual(first["status"], "accepted")
        register_job(self.db, "job-2", SESSION, ["step-c"], now=31)
        attempts = [
            ("job-1", "resume", 200),
            ("job-1", "pause", 101),
            ("job-2", "pause", 100),
        ]
        for job_id, action, sequence in attempts:
            with self.assertRaises(ValueError):
                request_control(self.db, job_id, action, session_id=SESSION,
                                token="b" * 16, sequence=sequence, now=32)
        exact_duplicate = request_control(self.db, "job-1", "pause", session_id=SESSION,
                                          token="b" * 16, sequence=100, now=33)
        self.assertEqual(exact_duplicate["status"], "duplicate")
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=34)["state"], "paused")
        self.assertEqual(job_status(self.db, "job-2", session_id=SESSION, now=34)["state"], "running")

    def test_duplicate_old_resume_after_newer_pause_does_not_enable_claim(self):
        isolated = TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        root = Path(isolated.name)
        inbox = root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        cp = checkpoint_db(root)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "owner original", "checkpointed", ["step-a"], checkpoint_code=CHECKPOINT_CODE
        )
        checkpoint = connect(cp)
        project_requests.take_request(inbox, ident, checkpoint_path=cp, now=19)
        request_control(checkpoint, ident, "pause", session_id=SESSION, sequence=100, now=20)
        project_requests.checkpoint_pause(inbox, ident, "paused before step-a", checkpoint_path=cp, now=20)
        publish_checkpoint_status(root, cp, job_id=ident, observed=30)
        project_control.request("resume", root, now=30)
        request_path = next((root / "control-inbox").glob("*.json"))
        control = json.loads(request_path.read_text())
        filename = request_path.name
        claim = project_control.claim_request(request_path, root)
        self.assertIsNotNone(claim)
        first = request_control(checkpoint, ident, "resume", session_id=SESSION,
                                token=control["token"], sequence=control["sequence"], now=31)
        self.assertEqual(first["status"], "accepted")
        recovered = process_checkpoint_controls(root, SESSION, 32, project_root=root)
        self.assertEqual(recovered[0]["status"], "duplicate")
        self.assertNotIn("requeued", recovered[0])

        # The worker is held again through a newer pause. Replaying the older
        # duplicate resume must not make the same row selectable or claimable.
        newer = request_control(checkpoint, ident, "pause", session_id=SESSION, sequence=control["sequence"] + 1, now=40)
        self.assertEqual(newer["status"], "accepted")
        processing = root / "control-processing"
        processing.mkdir(exist_ok=True)
        (processing / filename).write_text(json.dumps(control), encoding="utf-8")
        replayed = process_checkpoint_controls(root, SESSION, 45, project_root=root)
        self.assertEqual(replayed[0]["status"], "duplicate")
        self.assertNotIn("requeued", replayed[0])
        self.assertIn("未恢复认领", replayed[0]["detail"])
        with project_requests.connect(inbox) as queue:
            state = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()["state"]
        self.assertEqual(state, "checkpoint_paused")
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION, now=46))
        with self.assertRaises(ValueError):
            project_requests.take_request(inbox, ident, checkpoint_path=cp, now=46)
        with project_requests.connect(inbox) as queue:
            state = queue.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()["state"]
        self.assertEqual(state, "checkpoint_paused")
        self.assertEqual(job_status(checkpoint, ident, session_id=SESSION, now=46)["state"], "paused")
        checkpoint.close()

    def test_changed_or_corrupt_binding_is_rejected_without_touching_job(self):
        publish_checkpoint_status(self.root, checkpoint_db(self.root), observed=20)
        self.assertEqual(project_control.request("pause", self.root, now=20)["status"], "accepted")
        with self.db:
            self.db.execute("UPDATE checkpoint_job SET spec_sha256=? WHERE job_id='job-1'", ("f" * 64,))
        results = process_checkpoint_controls(self.root, SESSION, 21)
        self.assertEqual(results[0]["status"], "rejected")
        self.assertIn("身份", results[0]["detail"])
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=22)["state"], "running")


    def test_second_unfinished_job_before_processing_is_ambiguous_and_rejected(self):
        publish_checkpoint_status(self.root, checkpoint_db(self.root), observed=20)
        self.assertEqual(project_control.request("pause", self.root, now=20)["status"], "accepted")
        register_job(self.db, "job-2", SESSION, ["step-c"], now=21)
        results = process_checkpoint_controls(self.root, SESSION, 22)
        self.assertEqual(results[0]["status"], "rejected")
        self.assertIn("歧义", results[0]["detail"])
        self.assertEqual(job_status(self.db, "job-1", session_id=SESSION, now=23)["state"], "running")
        self.assertEqual(job_status(self.db, "job-2", session_id=SESSION, now=23)["state"], "running")


    def test_ordinary_uninstrumented_order_dispatches_without_checkpoint_database(self):
        isolated = TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        root = Path(isolated.name)
        inbox = root / "qq-inbox" / "requests.sqlite"
        inbox.parent.mkdir()
        ordinary = project_requests.submit(inbox, SESSION, "ordinary original", "ordinary task")
        missing = root / "checkpoint-state" / "goal-checkpoint.sqlite"
        self.assertEqual(select_dispatch_id(inbox, missing, SESSION), ordinary)
        self.assertFalse(checkpoint_suppressed(root, SESSION))


    def test_systemd_checkpoint_state_and_code_paths_are_minimally_scoped(self):
        unit = (Path(__file__).resolve().parents[1] / "deploy/systemd/pa-project-goal.service.in").read_text()
        self.assertIn("Environment=PA_GOAL_CHECKPOINT=@ROOT@/checkpoint-state/goal-checkpoint.sqlite", unit)
        self.assertIn("ReadWritePaths=@ROOT@/checkpoint-state", unit)
        self.assertNotIn("ReadWritePaths=@ROOT@\n", unit)
        self.assertIn("PYTHONPATH=/usr/local/lib/pa-project-goal/pythonlib", unit)
        self.assertIn("RuntimeDirectoryPreserve=restart", unit)
        dropin = (Path(__file__).resolve().parents[1] /
                  "deploy/systemd/pa-project-goal.service.d/checkpoint-watcher.conf").read_text()
        self.assertIn("Environment=PA_GOAL_CHECKPOINT_CODE=@CHECKPOINT_CODE@", dropin)
        self.assertIn("@CHECKPOINT_CODE@/watch.py:/usr/local/lib/pa-project-goal/watch.py", dropin)
        self.assertIn("@CHECKPOINT_CODE@/pythonlib:/usr/local/lib/pa-project-goal/pythonlib", dropin)
        self.assertNotIn("qq-inbox", "\n".join(line for line in unit.splitlines() if line.startswith("ReadWritePaths")))

    def test_uninstrumented_job_is_rejected_but_ordinary_dispatch_not_suppressed(self):
        # Remove the registered job file for this isolated check; without a fresh
        # unique watcher binding the control is refused before it enters the inbox.
        (self.root / "checkpoint-state" / "goal-checkpoint.sqlite").unlink()
        # Publish watcher liveness without any checkpoint_job.
        (self.root / "status.json").write_text(json.dumps({"observed": 20, "state": "running"}), encoding="utf-8")
        made = project_control.request("pause", self.root, now=20)
        self.assertEqual(made["status"], "rejected")
        self.assertFalse(list((self.root / "control-inbox").glob("*.json")) if (self.root / "control-inbox").exists() else [])
        self.assertFalse(checkpoint_suppressed(self.root, SESSION))


if __name__ == "__main__":
    unittest.main()
