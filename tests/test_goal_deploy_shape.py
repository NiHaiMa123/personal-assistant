import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from assistant_cli import goal_checkpoint, project_control, project_requests
from assistant_cli.checkpoint_exec import launcher_command, layout_complete, take_command
from deploy.build_checkpoint_code import build
from deploy.project_goal_watch import (
    dispatch_allowed, dispatch_instruction, process_checkpoint_controls, select_dispatch_id,
    select_dispatch_order, selected_dispatch_instruction,
)

SESSION = "session-exact-1"
OWNER = "o" * 64
DIGEST = "0" * 64


def publish_checkpoint_status(runtime, cp, job_id, session=SESSION, observed=None):
    observed = int(time.time()) if observed is None else observed
    with goal_checkpoint.connect(cp) as db:
        identity = goal_checkpoint.identity_binding(db, job_id, session_id=session)
        state = goal_checkpoint.job_status(db, job_id, session_id=session, now=observed)["state"]
    payload = {"observed": observed, "state": "running", "checkpoint_state": state,
               "checkpoint_job": dict(identity, state=state)}
    (Path(runtime) / "status.json").write_text(json.dumps(payload), encoding="utf-8")


class GoalDeployShapeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.code = self.root / "checkpoint-code-v1"
        build(Path(__file__).resolve().parents[1], self.code)
        self.shadow = self.root / "old protected repo"
        (self.shadow / "assistant_cli").mkdir(parents=True)
        (self.shadow / "assistant_cli" / "__init__.py").write_text(
            "raise RuntimeError('shadow assistant_cli imported')\n", encoding="utf-8")
        (self.shadow / "assistant_cli" / "project_requests.py").write_text(
            "raise RuntimeError('shadow project_requests imported')\n", encoding="utf-8")
        (self.shadow / "assistant_cli" / "goal_checkpoint.py").write_text(
            "raise RuntimeError('shadow goal_checkpoint imported')\n", encoding="utf-8")

    def run_shell(self, command, *, stdin=None):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root / "home"), "LANG": "C.UTF-8"}
        return subprocess.run(["/bin/sh", "-c", command], cwd=self.shadow, env=env,
                              input=stdin, text=True, capture_output=True, timeout=10)

    def queue_state(self, inbox, ident):
        uri = Path(inbox).as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            return db.execute("SELECT state FROM owner_request WHERE id=?", (ident,)).fetchone()[0]

    def readonly_select(self, inbox, cp):
        inbox = Path(inbox)
        old = inbox.stat().st_mode
        inbox.chmod(0o444)
        try:
            return select_dispatch_id(inbox, cp, SESSION)
        finally:
            inbox.chmod(old)

    def control(self, runtime, project, ident, action):
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox = project / "qq-inbox" / "requests.sqlite"
        publish_checkpoint_status(runtime, cp, ident)
        made = project_control.request(action, runtime, now=int(time.time()))
        self.assertEqual(made["status"], "accepted", made)
        # Production shape: control processing may write checkpoint state but the
        # owner queue and its directory are read-only to the watcher.
        inbox_mode = inbox.stat().st_mode
        dir_mode = inbox.parent.stat().st_mode
        inbox.chmod(0o444)
        inbox.parent.chmod(0o555)
        try:
            return process_checkpoint_controls(runtime, SESSION, int(time.time()), project_root=project)[0]
        finally:
            inbox.parent.chmod(dir_mode)
            inbox.chmod(inbox_mode)

    def test_versioned_launcher_ignores_shadowed_old_cwd_and_rejects_tampered_pairing(self):
        project = self.root / "project with space"
        inbox = project / "qq-inbox" / "requests.sqlite"
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox.parent.mkdir(parents=True)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "private original", "private task", ["step-a"],
            checkpoint_code=self.code)
        command = take_command(self.code, inbox, cp, ident)
        taken = self.run_shell(command)
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertNotIn("shadow", taken.stderr)
        self.assertTrue(layout_complete(self.code))
        watcher = subprocess.run(["/usr/bin/python3", "-I", "-B", str(self.code / "watch.py"), "--help"],
                                 cwd=self.shadow, env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
                                 text=True, capture_output=True, timeout=10)
        self.assertEqual(watcher.returncode, 0, watcher.stderr)
        self.assertIn("Attach-only project terminal watcher", watcher.stdout)
        row = json.loads(taken.stdout)
        self.assertEqual(row["original"], "private original")
        self.assertFalse(row["checkpoint_resumed"])

        module = self.code / "pythonlib" / "assistant_cli" / "goal_checkpoint.py"
        module.chmod(0o600)
        with module.open("a", encoding="utf-8") as handle:
            handle.write("\n# tampered\n")
        self.assertFalse(layout_complete(self.code))
        second = self.run_shell(command)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("digest mismatch", second.stderr)


    def test_production_layout_marker_requires_root_owned_pairing(self):
        production = self.root / "checkpoint-code-production"
        build(Path(__file__).resolve().parents[1], production, require_root_owner=True)
        if os.geteuid() == 0:
            os.chown(production / "checkpoint_launcher.py", 65534, 65534)
        self.assertFalse(layout_complete(production))
        probe = self.run_shell(launcher_command(
            production, "checkpoint", "--db", str(self.root / "x.sqlite"), "--job", "a" * 32,
            "--session", SESSION, "--steps", "step-a", "--action", "register"))
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn("root-owned", probe.stderr)

    def test_readonly_watcher_resume_same_id_claim_duplicate_restart_stale_and_ordinary_baseline(self):
        runtime = self.root / "runtime"
        runtime.mkdir()
        project = self.root / "production shape"
        inbox = project / "qq-inbox" / "requests.sqlite"
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox.parent.mkdir(parents=True)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "private original text", "synthetic checkpoint task",
            ["step-a", "step-b"], checkpoint_code=self.code)
        ordinary = project_requests.submit(inbox, SESSION, "ordinary original", "ordinary task")

        # Initial read-only watcher selection uses only structured state and dispatches
        # one fixed command containing the generated immutable ID, never user text.
        self.assertEqual(self.readonly_select(inbox, cp), ident)
        instruction = dispatch_instruction(
            ident, True, checkpoint_code=self.code, inbox=inbox, checkpoint_db=cp)
        self.assertIn("run exactly this command line:\n", instruction)
        self.assertIn(ident, instruction)
        self.assertIn("checkpoint_launcher.py", instruction)
        self.assertNotIn("private original text", instruction)
        self.assertNotIn("synthetic checkpoint task", instruction)
        command = instruction.splitlines()[1]
        taken = self.run_shell(command)
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertFalse(json.loads(taken.stdout)["checkpoint_resumed"])

        checkpoint_bin = lambda *args: launcher_command(self.code, "checkpoint", *args)
        begin_a = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-a", "--action", "begin"))
        self.assertEqual(json.loads(begin_a.stdout)["status"], "started")
        pause = self.control(runtime, project, ident, "pause")
        self.assertEqual(pause["status"], "accepted")
        self.assertEqual(pause["job_state"], "waiting_to_pause")
        complete_a = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-a",
            "--action", "complete", "--result-sha256", DIGEST))
        self.assertEqual(json.loads(complete_a.stdout)["job_state"], "paused")
        begin_b = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-b", "--action", "begin"))
        self.assertEqual(json.loads(begin_b.stdout)["status"], "paused")
        hold_command = launcher_command(
            self.code, "requests", "--db", str(inbox), "--checkpoint-db", str(cp), "checkpoint-pause", ident)
        held = self.run_shell(hold_command, stdin="held after completed step")
        self.assertEqual(held.returncode, 0, held.stderr)
        self.assertEqual(self.queue_state(inbox, ident), "checkpoint_paused")

        # Resume affects only checkpoint state. The read-only watcher never rewrites
        # the queue row; it selects the same checkpoint_paused ID for worker claim.
        resume = self.control(runtime, project, ident, "resume")
        self.assertEqual(resume["status"], "accepted")
        self.assertNotIn("requeued", resume)
        self.assertEqual(self.queue_state(inbox, ident), "checkpoint_paused")
        self.assertEqual(self.readonly_select(inbox, cp), ident)

        # A newer pause makes the already printed resume dispatch stale. The fixed
        # worker command fails closed and leaves the same row held rather than moving it.
        newer_pause = self.control(runtime, project, ident, "pause")
        self.assertEqual(newer_pause["status"], "accepted")
        self.assertNotEqual(self.readonly_select(inbox, cp), ident)
        stale = self.run_shell(command)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("pause is still held", stale.stderr)
        self.assertEqual(self.queue_state(inbox, ident), "checkpoint_paused")

        # Simulate watcher restart after the checkpoint-side resume commit but before
        # its control result: recovery sees the exact token as a duplicate and does not
        # create a second row or rewrite the paused row.
        publish_checkpoint_status(runtime, cp, ident)
        made = project_control.request("resume", runtime, now=int(time.time()))
        self.assertEqual(made["status"], "accepted")
        request_path = next((runtime / "control-inbox").glob("*.json"))
        control_data = json.loads(request_path.read_text())
        claim = project_control.claim_request(request_path, runtime)
        self.assertIsNotNone(claim)
        with goal_checkpoint.connect(cp) as checkpoint:
            first = goal_checkpoint.request_control(
                checkpoint, ident, "resume", session_id=SESSION, token=control_data["token"],
                sequence=control_data["sequence"], now=int(time.time()))
        self.assertEqual(first["status"], "accepted")
        recovered = process_checkpoint_controls(runtime, SESSION, int(time.time()), project_root=project)[0]
        self.assertEqual(recovered["status"], "duplicate")
        self.assertNotIn("requeued", recovered)
        self.assertEqual(self.queue_state(inbox, ident), "checkpoint_paused")
        self.assertEqual(self.readonly_select(inbox, cp), ident)

        # The same ID is atomically claimed once. A duplicate claim fails, and the
        # already completed step is skipped instead of repeated.
        resumed = self.run_shell(command)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(json.loads(resumed.stdout)["checkpoint_resumed"])
        self.assertEqual(self.queue_state(inbox, ident), "claimed")
        duplicate = self.run_shell(command)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(self.queue_state(inbox, ident), "claimed")
        begin_again = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-a", "--action", "begin"))
        self.assertEqual(json.loads(begin_again.stdout)["status"], "skipped_checkpointed")
        begin_next = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-b", "--action", "begin"))
        self.assertEqual(json.loads(begin_next.stdout)["status"], "started")
        complete_next = self.run_shell(checkpoint_bin(
            "--db", str(cp), "--job", ident, "--session", SESSION, "--step", "step-b",
            "--action", "complete", "--result-sha256", DIGEST))
        self.assertEqual(json.loads(complete_next.stdout)["job_state"], "done")

        # Ordinary uninstrumented orders keep the legacy module instruction and are
        # still selectable after the checkpointed row is no longer pending.
        self.assertEqual(self.readonly_select(inbox, cp), ordinary)
        ordinary_instruction = dispatch_instruction(ordinary, False)
        self.assertIn("python3 -m assistant_cli.project_requests take " + ordinary, ordinary_instruction)
        self.assertNotIn("checkpoint_launcher.py", ordinary_instruction)


    def test_concurrent_checkpoint_claim_has_exactly_one_winner(self):
        project = self.root / "race project"
        inbox = project / "qq-inbox" / "requests.sqlite"
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox.parent.mkdir(parents=True)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "private", "task", ["step-a"], checkpoint_code=self.code)
        barrier = threading.Barrier(2)
        outcomes = []

        def worker():
            try:
                barrier.wait()
                outcomes.append(("ok", project_requests.take_request(inbox, ident, checkpoint_path=cp)))
            except (ValueError, sqlite3.Error) as exc:
                outcomes.append(("rejected", str(exc)))

        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(kind for kind, _ in outcomes), ["ok", "rejected"])
        self.assertEqual(self.queue_state(inbox, ident), "claimed")

    def test_dispatch_only_in_idle_editor_without_same_loop_control_or_hold(self):
        ready = dict(editor_ready=True, state="idle", controls_processed=(), checkpoint_suppressed=False)
        self.assertTrue(dispatch_allowed(**ready))
        for unavailable in [
            dict(editor_ready=False), dict(state="running"), dict(state="processing"),
            dict(state="paused"), dict(state="waiting_permission"),
            dict(controls_processed=({"action": "resume", "status": "accepted"},)),
            dict(checkpoint_suppressed=True),
        ]:
            with self.subTest(unavailable=unavailable):
                self.assertFalse(dispatch_allowed(**dict(ready, **unavailable)))

    def test_invalid_legacy_row_id_is_not_dispatched(self):
        inbox = self.root / "requests.sqlite"
        cp = self.root / "unused.sqlite"
        ident = project_requests.submit(inbox, SESSION, "ordinary", "ordinary")
        invalid = "not a generated id"
        with sqlite3.connect(inbox) as db:
            db.execute("UPDATE owner_request SET id=? WHERE id=?", (invalid, ident))
        self.assertIsNone(select_dispatch_order(inbox, cp, SESSION))
        with self.assertRaisesRegex(ValueError, "invalid generated"):
            dispatch_instruction(invalid, False)

    def test_checkpoint_type_cannot_downgrade_after_readonly_selection(self):
        project = self.root / "type race"
        inbox = project / "qq-inbox" / "requests.sqlite"
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox.parent.mkdir(parents=True)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "private original", "task", ["step-a"],
            checkpoint_code=self.code)
        order = select_dispatch_order(inbox, cp, SESSION)
        self.assertTrue(order.checkpointed)
        self.assertEqual(ident, order.ident)
        cp.rename(cp.with_suffix(".offline"))
        self.assertIsNone(select_dispatch_order(inbox, cp, SESSION))
        instruction = selected_dispatch_instruction(
            order, checkpoint_code=self.code, inbox=inbox, checkpoint_db=cp)
        self.assertIn("checkpoint_launcher.py", instruction)
        self.assertNotIn("python3 -m assistant_cli.project_requests", instruction)
        self.assertNotIn("private original", instruction)
        taken = self.run_shell(instruction.splitlines()[1])
        self.assertNotEqual(0, taken.returncode)
        self.assertEqual("queued", self.queue_state(inbox, ident))

    def test_claim_refuses_mismatched_identity_and_unknown_active_step(self):
        project = self.root / "project"
        inbox = project / "qq-inbox" / "requests.sqlite"
        cp = project / "checkpoint-state" / "goal-checkpoint.sqlite"
        inbox.parent.mkdir(parents=True)
        ident = project_requests.submit_checkpoint_order(
            inbox, cp, OWNER, SESSION, "private", "task", ["step-a"], checkpoint_code=self.code)
        with sqlite3.connect(inbox) as queue:
            queue.execute("DROP TRIGGER IF EXISTS checkpoint_order_identity_no_update")
            queue.execute("UPDATE checkpoint_order_identity SET session_id=? WHERE job_id=?",
                          ("wrong-session", ident))
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION))
        with self.assertRaises(ValueError):
            project_requests.take_request(inbox, ident, checkpoint_path=cp)
        self.assertEqual(self.queue_state(inbox, ident), "queued")

        with sqlite3.connect(inbox) as queue:
            queue.execute("DROP TRIGGER IF EXISTS checkpoint_order_identity_no_update")
            queue.execute("UPDATE checkpoint_order_identity SET job_id=? WHERE request_id=?",
                          ("f" * 32, ident))
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION))
        with self.assertRaises(ValueError):
            project_requests.take_request(inbox, ident, checkpoint_path=cp)
        self.assertEqual(self.queue_state(inbox, ident), "queued")
        with sqlite3.connect(inbox) as queue:
            queue.execute("DROP TRIGGER IF EXISTS checkpoint_order_identity_no_update")
            queue.execute("UPDATE checkpoint_order_identity SET job_id=?,session_id=? WHERE request_id=?",
                          (ident, SESSION, ident))
        with goal_checkpoint.connect(cp) as checkpoint:
            goal_checkpoint.begin_step(checkpoint, ident, "step-a", session_id=SESSION)
        self.assertIsNone(select_dispatch_id(inbox, cp, SESSION))
        with self.assertRaises(ValueError):
            project_requests.take_request(inbox, ident, checkpoint_path=cp)
        self.assertEqual(self.queue_state(inbox, ident), "queued")


if __name__ == "__main__":
    unittest.main()
