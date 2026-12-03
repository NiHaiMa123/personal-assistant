"""Test bounded public-data handoff; never sends QQ."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import gemini_reset_bridge as bridge, gemini_reset_monitor as capture

NOW = 1796274000
PID = "2128471047281861120"
URL = "https://x.com/_mohansolo/status/" + PID


class GeminiBridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "capture.sqlite"
        self.file = Path(tmp.name) / "public.json"
        self.t = datetime.fromtimestamp(NOW, tz=timezone.utc)
        self.legacy = sqlite3.connect(":memory:")
        self.addCleanup(self.legacy.close)
        self.legacy.execute("CREATE TABLE alerts(id text primary key, status text not null, observed text not null)")
        self.legacy.execute("INSERT INTO alerts VALUES('baseline','initialized','fixture')")

    def packet(self, kind="confirmed", url=URL, at=NOW - 40, observed=NOW - 30):
        return {"schema": 1, "generated": NOW, "capture": NOW, "events": [[kind, url, at, observed]]}

    def integrate(self, rows, packet=None, activation=None):
        self.file.write_text(json.dumps(packet or self.packet()))
        return bridge.integrate(self.legacy, rows, now=self.t,
                                activation=activation or str(NOW-60), path=self.file)

    def test_public_projection_excludes_body_and_older_story_phases(self):
        with closing(sqlite3.connect(self.source)) as db:
            capture.init_schema(db)
            with db:
                db.execute("INSERT INTO gemini_monitor_meta VALUES('last_success',?)", (str(NOW),))
                for i, stage in enumerate(("hint", "confirmed")):
                    url = URL if i else URL[:-1] + "1"
                    db.execute("INSERT INTO gemini_monitor_post VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (url, "x1", "https://geminireset.com/resets/test/", "_mohansolo", NOW-40,
                         "sha", stage, "RAW", "PRIVATE", "root", NOW-30, NOW-30))
                    db.execute("""INSERT INTO gemini_monitor_outbox
                        (fingerprint,story_key,assessment,summary,source_url,detail_url,linkage,created,status)
                        VALUES(?,'x1',?,'GUARD',?,'archive','public-link',?,'pending')""",
                        (stage, stage, url, NOW-30))
                db.execute("INSERT INTO gemini_monitor_story VALUES(?,?,?,?,?,?,?,?,?)",
                    ("x1","confirmed","PRIVATE",URL,"archive","archive","[]","[]",NOW))
        self.assertEqual(bridge.export_snapshot(self.source, self.file, now=NOW), 1)
        raw = self.file.read_text()
        for secret in ("PRIVATE", "RAW", "GUARD", "public-link", "archive", "sha"):
            self.assertNotIn(secret, raw)
        self.assertEqual(bridge.load_snapshot(self.file, now=NOW)[0][:3], ("confirmed", "_mohansolo", PID))
        with self.assertRaises(ValueError):
            bridge.export_snapshot(self.source, self.file, now=NOW+2000)
        self.assertEqual(self.file.read_text(), raw)

    def test_merge_reuses_legacy_keys_keeps_tibo_and_blocks_historical_backfill(self):
        ordinary = ("987", "credits", self.t, {})
        legacy = (PID, "gemini", self.t, {"tier": "confirmed"})
        original = [ordinary, legacy]
        self.assertEqual(self.integrate(original, activation=str(NOW)), original)
        self.assertEqual(self.integrate(original, self.packet(at=NOW-20000)), original)
        rows = self.integrate(original)
        self.assertEqual(rows[0], ordinary)
        self.assertEqual(rows[1][0:2], (PID, "gemini-verified"))
        self.assertIn("原帖确认", bridge.render(rows[1]))
        self.assertNotIn("https:", bridge.render(rows[1]))

    def test_hint_to_confirmation_and_correction_use_distinct_keys(self):
        hint = self.integrate([], self.packet("hint"))[0]
        self.assertEqual(hint[0], "hint:" + PID)
        self.legacy.execute("INSERT INTO alerts VALUES(?,?,?)", (hint[0], "not-confirmed", "fixture"))
        self.assertEqual(self.integrate([])[0][0], PID)
        self.legacy.execute("INSERT INTO alerts VALUES(?,?,?)", (PID, "dispatch-attempted", "fixture"))
        self.assertEqual(self.integrate([hint], self.packet("hint")), [])
        self.assertEqual(self.integrate([(hint[0], "gemini", self.t, {})], self.packet("hint")), [])
        self.assertEqual(self.integrate([], self.packet("corrected"))[0][0], "gemini:corrected:" + PID)

    def test_malformed_snapshot_leaves_legacy_send_path_intact(self):
        original = [("123", "reset", self.t, {})]
        for packet in (self.packet(url="https://evil.test/_mohansolo/status/" + PID),
                       self.packet(url=URL+"?unsafe=1"), self.packet(kind="untrusted"),
                       self.packet(observed=NOW+120), self.packet() | {"capture": NOW-2000}):
            with self.subTest(packet=packet):
                self.assertIs(self.integrate(original, packet), original)
        self.file.write_bytes(b" " * (bridge.MAX_BYTES+1))
        with self.assertRaises(ValueError):
            bridge.load_snapshot(self.file, now=NOW)
        link = self.file.with_name("symlink")
        link.symlink_to(self.file)
        with self.assertRaises(OSError):
            bridge.load_snapshot(link, now=NOW)
