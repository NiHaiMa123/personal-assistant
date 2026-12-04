from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli import ops_tool, owner_mcp_server, project_requests, qq_chat, watcher_tool, watchers
from tests.watcher_oneshot_acceptance_fixture import (
    DEFAULT_BASELINE_TS,
    DEFAULT_CHANGED_TS,
    SingleShotSender,
    run_oneshot_acceptance,
)


def _new_conversation(root, watcher_db, inbox_db=None):
    conv = qq_chat.Conversation("/bin/false", str(root / "public.sqlite"))
    conv.task_db = str(root / "tasks.sqlite")
    conv.schedule_db = str(root / "schedules.sqlite")
    conv.delivery_db = str(root / "ledger.sqlite")
    conv.watcher_db = str(watcher_db)
    conv.inbox = str(inbox_db) if inbox_db is not None else str(root / "inbox.sqlite")
    return conv


class WatcherMixedSummaryTests(unittest.TestCase):
    def test_mixed_tools_separate_system_units_work_orders_and_user_watchers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wdb = root / "watchers.sqlite"
            inbox_db = root / "inbox.sqlite"
            project_requests.submit(inbox_db, "s", "私密工单原文", "私密工单任务")

            with patch("assistant_cli.watchers.validate_public_url", side_effect=lambda u, allow_private=False: u):
                with closing(watchers.connect(wdb)) as db:
                    watchers.add_watcher(
                        db, name="私密订阅Alpha", kind="json_feed",
                        target="https://secret-sub.example.invalid/token-abc",
                        rule="secret.field", now=1000,
                    )
                    watchers.add_watcher(
                        db, name="私密RepoBeta", kind="github_release",
                        target="owner/secret-private-repo", now=1001,
                    )
                    paused = watchers.add_watcher(
                        db, name="暂停私密Gamma", kind="webpage_diff",
                        target="https://paused-secret.example.invalid/feed",
                        rule="paused.path", now=1002,
                    )
                    watchers.set_status(db, paused["id"], "paused", now=1003)

            conv = _new_conversation(root, wdb, inbox_db=inbox_db)
            session = "a" * 64
            fake_health = {
                "status": "ok",
                "memory": {"mem_avail_mib": 1024, "swap_used_mib": 0, "swap_total_mib": 2048},
                "disk": {"free_mib": 10240, "used_pct": 40.0},
                "units": {
                    "pa-qq.service": "active",
                    "pa-owner-schedule.timer": "active",
                    "pa-bilibili-caption-review.timer": "active",
                },
            }
            fake_jobs = {"status": "ok", "jobs": [{"job_id": "phase3", "active": "inactive"}]}

            with patch("assistant_cli.ops_broker.exchange_broker", side_effect=[fake_health, fake_jobs]):
                host_raw = conv.tool(session, "host", "")
                jobs_raw = conv.tool(session, "jobs", json.dumps({"action": "list"}))

            ops_raw = conv.tool(session, "ops", "")
            watch_summary_raw = conv.tool(session, "watch", json.dumps({"action": "summary"}))

            host_data = json.loads(host_raw)
            self.assertEqual(host_data["units"]["pa-owner-schedule.timer"], "active")
            self.assertEqual(host_data["system_units"], host_data["units"])
            self.assertEqual(host_data["work_orders"], {"available": True, "queued": 1, "claimed": 0, "checkpoint_paused": 0})
            self.assertEqual(host_data["user_watchers"], {"available": True, "active": 2, "paused": 1, "total": 3})

            jobs_data = json.loads(jobs_raw)
            self.assertEqual(jobs_data["jobs"][0]["job_id"], "phase3")
            self.assertEqual(jobs_data["work_orders"]["queued"], 1)
            self.assertEqual(jobs_data["user_watchers"], {"available": True, "active": 2, "paused": 1, "total": 3})

            self.assertIn("用户动态订阅：启用 2，停用 1，共 3（不含系统服务/定时器）。", ops_raw)
            self.assertEqual(
                json.loads(watch_summary_raw),
                {"status": "ok", "watchers": {"available": True, "active": 2, "paused": 1, "total": 3}},
            )

            combined = "\n".join((host_raw, jobs_raw, ops_raw, watch_summary_raw))
            for secret in (
                "secret-sub.example.invalid",
                "token-abc",
                "私密订阅Alpha",
                "owner/secret-private-repo",
                "私密RepoBeta",
                "paused-secret.example.invalid",
                "暂停私密Gamma",
                "secret.field",
                "paused.path",
                "私密工单原文",
                "私密工单任务",
            ):
                self.assertNotIn(secret, combined)

    def test_valid_empty_watcher_db_reports_zero_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wdb = root / "watchers.sqlite"
            with closing(watchers.connect(wdb)):
                pass
            conv = _new_conversation(root, wdb)
            with patch("assistant_cli.ops_broker.exchange_broker", return_value={"status": "ok", "units": {"pa-qq.service": "active"}}):
                host_data = json.loads(conv.tool("b" * 64, "host", ""))
            self.assertEqual(host_data["user_watchers"], {"available": True, "active": 0, "paused": 0, "total": 0})
            self.assertIn("用户动态订阅：启用 0，停用 0，共 0（不含系统服务/定时器）。", conv.tool("b" * 64, "ops", ""))

    def test_unreadable_watcher_db_stays_unknown_and_never_guesses_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.sqlite"
            corrupt = root / "corrupt.sqlite"
            corrupt.write_bytes(b"not a sqlite database at all")
            tableless = root / "tableless.sqlite"
            with closing(sqlite3.connect(tableless)) as db:
                db.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")

            for bad_path in (None, "", missing, corrupt, tableless):
                self.assertEqual(watchers.summary_readonly(bad_path), {"available": False})
                snap = ops_tool.snapshot(watcher_db=bad_path)
                self.assertEqual(snap["watchers"], {"available": False})

            conv = _new_conversation(root, missing)
            fake_health = {"status": "ok", "units": {"pa-qq-chat.service": "active"}}
            with patch("assistant_cli.ops_broker.exchange_broker", return_value=fake_health):
                host_data = json.loads(conv.tool("c" * 64, "host", ""))
            self.assertEqual(host_data["user_watchers"], {"available": False})
            self.assertEqual(host_data["work_orders"], {"available": False})

            ops_text = conv.tool("c" * 64, "ops", "")
            self.assertIn("用户动态订阅：暂不可读（未确认数量）。", ops_text)
            self.assertNotIn("启用 0", ops_text)

            watch_summary = json.loads(conv.tool("c" * 64, "watch", json.dumps({"action": "summary"})))
            self.assertEqual(watch_summary, {"status": "unavailable", "watchers": {"available": False}})
            self.assertFalse(missing.exists())

            perm_target = root / "restricted.sqlite"
            with closing(watchers.connect(perm_target)):
                pass
            with patch("assistant_cli.watchers.sqlite3.connect", side_effect=PermissionError("denied")):
                self.assertEqual(watchers.summary_readonly(perm_target), {"available": False})
                self.assertIn("用户动态订阅：暂不可读（未确认数量）。", conv.tool("c" * 64, "ops", ""))
            with patch("assistant_cli.ops_tool.Path.is_file", side_effect=PermissionError("denied")):
                self.assertEqual(ops_tool.snapshot(task_db=perm_target)["tasks"], {"available": False})

    def test_mcp_tool_metadata_advertises_summary_and_unit_separation(self):
        tools = {name: (desc, schema) for name, desc, schema in owner_mcp_server.TOOLS}
        self.assertIn("summary", tools["watch"][1]["properties"]["action"]["enum"])
        self.assertIn("user_watchers", tools["host"][0])
        self.assertIn("watcher", tools["ops"][0])


