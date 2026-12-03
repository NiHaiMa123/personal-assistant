import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from assistant_cli.brief_offer_addendum import MARK, add, collect
from assistant_cli.public_brief import BEIJING, COPILOT_FREE, OFFERS


class OfferAddendumTest(unittest.TestCase):
    def test_preserves_existing_report_and_does_not_repeat(self):
        with TemporaryDirectory() as temp:
            cache, report = (Path(temp)/n for n in ("state.json","latest.md"))
            now = datetime(2026,12,3,8,30,tzinfo=BEIJING)
            body = "12/03 AI 早报（北京时间）\n优惠与额度\n• 既有条目\n模型与工具\n• 保留原消息\n"
            report.write_text(body)
            self.assertFalse(add(report, cache, now))
            good = lambda d: [replace(COPILOT_FREE,checked=d,source_status="matched"), OFFERS[-1]]
            out = collect(cache, now, good)
            self.assertEqual(len(out["entries"]),1)
            self.assertTrue(add(report,cache,now))
            rendered=report.read_text()
            self.assertIn("保留原消息",rendered)
            self.assertIn("2,000",rendered)
            self.assertNotIn("Carbon",rendered)
            self.assertLess(rendered.index(MARK),rendered.index("模型与工具"))
            self.assertFalse(add(report,cache,now))
            self.assertFalse(add(report,cache,now+timedelta(days=1)))
            self.assertEqual(collect(cache,now+timedelta(days=1),good)["entries"],[])
            result = collect(cache,now+timedelta(days=2),
                             lambda d:[replace(COPILOT_FREE,source_status="changed")])
            self.assertIn("旧数字不引用", result["entries"][0])
            self.assertNotIn("2,000", result["entries"][0])

    def test_same_day_keeps_snapshot_and_rejects_stale_report(self):
        with TemporaryDirectory() as temp:
            cache, report = (Path(temp)/n for n in ("state.json","latest.md"))
            now = datetime(2026,12,3,8,30,tzinfo=BEIJING)
            result = collect(cache,now,lambda d:[replace(COPILOT_FREE,source_status="unavailable")])
            self.assertIn("不沿用旧数字",result["entries"][0])
            self.assertEqual(collect(cache,now,lambda d:self.fail("should not refetch")),result)
            report.write_text("12/02 AI 早报（北京时间）\n")
            with self.assertRaises(ValueError):
                add(report,cache,now)
