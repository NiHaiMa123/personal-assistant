from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli import outbound_bus, schedule_runner, schedules, watcher_tool, watchers


class DynamicWatcherTests(unittest.TestCase):
    def test_ssrf_blocks_private_and_insecure_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            with closing(watchers.connect(Path(tmp) / "w.sqlite")) as db:
                for bad in (
                    "http://example.com/a",
                    "https://127.0.0.1/admin",
                    "https://169.254.169.254/latest/meta-data/",
                    "https://localhost/health",
                    "https://user:pass@example.com/feed",
                    "https://example.com:8443/feed",
                ):
                    with self.assertRaises(ValueError, msg=bad):
                        watchers.add_watcher(db, name="bad", kind="webpage_diff", target=bad)
                with self.assertRaises(ValueError):
                    watchers.add_watcher(db, name="bad-repo", kind="github_release", target="not a repo")

    def test_github_release_silent_baseline_change_and_outbound_bus_writeback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "w.sqlite"
            ledger = root / "ledger.sqlite"
            policy = root / "policy.json"
            policy.write_text(json.dumps({"mute_until": {}}), encoding="utf-8")
            sent = []
            payloads = iter([
                json.dumps({"tag_name": "v1.0.0", "published_at": "2026-12-01T00:00:00Z", "body": "initial"}),
                json.dumps({"tag_name": "v1.0.0", "published_at": "2026-12-01T00:00:00Z", "body": "initial"}),
                json.dumps({"tag_name": "v1.1.0", "published_at": "2026-12-04T00:00:00Z", "body": "new feature"}),
            ])

            with closing(watchers.connect(db_path)) as db:
                item = watchers.add_watcher(db, name="Codex", kind="github_release", target="openai/codex", session="a" * 64, now=1000)
                first = watchers.check_watcher(
                    db, item["id"], fetcher=lambda _u: next(payloads), now=1000,
                    sender=lambda body, w: sent.append(body) or "rcpt-1",
                    ledger_path=ledger, policy_path=policy,
                )
                self.assertEqual(first["status"], "baseline_initialized")
                self.assertEqual(sent, [])

                second = watchers.check_watcher(
                    db, item["id"], fetcher=lambda _u: next(payloads), now=5000,
                    sender=lambda body, w: sent.append(body) or "rcpt-2",
                    ledger_path=ledger, policy_path=policy,
                )
                self.assertEqual(second["status"], "unchanged")
                self.assertEqual(sent, [])

                with patch("assistant_cli.outbound_bus.writeback_via_chat") as wb:
                    wb.return_value = {"status": "recorded"}
                    third = watchers.check_watcher(
                        db, item["id"], fetcher=lambda _u: next(payloads), now=9000,
                        sender=lambda body, w: sent.append(body) or "rcpt-3",
                        ledger_path=ledger, chat_socket="/tmp/fake-chat.sock", policy_path=policy,
                    )
                    self.assertEqual(third["status"], "changed")
                    self.assertEqual(third["delivery"], "sent")
                    self.assertEqual(len(sent), 1)
                    self.assertIn("v1.1.0", sent[0])
                    wb.assert_called_once()

            with closing(outbound_bus.connect(ledger)) as ldb:
                row = ldb.execute("SELECT kind, source_task_id, state, receipt FROM outbound_message").fetchone()
                self.assertEqual(tuple(row), ("watcher", f"watcher-{item['id']}", "accepted", "rcpt-3"))

    def test_webpage_diff_json_feed_and_mute_suppression(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "w.sqlite"
            policy = root / "policy.json"
            policy.write_text(json.dumps({"mute_until": {"watchers": 20000}}), encoding="utf-8")
            sent = []
            with patch("assistant_cli.watchers.validate_public_url", side_effect=lambda u, allow_private=False: u):
                with closing(watchers.connect(db_path)) as db:
                    w_web = watchers.add_watcher(db, name="Pricing", kind="webpage_diff", target="https://example.com/pricing", rule=r"Free tier: \d+", now=1000)
                    watchers.check_watcher(db, w_web["id"], fetcher=lambda _u: "<html><script>x=1</script><body>Free tier: 100 req</body></html>", now=1000, policy_path=policy)
                    ch_web = watchers.check_watcher(
                        db, w_web["id"], fetcher=lambda _u: "<html><body>Free tier: 250 req</body></html>",
                        now=5000, sender=lambda body, w: sent.append(body) or "r1", policy_path=policy,
                    )
                    self.assertEqual(ch_web["status"], "changed")
                    self.assertEqual(ch_web["delivery"], "muted")
                    self.assertEqual(sent, [])

                    policy.write_text(json.dumps({"mute_until": {}}), encoding="utf-8")
                    w_json = watchers.add_watcher(db, name="API", kind="json_feed", target="https://example.com/feed.json", rule="release.version", now=1000)
                    watchers.check_watcher(db, w_json["id"], fetcher=lambda _u: '{"release":{"version":"1.0"}}', now=1000, policy_path=policy)
                    watchers.mute_watcher(db, w_json["id"], 9000, now=2000)
                    ch_muted = watchers.check_watcher(
                        db, w_json["id"], fetcher=lambda _u: '{"release":{"version":"1.1"}}',
                        now=5000, sender=lambda body, w: sent.append(body) or "r2", policy_path=policy,
                    )
                    self.assertEqual(ch_muted["delivery"], "muted")
                    ch_live = watchers.check_watcher(
                        db, w_json["id"], fetcher=lambda _u: '{"release":{"version":"1.2"}}',
                        now=12000, sender=lambda body, w: sent.append(body) or "r3", policy_path=policy,
                    )
                    self.assertEqual(ch_live["delivery"], "sent")
                    self.assertEqual(len(sent), 1)
                    self.assertIn("1.2", sent[0])

    def test_watcher_tool_crud_and_schedule_runner_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wdb = root / "watchers.sqlite"
            sdb = root / "schedules.sqlite"
            with closing(schedules.connect(sdb)):
                pass
            added = watcher_tool.execute_path(
                wdb, "a" * 64,
                json.dumps({"action": "add", "name": "Gemini", "kind": "github_release",
                            "target": "google-gemini/gemini-cli", "interval_minutes": 15}),
                fetcher=lambda _u: '{"tag_name":"v0.1.0"}',
                now=1000,
            )
            self.assertEqual(added["status"], "added")
            wid = added["watcher"]["id"]
            listed = watcher_tool.execute_path(wdb, "a" * 64, '{"action":"list"}')
            self.assertEqual(len(listed["watchers"]), 1)
            watcher_tool.execute_path(wdb, "a" * 64, json.dumps({"action": "update", "id": wid, "interval_minutes": 10}))
            watcher_tool.execute_path(wdb, "a" * 64, json.dumps({"action": "pause", "id": wid}))
            paused_counts = schedule_runner.run_once(sdb, now=5000, watcher_db=wdb, watcher_fetcher=lambda _u: '{"tag_name":"v0.2.0"}')
            self.assertEqual(paused_counts["watchers"]["due"], 0)

            watcher_tool.execute_path(wdb, "a" * 64, json.dumps({"action": "resume", "id": wid}))
            sent = []
            due_counts = schedule_runner.run_once(
                sdb, now=5000, sender=lambda body, _meta: sent.append(body) or "msg-9",
                watcher_db=wdb, watcher_fetcher=lambda _u: '{"tag_name":"v0.2.0"}',
            )
            self.assertEqual(due_counts["watchers"]["changed"], 1)
            self.assertEqual(due_counts["watchers"]["sent"], 1)
            self.assertEqual(len(sent), 1)
            removed = watcher_tool.execute_path(wdb, "a" * 64, json.dumps({"action": "remove", "id": wid}))
            self.assertEqual(removed["status"], "removed")

    def test_oneshot_synthetic_timestamp_watcher_fires_once_and_cleans_up_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wdb = root / "watchers.sqlite"
            ledger = root / "ledger.sqlite"
            policy = root / "policy.json"
            policy.write_text(json.dumps({"mute_until": {}}), encoding="utf-8")
            sent = []
            ts_values = iter([
                '{"synthetic_ts":"2026-12-04T21:00:00+08:00"}',
                '{"synthetic_ts":"2026-12-04T21:35:00+08:00"}',
                '{"synthetic_ts":"2026-12-04T21:35:00+08:00"}',
            ])
            with patch("assistant_cli.watchers.validate_public_url", side_effect=lambda u, allow_private=False: u):
                # 1. Add one isolated watcher and capture silent initial baseline
                added = watcher_tool.execute_path(
                    wdb, "a" * 64,
                    json.dumps({
                        "action": "add",
                        "id": "qa-ts-oneshot",
                        "name": "合成时间戳单次验收",
                        "kind": "json_feed",
                        "target": "https://example.invalid/synthetic-ts.json",
                        "rule": "synthetic_ts",
                        "interval_minutes": 60,
                    }),
                    fetcher=lambda _u: next(ts_values),
                    now=1000,
                )
                self.assertEqual(added["baseline"]["status"], "baseline_initialized")
                self.assertEqual(sent, [])

                # 2. One synthetic timestamp change fires exactly once via outbound_bus
                with closing(watchers.connect(wdb)) as db:
                    res1 = watchers.check_watcher(
                        db, "qa-ts-oneshot",
                        fetcher=lambda _u: next(ts_values),
                        now=5000,
                        sender=lambda body, _w: sent.append(body) or "rcpt-oneshot-1",
                        ledger_path=ledger,
                        policy_path=policy,
                    )
                    self.assertEqual((res1["status"], res1["delivery"]), ("changed", "sent"))
                    self.assertEqual(len(sent), 1)
                    self.assertIn("2026-12-04T21:35:00+08:00", sent[0])

                    # 3. Same synthetic timestamp never fires a second message
                    res2 = watchers.check_watcher(
                        db, "qa-ts-oneshot",
                        fetcher=lambda _u: next(ts_values),
                        now=9000,
                        sender=lambda body, _w: sent.append(body) or "rcpt-oneshot-2",
                        ledger_path=ledger,
                        policy_path=policy,
                    )
                    self.assertEqual(res2["status"], "unchanged")
                    self.assertEqual(len(sent), 1)

                # 4. Pause then remove leaves 0 subscriptions and no duplicates
                self.assertEqual(watcher_tool.execute_path(wdb, "a" * 64, '{"action":"pause","id":"qa-ts-oneshot"}')["status"], "paused")
                self.assertEqual(watcher_tool.execute_path(wdb, "a" * 64, '{"action":"remove","id":"qa-ts-oneshot"}')["status"], "removed")
                self.assertEqual(watcher_tool.execute_path(wdb, "a" * 64, '{"action":"list"}')["watchers"], [])
                with closing(outbound_bus.connect(ledger)) as ldb:
                    count = ldb.execute("SELECT count(*) FROM outbound_message").fetchone()[0]
                    self.assertEqual(count, 1)
