from dataclasses import replace
from datetime import datetime, timedelta
import json
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import public_brief as brief


class PublicBriefTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "latest.md"
        self.db = sqlite3.connect(self.root / "brief.sqlite")
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 11, 30, 8, 30, tzinfo=brief.BEIJING)
        self.release = dict(tag_name="fiction-1", html_url="https://github.com/openai/codex/releases/tag/fiction-1",
                            published_at=self.now.isoformat(), draft=False, prerelease=False)

    def test_publish_and_health_across_beijing_deadline(self):
        self.assertEqual(brief.collect(self.db, self.now, lambda: self.release), "ok")
        brief.publish(self.db, self.target, self.now)
        self.assertIn("Codex 稳定版 fiction-1", self.target.read_text(encoding="utf-8"))
        next_day = self.now + timedelta(days=1)
        self.assertEqual(brief.health(self.db, self.target, next_day - timedelta(minutes=1)), "ok")
        with self.assertRaises(ValueError):
            brief.health(self.db, self.target, next_day)
        before = self.target.read_bytes()
        with self.assertRaises(ValueError):
            brief.publish(self.db, self.target, next_day)
        self.assertEqual(before, self.target.read_bytes())
        self.target.write_bytes(b"truncated")
        with self.assertRaises(ValueError):
            brief.health(self.db, self.target, self.now)

    def test_failed_source_cannot_overwrite_good_report_or_make_old_offer_fresh(self):
        brief.collect(self.db, self.now, lambda: self.release)
        later = self.now + timedelta(hours=1)
        self.assertEqual(brief.collect(self.db, later, lambda: {}), "partial")
        self.assertEqual(brief.publish(self.db, self.target, later), "ok")
        text = brief.render(later + timedelta(days=8), "synthetic", [
            brief.OFFERS[0], replace(brief.OFFERS[1], ends=self.now.date())])
        self.assertIn("待重新核验", text)
        self.assertNotIn("Google Cloud credits", text)
        for label in ("套餐", "地区", "条件", "截止", "核对日", "https://"):
            self.assertIn(label, text)

    def test_partial_report_and_invalid_or_old_release_metadata(self):
        def offline():
            raise TimeoutError()
        self.assertEqual(brief.collect(self.db, self.now, offline), "partial")
        self.assertEqual(brief.publish(self.db, self.target, self.now), "partial")
        self.assertEqual(brief.health(self.db, self.target, self.now), "partial")
        for fields in ({"prerelease": True}, {"draft": True}, {"tag_name": "x\ny"},
                       {"html_url": "https://example.invalid/fake"},
                       {"published_at": (self.now + timedelta(seconds=1)).isoformat()}):
            with self.assertRaises(ValueError):
                brief.release_line(self.release | fields, self.now)
        self.assertIn("未见新的", brief.release_line(self.release, self.now + timedelta(days=8)))

    def test_vendor_document_change_withdraws_old_limit_even_if_release_source_fails(self):
        today = self.now.date()
        same = brief.public_offers(today, lambda: brief.COPILOT_TERMS_DIGEST)
        brief.collect(self.db, self.now, lambda: self.release, offers=same)
        brief.publish(self.db, self.target, self.now)
        self.assertIn("2,000 次代码补全", self.target.read_text(encoding="utf-8"))
        changed = brief.public_offers(today, lambda: "different")
        later = self.now + timedelta(minutes=1)
        self.assertEqual(brief.collect(self.db, later, lambda: {}, offers=changed), "partial")
        brief.publish(self.db, self.target, later)
        text = self.target.read_text(encoding="utf-8")
        self.assertIn("fiction-1", text)
        self.assertIn("官方套餐文档已有变动", text)
        self.assertNotIn("2,000 次代码补全", text)
        brief.collect(self.db, self.now, lambda: self.release, offers=same)
        brief.publish(self.db, self.target, later)
        self.assertEqual(self.target.read_text(encoding="utf-8"), text)

    def test_per_source_freshness_and_date_limited_price(self):
        def unavailable():
            raise TimeoutError()
        later = self.now + timedelta(days=8)
        offers = brief.public_offers(later.date(), lambda: brief.COPILOT_TERMS_DIGEST)
        self.assertEqual([o.plan for o in offers if o.status(later.date()) == "current"], ["GitHub Copilot Free"])
        text = brief.render(later, "fixture", brief.public_offers(later.date(), unavailable))
        self.assertIn("本次未能读取官方套餐文档", text)
        self.assertNotIn("2,000 次代码补全", text)
        self.assertIn("待重新核验", text)
        same_day = brief.render(self.now, "fixture")
        self.assertIn("每百万输入 token 2 美元", same_day)
        self.assertLess(same_day.index("每百万输入"), same_day.index("免费调用额度"))
        self.assertNotIn("每百万输入 token 2 美元", brief.render(self.now + timedelta(days=1), "fixture"))

    def test_large_asset_inventory_is_bounded_and_excluded_from_the_report(self):
        release = self.release | {"assets": [{"name": "asset-metadata" * 26_000}]}
        stream = io.BytesIO(json.dumps(release).encode())
        self.assertGreater(len(stream.getbuffer()), 256 * 1024)
        line = brief.release_line(brief.read_release(stream), self.now)
        self.assertNotIn("asset-metadata", line)
        with self.assertRaisesRegex(ValueError, "too large"):
            brief.read_release(io.BytesIO(b" " * (brief.MAX_INPUT + 1)))

    def test_clean_directory_cli_collect_publish_health(self):
        path = self.root / "fixture.json"
        path.write_text(json.dumps(self.release | {"published_at": "2020-01-01T00:00:00Z"}))
        state = self.root / "standalone"
        cmd = [sys.executable, "-m", "assistant_cli.public_brief", "--state-dir", str(state)]
        for args in (["collect", "--release-file", str(path)], ["publish"], ["health"]):
            result = subprocess.run(cmd + args, check=True, capture_output=True)
            self.assertEqual(json.loads(result.stdout)["status"], "ok")
        self.assertTrue((state / "latest.md").is_file())
