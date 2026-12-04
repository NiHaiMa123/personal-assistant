import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from assistant_cli import agent_runtime, session_ledger
from assistant_cli.agent_runtime import Runtime
from tests.acp_fixture import install


def wait_turn(runtime, session, ident, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = runtime.wait_for_turn(session, ident, 0.5)
        if not isinstance(result, dict):
            return result
    raise AssertionError("turn never finished")


def submit_async(runtime, session, text, context="{}"):
    box = {}
    def go():
        box["reply"] = runtime.submit(session, text, context)
    thread = threading.Thread(target=go)
    thread.start()
    return box, thread


class NativeContinuityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake_state = install(self, self.root)
        self.session = "a" * 64

    def runtime(self):
        rt = Runtime(self.root / "agent-state")
        self.addCleanup(rt.close)
        return rt

    def test_native_session_recovers_across_service_restart(self):
        runtime = self.runtime()
        reply = runtime.submit(self.session, "TOKEN:quartz-test-1 记住它", "{}")
        self.assertIn("token stored", reply)
        runtime.close()
        runtime2 = self.runtime()
        reply = runtime2.submit(self.session, "RECALL 刚才的标记", "{}")
        self.assertIn("quartz-test-1", reply)

    def test_reset_forgets_native_session_but_keeps_workspace(self):
        runtime = self.runtime()
        runtime.submit(self.session, "TOKEN:quartz-reset 记住它", "{}")
        workspace = self.root / "agent-state" / "workspaces" / self.session
        self.assertEqual((workspace / "token.txt").read_text(), "quartz-reset")
        runtime.reset_history(self.session)
        reply = runtime.submit(self.session, "RECALL", "{}")
        self.assertIn("unknown", reply)
        self.assertTrue((workspace / "token.txt").exists())

    def test_interrupted_working_turn_is_marked_for_review_on_restart(self):
        state = self.root / "agent-state"
        state.mkdir(exist_ok=True)
        db = sqlite3.connect(state / "turns.sqlite")
        db.execute("""CREATE TABLE turn(id INTEGER PRIMARY KEY, session TEXT NOT NULL,
            message TEXT NOT NULL, context TEXT NOT NULL, state TEXT NOT NULL, answer TEXT,
            created INTEGER NOT NULL)""")
        db.execute("INSERT INTO turn(session,message,context,state,created) VALUES(?,?,?,'working',?)",
                   (self.session, "改完文件", "{}", int(time.time())))
        db.commit()
        db.close()
        runtime = self.runtime()
        with sqlite3.connect(state / "turns.sqlite") as check:
            row = check.execute("SELECT state,answer FROM turn WHERE id=1").fetchone()
        self.assertEqual(row[0], "done")
        self.assertIn("结果待核对", row[1])

    def test_same_message_id_recovers_one_turn(self):
        runtime = self.runtime()
        first = runtime.submit(self.session, "CREATE:a.txt:hello", "{}", message_id="mid-1")
        replay = runtime.submit(self.session, "CREATE:a.txt:hello", "{}", message_id="mid-1")
        self.assertEqual(first, replay)
        self.assertIn("created a.txt", first)
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            count = db.execute("SELECT count(*) FROM turn WHERE message_id='mid-1'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_cancel_stops_slow_turn_and_cancels_deliveries(self):
        runtime = self.runtime()
        box, thread = submit_async(runtime, self.session, "SLOW 慢慢做")
        deadline = time.monotonic() + 10
        entry = None
        while time.monotonic() < deadline:
            with runtime.control_lock:
                entry = runtime.current.get(self.session)
            if entry:
                break
            time.sleep(0.05)
        self.assertIsNotNone(entry)
        time.sleep(0.6)  # let the first generation actually start
        reply = runtime.control(self.session, "cancel")
        self.assertIn("已停止", reply)
        thread.join(timeout=15)
        final = box.get("reply")
        if isinstance(final, dict):
            final = wait_turn(runtime, self.session, final["pending_turn"])
        self.assertIn("按本人要求停止", final)
        with runtime.ledger() as ledger:
            row = ledger.execute("SELECT state FROM task WHERE session=?", (self.session,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIn(row["state"], ("stopped", "stopping"))

    def test_supplement_is_steered_and_bumps_revision(self):
        runtime = self.runtime()
        box, thread = submit_async(runtime, self.session, "SLOW 裁剪图片")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with runtime.control_lock:
                entry = runtime.current.get(self.session)
            if entry:
                break
            time.sleep(0.05)
        self.assertIsNotNone(entry)
        time.sleep(0.6)
        # While the slow turn runs, a supplement must be classified and steered.
        ack = runtime.submit(self.session, "SUPP:右下角也裁掉", "{}")
        self.assertIsInstance(ack, str)
        self.assertIn("并入", ack)
        with runtime.ledger() as ledger:
            row = ledger.execute("SELECT revision,state FROM task WHERE session=? ORDER BY id DESC LIMIT 1",
                                 (self.session,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["revision"], 2)
        # The steered supplement ends the slow wait: the first generation gets cancelled.
        thread.join(timeout=20)
        final = box.get("reply")
        if isinstance(final, dict):
            final = wait_turn(runtime, self.session, final["pending_turn"])
        self.assertIsInstance(final, str)

    def test_deliver_file_registers_workspace_content(self):
        runtime = self.runtime()
        box, thread = submit_async(runtime, self.session, "SLOW 处理图片")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with runtime.control_lock:
                entry = runtime.current.get(self.session)
            if entry:
                break
            time.sleep(0.05)
        self.assertIsNotNone(entry)
        workspace = self.root / "agent-state" / "workspaces" / self.session
        (workspace / "crop.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 30)
        result = runtime.deliver_file(self.session, {"path": "crop.png"})
        self.assertEqual(result["status"], "registered", result)
        self.assertEqual(result["file_type"], 1)
        again = runtime.deliver_file(self.session, {"path": "crop.png"})
        self.assertEqual(again["status"], "duplicate")
        outside = runtime.deliver_file(self.session, {"path": "../escape.txt"})
        self.assertEqual(outside["status"], "rejected")
        runtime.control(self.session, "cancel")
        thread.join(timeout=15)

    def test_acp_rate_limit_and_generic_error_do_not_return_empty_result(self):
        runtime = self.runtime()
        rl = runtime.submit(self.session, "ACP_ERROR_RATE_LIMIT 请用北京时间回答 PA1204-Q2", "{}")
        self.assertIsInstance(rl, str)
        self.assertIn("限流", rl)
        self.assertNotIn("这轮没有返回可确认的结果", rl)

        gen = runtime.submit(self.session, "ACP_ERROR_GENERIC", "{}")
        self.assertIsInstance(gen, str)
        self.assertIn("异常", gen)
        self.assertNotIn("这轮没有返回可确认的结果", gen)

        with runtime.ledger() as ledger:
            states = [r["state"] for r in ledger.execute("SELECT state FROM task ORDER BY id DESC LIMIT 2").fetchall()]
        self.assertEqual(states, ["stopped", "stopped"])

    def test_empty_end_turn_without_error_keeps_empty_fallback(self):
        runtime = self.runtime()
        reply = runtime.submit(self.session, "EMPTY_REPLY", "{}")
        self.assertEqual(reply, "这轮没有返回可确认的结果。")

    def test_wait_chain_does_not_drain_before_jsonrpc_terminal_error_is_visible(self):
        runtime = self.runtime()
        entered_finish = threading.Event()
        release_finish = threading.Event()
        in_flight_at_finish = []

        class BarrierNativeSession(agent_runtime.NativeSession):
            def __init__(self, rt, qq_session, role):
                super().__init__(rt, qq_session, role)
                self._real_finish = None

            @property
            def on_prompt_finish(self):
                return self._real_finish

            @on_prompt_finish.setter
            def on_prompt_finish(self, fn):
                if fn is None:
                    self._real_finish = None
                    return

                def wrapped(generation, stop, error):
                    in_flight_at_finish.append(self.in_flight)
                    entered_finish.set()
                    if not release_finish.wait(timeout=5):
                        raise AssertionError("release_finish barrier timed out")
                    return fn(generation, stop, error)

                self._real_finish = wrapped

        native = BarrierNativeSession(runtime, self.session, "exec")
        runtime.sessions[(self.session, "exec")] = native

        box = {}

        def go():
            box["reply"] = runtime.submit(
                self.session, "ACP_ERROR_RATE_LIMIT 请用北京时间回答", "{}", message_id="race-q3"
            )

        thread = threading.Thread(target=go)
        thread.start()
        try:
            self.assertTrue(entered_finish.wait(timeout=5), "on_prompt_finish was never reached")
            # Deterministically probe wait_chain while on_prompt_finish is parked at the barrier.
            with native.lock:
                native.cond.notify_all()
            self.assertEqual(in_flight_at_finish, [1], "in_flight dropped to 0 before on_prompt_finish published result")
            self.assertTrue(thread.is_alive(), "execute_turn drained before on_prompt_finish completed")
        finally:
            release_finish.set()
            thread.join(timeout=10)

        reply = box.get("reply")
        if isinstance(reply, dict):
            reply = wait_turn(runtime, self.session, reply["pending_turn"])
        self.assertIsInstance(reply, str)
        self.assertIn("限流", reply)
        self.assertNotIn("这轮没有返回可确认的结果", reply)

        with runtime.ledger() as ledger:
            tasks = ledger.execute("SELECT state FROM task WHERE session=?", (self.session,)).fetchall()
        self.assertEqual([t["state"] for t in tasks], ["stopped"])
        with sqlite3.connect(self.root / "agent-state" / "turns.sqlite") as db:
            rows = db.execute("SELECT state,answer FROM turn WHERE message_id='race-q3'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "done")
        self.assertEqual(rows[0][1], reply)

    def test_terminal_states_cancelled_empty_end_turn_and_stale_generation_are_isolated(self):
        runtime = self.runtime()
        cancelled = runtime.submit(self.session, "CANCELLED_PROMPT", "{}", message_id="term-cancel")
        self.assertIn("中断", cancelled)
        empty_ok = runtime.submit(self.session, "EMPTY_REPLY", "{}", message_id="term-empty")
        self.assertEqual(empty_ok, "这轮没有返回可确认的结果。")
        with runtime.ledger() as ledger:
            states = [r["state"] for r in ledger.execute("SELECT state FROM task ORDER BY id").fetchall()]
        self.assertEqual(states, ["stopped", "done"])

        # Out-of-order generation completion: stale gen1 cancelled must never overwrite gen2 end_turn.
        native = agent_runtime.NativeSession(runtime, self.session, "side")
        gen1_ready = threading.Event()
        gen1_release = threading.Event()

        class FakePending:
            def __init__(self, tag):
                self.tag = tag

        class FakeClient:
            def wait(self, pending, timeout=None):
                if pending.tag == "gen1":
                    gen1_ready.set()
                    assert gen1_release.wait(timeout=5)
                    return {"stopReason": "cancelled"}
                return {"stopReason": "end_turn"}

        native.client = FakeClient()
        events = []
        native.on_prompt_finish = lambda gen, stop, err: events.append((gen, stop, err))
        with native.lock:
            native.generation = 1
            native.in_flight = 1
        t1 = threading.Thread(target=native._wait_prompt, args=(1, FakePending("gen1")))
        t1.start()
        self.assertTrue(gen1_ready.wait(timeout=5))

        with native.lock:
            native.generation = 2
            native.in_flight += 1
        t2 = threading.Thread(target=native._wait_prompt, args=(2, FakePending("gen2")))
        t2.start()
        t2.join(timeout=5)
        gen1_release.set()
        t1.join(timeout=5)

        entry = {"cancelled": False, "paused": False, "pause_extension": 0}
        self.assertTrue(native.wait_chain(entry, time.monotonic() + 2))
        gen, term_stop, term_err, _ = native.terminal_state()
        self.assertEqual((gen, term_stop, term_err), (2, "end_turn", None))
        self.assertEqual(sorted(events), [(1, "cancelled", None), (2, "end_turn", None)])


if __name__ == "__main__":
    unittest.main()