class WatcherOneshotAcceptanceFixtureTests(unittest.TestCase):
    def test_oneshot_fixture_sends_once_with_synthetic_timestamp_and_cleans_up(self):
        result = run_oneshot_acceptance()
        self.assertEqual(result["baseline"]["status"], "baseline_initialized")
        self.assertEqual(result["changed"]["status"], "changed")
        self.assertEqual(result["changed"]["delivery"], "sent")
        self.assertEqual(result["repeat"]["status"], "unchanged")
        self.assertEqual(result["sender_calls"], 1)
        self.assertEqual(result["ledger_state"], "accepted")
        self.assertEqual(result["remaining_watchers"], 0)
        self.assertEqual(result["summary_after_cleanup"], {"available": True, "active": 0, "paused": 0, "total": 0})
        self.assertTrue(result["temp_dir_removed"])
        self.assertTrue(result["cleanup_verified"])

        body = result["sent_bodies"][0]
        self.assertIn(DEFAULT_CHANGED_TS, body)
        self.assertNotIn(DEFAULT_BASELINE_TS, body)
        self.assertNotIn("https://", body)
        self.assertNotIn("http://", body)

    def test_oneshot_fixture_never_retries_on_sender_exception_or_empty_receipt(self):
        def failing_sender(_body, _row):
            raise RuntimeError("qq gateway temporarily unreachable")

        res_exc = run_oneshot_acceptance(sender=failing_sender)
        self.assertEqual(res_exc["sender_calls"], 1)
        self.assertEqual(len(res_exc["sender_errors"]), 1)
        self.assertEqual(res_exc["changed"]["delivery"], "unknown")
        self.assertEqual(res_exc["repeat"]["status"], "unchanged")
        self.assertEqual(res_exc["ledger_state"], "unknown")
        self.assertTrue(res_exc["cleanup_verified"])

        res_none = run_oneshot_acceptance(sender=lambda _body, _row: None)
        self.assertEqual(res_none["sender_calls"], 1)
        self.assertEqual(res_none["sender_errors"], [])
        self.assertEqual(res_none["changed"]["delivery"], "unknown")
        self.assertEqual(res_none["repeat"]["status"], "unchanged")
        self.assertEqual(res_none["ledger_state"], "unknown")
        self.assertTrue(res_none["cleanup_verified"])

    def test_single_shot_sender_hard_cap_blocks_second_call(self):
        seen = []
        guarded = SingleShotSender(lambda body, _row: seen.append(body) or "ok")
        self.assertEqual(guarded("first", {}), "ok")
        with self.assertRaises(RuntimeError):
            guarded("second", {})
        self.assertEqual(guarded.calls, 1)
        self.assertEqual(seen, ["first"])

    def test_direct_watch_check_swallows_change_without_sender(self):
        with tempfile.TemporaryDirectory() as tmp:
            wdb = Path(tmp) / "watchers.sqlite"
            payloads = iter([
                json.dumps({"synthetic_ts": DEFAULT_BASELINE_TS}),
                json.dumps({"synthetic_ts": DEFAULT_CHANGED_TS}),
            ])
            with closing(watchers.connect(wdb)) as db:
                item = watchers.add_watcher(
                    db,
                    name="DirectCheckProof",
                    kind="json_feed",
                    target="https://127.0.0.1/proof",
                    rule="synthetic_ts",
                    now=1000,
                    allow_private=True,
                )
                watchers.check_watcher(
                    db, item["id"], fetcher=lambda _u: next(payloads), now=1000, allow_private=True
                )
                with patch("assistant_cli.watchers.validate_target", side_effect=lambda k, t, allow_private=False: t):
                    res = watcher_tool.execute(
                        db,
                        "d" * 64,
                        json.dumps({"action": "check", "id": item["id"]}),
                        fetcher=lambda _u: next(payloads),
                        now=1060,
                    )
            self.assertEqual(res["result"]["status"], "changed")
            self.assertEqual(res["result"]["delivery"], "changed_no_sender")


if __name__ == "__main__":
    unittest.main()
