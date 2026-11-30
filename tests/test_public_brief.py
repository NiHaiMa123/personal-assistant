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
from unittest.mock import Mock, call, patch

from assistant_cli import public_brief as brief


class PublicBriefTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "latest.md"
        self.read_document = Mock(return_value="changed fixture")
        self.read_article = Mock(return_value="changed fixture")
        self.db = sqlite3.connect(self.root / "brief.sqlite")
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 11, 30, 8, 30, tzinfo=brief.BEIJING)
        self.release = dict(tag_name="fiction-1", html_url="https://github.com/openai/codex/releases/tag/fiction-1",
                            published_at=self.now.isoformat(), draft=False, prerelease=False)

    def fixture_offers(self, day, check):
        return brief.public_offers(day, check, read_document=self.read_document, read_article=self.read_article)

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
        same = self.fixture_offers(today, lambda: brief.COPILOT_TERMS_DIGEST)
        brief.collect(self.db, self.now, lambda: self.release, offers=same)
        brief.publish(self.db, self.target, self.now)
        self.assertIn("2,000 次代码补全", self.target.read_text(encoding="utf-8"))
        changed = self.fixture_offers(today, lambda: "different")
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
        offers = self.fixture_offers(later.date(), lambda: brief.COPILOT_TERMS_DIGEST)
        self.assertEqual([o.plan for o in offers if o.status(later.date()) == "current"], ["GitHub Copilot Free"])
        text = brief.render(later, "fixture", self.fixture_offers(later.date(), unavailable))
        self.assertIn("本次未能读取官方套餐文档", text)
        self.assertNotIn("2,000 次代码补全", text)
        self.assertIn("待重新核验", text)
        same_day = brief.render(self.now, "fixture")
        self.assertIn("每百万输入 token 2 美元", same_day)
        self.assertLess(same_day.index("每百万输入"), same_day.index("免费调用额度"))
        self.assertNotIn("每百万输入 token 2 美元", brief.render(self.now + timedelta(days=1), "fixture"))

    def test_google_terms_are_checked_independently_and_pricing_fetched_once(self):
        day = self.now.date()
        def check(benefits, pricing):
            def read(host, path):
                answer = pricing if host == "aistudio.google.com" else benefits
                if isinstance(answer, Exception):
                    raise answer
                return answer
            fetch = Mock(side_effect=read)
            offers = brief.public_offers(day, lambda: "changed", read_document=fetch, read_article=self.read_article)
            self.assertCountEqual(fetch.call_args_list, [call("developers.google.com", "/profile/help/benefits?hl=en"),
                                                         call("aistudio.google.com", "/docs/pricing")])
            return offers
        good = check(brief.GOOGLE_BENEFITS_DIGEST, brief.GEMINI_PRICING_DIGEST)
        brief.collect(self.db, self.now, lambda: self.release, offers=good)
        for offer in good:
            if offer.source_status == "matched":
                self.assertEqual(offer.checked, day)
        for benefits, pricing, retained in (
                ("different terms", brief.GEMINI_PRICING_DIGEST, {brief.GEMINI_PRICING}),
                (brief.GOOGLE_BENEFITS_DIGEST, TimeoutError(), {brief.GOOGLE_BENEFITS})):
            with self.subTest(retained=retained):
                offers = check(benefits, pricing)
                later = self.now + timedelta(minutes=1)
                self.assertEqual(brief.collect(self.db, later, lambda: {}, offers=offers), "partial")
                brief.publish(self.db, self.target, later)
                body = self.target.read_text(encoding="utf-8")
                for o in good:
                    if o.source_status == "matched":
                        self.assertEqual(o.benefit in body, o.url.partition("#")[0] in retained)
                        self.assertIn(o.url, body.splitlines())
        tomorrow = self.now + timedelta(days=1)
        self.assertNotIn("Gemini 4 Carbon", brief.render(tomorrow, "fixture", good))

    def test_only_reviewed_published_jetbrains_articles_refresh_the_student_pack(self):
        day = self.now + timedelta(days=8)
        def student_pack():
            return next(o for o in self.fixture_offers(day.date(), lambda: "changed") if o.url == brief.JETBRAINS_PACK)
        self.read_article.side_effect = brief.JETBRAINS_ARTICLES.__getitem__
        self.assertEqual(student_pack().checked, day.date())
        for key in brief.JETBRAINS_ARTICLES:
            with self.subTest(article=key):
                self.read_article.side_effect = lambda k: "changed" if k == key else brief.JETBRAINS_ARTICLES[k]
                offer = student_pack()
                self.assertEqual(offer.source_status, "changed")
                self.assertEqual(offer.review_urls, (f"https://sales.jetbrains.com/hc/en-gb/articles/{key}",))
                body = brief.render(day, "fixture", [offer])
                self.assertIn(offer.review_urls[0], body)
                self.assertNotIn(offer.benefit, body)
                self.assertNotIn(offer.conditions, body)
        self.read_article.side_effect = TimeoutError
        self.assertEqual(student_pack().source_status, "unavailable")
        article = dict(id=7, locale="en-gb", draft=False, title="Synthetic", body="<p>Example</p>")
        for override in ({"draft": True}, {"locale": "fr"}, {"id": 8}, {"body": None}):
            with patch.object(brief, "read_terms", return_value=json.dumps({"article": article | override})):
                with self.assertRaises(ValueError):
                    brief.jetbrains_digest(7)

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
