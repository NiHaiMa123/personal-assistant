import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from assistant_cli.reset_tool import execute


class ResetToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"reset.sqlite"
        self.now = 1000

    def call(self, obj):
        db = sqlite3.connect(self.path); self.addCleanup(db.close)
        return execute(db, json.dumps(obj), self.now)

    def post(self, n, statement, *, parent=None, summary="结论"):
        return {"url":f"https://x.com/thsottiaux/status/{n}","parent":parent,"product":"codex","cycle":"weekly",
                "statement":statement,"summary":summary,"observed":100+n,"expires":2000}

    def test_announcement_correction_withdrawal_query_and_parent_gap(self):
        first = self.call({"action":"record","post":self.post(1,"announcement")})
        self.assertEqual(first["current"]["phase"], "confirmed")
        answer = self.call({"action":"query","product":"codex","cycle":"weekly"})
        self.assertEqual(answer["current"]["sources"], ["https://x.com/thsottiaux/status/1"])
        correction = self.call({"action":"record","post":self.post(2,"correction",parent=first["current"]["sources"][0],summary="更正")})
        self.assertEqual(correction["current"]["phase"], "corrected")
        withdrawal = self.call({"action":"record","post":self.post(3,"withdrawal",parent=correction["current"]["sources"][0],summary="撤回")})
        self.assertEqual(withdrawal["current"]["phase"], "withdrawn")
        gap = self.call({"action":"record","post":self.post(9,"correction",parent="https://x.com/thsottiaux/status/8",summary="缺父")})
        self.assertGreaterEqual(gap["context_gaps"], 1)

    def test_validation(self):
        bad = self.post(1,"announcement") | {"private":"x"}
        with self.assertRaises(ValueError): self.call({"action":"record","post":bad})
        with self.assertRaises(ValueError): self.call({"action":"query","product":"codex","cycle":"weekly","raw":"x"})


if __name__ == "__main__":
    unittest.main()
