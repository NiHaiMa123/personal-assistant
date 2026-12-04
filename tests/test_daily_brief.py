from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from assistant_cli.daily_brief import publish, read_current, validate_report
from assistant_cli.qq_chat import Conversation
from assistant_cli.public_brief import BEIJING


class DailyBriefTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=BEIJING)
        self.body = "12/01 AI 早报（北京时间）\n\n今日要点\n已核对官方条款\n"

    def test_publish_is_atomic_regular_and_readback_uses_today_only(self):
        source = self.root/"public.md"
        target = self.root/"qq"/"latest.md"
        source.write_text(self.body, encoding="utf-8")
        size = publish(source, target, self.now)
        self.assertEqual(size, len(self.body.encode()))
        self.assertEqual(read_current(target, self.now), self.body.strip())
        self.assertFalse(target.is_symlink())
        self.assertEqual(oct(target.stat().st_mode & 0o777), "0o640")
        self.assertFalse((self.root/"qq"/".latest.tmp").exists())

    def test_stale_oversize_invalid_and_linked_reports_are_rejected(self):
        source = self.root/"public.md"
        target = self.root/"latest.md"
        source.write_text("11/30 AI 早报（北京时间）\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            publish(source, target, self.now)
        self.assertFalse(target.exists())
        source.write_text("12/01 AI 早报（北京时间）\n" + "x" * 70000, encoding="utf-8")
        with self.assertRaises(ValueError):
            publish(source, target, self.now)
        source.write_text(self.body, encoding="utf-8")
        linked = self.root/"linked.md"
        os.symlink(source, linked)
        with self.assertRaises(OSError):
            publish(linked, target, self.now)
        self.assertIsNone(read_current(self.root/"missing.md", self.now))
        target.write_text("12/01 AI 早报\n", encoding="utf-8")
        self.assertIsNone(read_current(target, self.now))

    def test_validate_is_byte_bounded(self):
        with self.assertRaises(ValueError):
            validate_report((self.body + "x" * 70000).encode(), self.now)

    def test_owner_tool_reads_only_the_published_daily_brief(self):
        chat = Conversation(self.root/"no-cli", self.root/"public.sqlite")
        with patch("assistant_cli.qq_chat.daily_brief.read_current", return_value=None):
            missing = chat.tool("a" * 64, "brief", "")
        self.assertIn("没有可读取的已发布日报", missing)
        with patch("assistant_cli.qq_chat.daily_brief.read_current", return_value=self.body.strip()):
            self.assertEqual(chat.tool("a" * 64, "brief", ""), self.body.strip())


if __name__ == "__main__":
    unittest.main()
