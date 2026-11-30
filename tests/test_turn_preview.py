from pathlib import Path
from datetime import datetime
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import unittest

from assistant_cli.__main__ import connect, forget, remember
from assistant_cli.context import encode
from assistant_cli.profile import packet, record
from assistant_cli.turn_preview import answer_text, prepare
from assistant_cli.public_brief import BEIJING
from assistant_cli import public_brief


class DialogueTurnTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.memory = connect(Path(folder.name) / "fixture.sqlite")
        self.addCleanup(self.memory.close)
        self.profiles = connect(Path(folder.name) / "profile.sqlite")
        self.addCleanup(self.profiles.close)

    def put(self, value, **fields):
        args = dict(scope="play", topic="星图", attribute="preference", status="confirmed",
                    source="fixture-owner", now=10)
        return record(self.profiles, value=value, **(args | fields))

    def turn(self, *, now=20, **fields):
        args = dict(scope="play", topic="星图", query="早报是什么时候？", intent="factual",
                    explicit_search=False, asks_no_search=False, needs_current=False,
                    uncertain_fact=False, sensitive=True)
        return prepare(self.memory, self.profiles, now=now, **(args | fields))

    def test_project_turn_uses_current_fact_and_only_explicit_profile(self):
        self.put("用中文")
        latest = self.put("用英文", now=12)
        self.put("没学过", attribute="knowledge_boundary", status="candidate", now=18)
        self.put("其他项目", scope="other")
        self.put("其他主题", topic="星盘")
        for kind, value in (("alias", "早报|日报"), ("fact", "八点半")):
            remember(self.memory, scope="play", kind=kind, key="生成时间", value=value,
                     source="fixture", now=10)
        turn = self.turn()
        self.assertEqual([r["id"] for r in turn["profile"]["entries"]], [latest])
        self.assertEqual([r["value"] for r in turn["memory"]["evidence"]], ["八点半"])
        self.assertTrue(turn["plan"]["search"])
        self.assertNotIn("早报是什么时候", encode(turn))
        self.assertFalse(self.turn(asks_no_search=True)["plan"]["search"])
        self.assertFalse(self.turn(intent="greeting")["plan"]["search"])

    def test_shortened_expiry_no_revival_and_profile_budget(self):
        first = self.put("固定偏好", expires=40)
        second = self.put("固定偏好", now=12, expires=22)
        self.assertNotEqual(first, second)
        self.assertEqual(self.turn(now=22)["profile"]["entries"], [])
        self.put("字" * 500, attribute="habit")
        self.put("短兴趣", attribute="interest")
        result = packet(self.profiles, scope="play", topic="星图", now=23)
        self.assertLessEqual(len(encode(result).encode()), 1200)
        self.assertEqual([entry["attribute"] for entry in result["entries"]], ["interest"])
        self.assertEqual(result["omitted"], 1)
        self.assertEqual(forget(self.profiles, scope="play", kind="confirmed.preference", key="星图"), 2)
        self.assertEqual([r["value"] for r in self.turn(now=13)["profile"]["entries"]], ["短兴趣"])

    def test_public_lookup_never_receives_the_private_query_and_honors_no_search(self):
        source = Mock(return_value={"tag_name": "demo", "draft": False, "prerelease": False,
            "html_url": "https://github.com/openai/codex/releases/tag/demo", "published_at": "1970-01-01T00:00:01Z"})
        turn = self.turn(query="私有路径里的 Codex 最新版", release_lookup=source)
        source.assert_called_once_with()
        self.assertEqual(turn["public_answer"]["source"], source.return_value["html_url"])
        self.assertIn("1970-01-01", turn["public_answer"]["text"])
        source.reset_mock()
        self.assertNotIn("public_answer", self.turn(asks_no_search=True, release_lookup=source))
        source.assert_not_called()
        source.side_effect = TimeoutError()
        self.assertEqual(self.turn(release_lookup=source)["public_answer"]["status"], "unverified")

    def test_short_memory_answer_correction_and_abstention_share_original_evidence(self):
        params = dict(scope="play", kind="fact", key="集合", source="fixture")
        old = remember(self.memory, **params, value="九点，暂定", now=5)
        new = remember(self.memory, **params, value="八点半，已确认", now=10)
        short = self.turn(intent="recall", query="集合时间")["answer"]
        self.assertEqual(short["text"], "八点半，已确认")
        changed = self.turn(intent="recall_change", query="集合时间跟以前有变化吗？")["answer"]
        self.assertIn("九点，暂定", changed["text"])
        self.assertEqual([r["id"] for r in changed["citations"]], [new, old])
        self.assertEqual(self.turn(intent="recall", query="到账了吗")["answer"]["citations"], [])

    def test_plain_questions_choose_scoped_current_previous_and_as_of_versions(self):
        def stamp(day, hour):
            return int(datetime(2026, 11, day, hour, tzinfo=BEIJING).timestamp())
        params = dict(scope="play", kind="fact", key="集合时间", source="虚构备注")
        old = remember(self.memory, **params, value="九点，暂定", now=stamp(28, 4))
        new = remember(self.memory, **params, value="八点半，确认", now=stamp(29, 15))
        for query, ids in (
                ("集合时间？", [new]), ("集合时间原来是几点？", [old]),
                ("集合时间跟之前有变化吗？", [new, old]),
                ("昨天 14:00 当时记的集合时间是几点？", [old]),
                ("2026年11月29日下午3点时记的集合时间？", [new])):
            with self.subTest(query=query):
                result = self.turn(intent=None, query=query, now=stamp(30, 9))
                self.assertEqual([r["id"] for r in result["answer"]["citations"]], ids)
                self.assertIn("虚构备注", answer_text(result))
        for query in ("昨天记的集合时间？", "昨天14:00和15:00的集合时间？", "2026-11-31 14:00 集合时间？",
                      "2026-12-30 14:00 集合时间？", "昨天 14:00 UTC 的集合时间？"):
            result = self.turn(intent=None, query=query, now=stamp(30, 9))
            self.assertFalse(result["answer"]["citations"])
            self.assertNotIn("memory", result)
        self.assertFalse(self.turn(intent=None, query="集合时间？", scope="other")["answer"]["citations"])

    def test_preferred_short_answers_keep_qualifiers_dates_and_source_order(self):
        from deploy.dialogue_samples import samples
        short, release, correction = samples()
        self.assertEqual(short[2:], ("暂定 08:30 集合。", ["记录 1 · 模拟日程"]))
        self.assertEqual(release[2], "Gemini CLI 最新稳定版是 v0.0.0-fixture，发布于北京时间 2026-11-26。")
        self.assertEqual(correction[2:], ("现在是 09:00，已确认。原先暂定 08:30。",
                                          ["记录 2 · 模拟更正", "记录 1 · 模拟日程"]))

    def test_dated_and_conditional_time_quotes_remain_verbatim(self):
        params = dict(scope="play", kind="fact", key="集合时间", source="虚构日程")
        now = int(datetime(2026, 11, 30, 9, tzinfo=BEIJING).timestamp())
        old = remember(self.memory, **params, value="08:30，暂定", now=now-7200)
        value = "09:00，已确认（雨天顺延一小时）"
        new = remember(self.memory, **params, value=value, now=now)
        def ask(query):
            return self.turn(intent=None, query=query, now=now)["answer"]
        dated = ask("2026年11月30日上午8点时记的集合时间？")
        self.assertEqual(dated["text"], "北京时间 2026-11-30 08:00，当时记的是“08:30，暂定”。")
        self.assertEqual(dated["citations"][0]["id"], old)
        self.assertEqual(ask("集合时间？")["text"], value)
        changed = ask("集合时间跟之前有变化吗？")
        self.assertEqual(changed["text"], f"现在记的是“{value}”。之前记的是“08:30，暂定”。")
        self.assertEqual([r["id"] for r in changed["citations"]], [new, old])

    def test_automatic_public_route_requires_permission_and_whole_supported_question(self):
        source = {"tag_name": "demo", "draft": False, "prerelease": False,
                  "html_url": "https://github.com/google-gemini/gemini-cli/releases/tag/demo",
                  "published_at": "1970-01-01T00:00:01Z"}
        q = "Gemini CLI 最新稳定版是多少？"
        with patch("assistant_cli.turn_preview.fetch_release", return_value=source) as fetch:
            self.turn(intent=None, query=q)
            for query in ("这次别联网，" + q, "只看本地记录 " + q, "Gemini CLI 上次查到的版本是多少？",
                          "请改写“" + q + "”", "我装的 Gemini CLI 是什么版本？",
                          "Gemini CLI 最新版修复了什么？", "Codex 和 Gemini CLI 哪个更好？", "你好"):
                self.turn(intent=None, query=query, allow_public=True)
            fetch.assert_not_called()
            result = self.turn(intent=None, query=q, allow_public=True)
            fetch.assert_called_once_with("gemini-cli")
            self.assertIn(source["html_url"], answer_text(result))

    def test_chinese_opt_out_also_applies_to_explicit_cli_signals(self):
        fetch = Mock(side_effect=AssertionError)
        result = self.turn(query="别上网，Codex 的最新版本是多少？", release_lookup=fetch,
                           explicit_search=True, intent="factual")
        self.assertFalse(result["plan"]["search"])
        fetch.assert_not_called()

    def test_public_plan_question_requires_generic_wording_and_network_permission(self):
        query = "Copilot Free 每月有多少次代码补全？"
        with patch("assistant_cli.knowledge_terms.check") as lookup:
            for other in ("这次别联网，" + query, "我这个月的 Copilot Free 还剩多少次代码补全？",
                          "请润色：" + query, query + " 我的账号是 fixture"):
                self.turn(intent=None, query=other, allow_public=True)
            self.turn(intent=None, query=query)
            mismatch = self.turn(intent=None, query=query, allow_public=True, release_product="codex")
            self.assertEqual(mismatch["status"], "source_mismatch")
            lookup.assert_not_called()
            for status, digest in (("confirmed", public_brief.COPILOT_TERMS_DIGEST),
                                   ("unverified", "modified"), ("unverified", TimeoutError())):
                checker = Mock(side_effect=digest) if isinstance(digest, Exception) else Mock(return_value=digest)
                lookup.side_effect = lambda product, day: public_brief.copilot_terms(day, checker)
                answer = self.turn(intent=None, query=query, allow_public=True)["public_answer"]
                checker.assert_called_once_with()
                self.assertEqual(answer["status"], status)
                self.assertEqual(answer["source"], public_brief.COPILOT_PLANS)
                self.assertEqual("2,000" in answer["text"], status == "confirmed")
                self.assertEqual("未通过组织或企业" in answer["text"], status == "confirmed")

    def test_plain_cli_reads_alias_without_printing_other_context(self):
        with TemporaryDirectory() as tmp:
            env = {**os.environ, "LOCALAPPDATA": tmp, "XDG_STATE_HOME": tmp, "PYTHONIOENCODING": "utf-8"}
            folder = Path(tmp) / "personal-assistant"
            folder.mkdir()
            db = connect(folder / "assistant.sqlite3")
            try:
                for kind, value in (("alias", "早报"), ("fact", "早上八点半，暂定")):
                    remember(db, scope="demo", kind=kind, key="生成时间", value=value, source="虚构确认", now=1)
                remember(db, scope="other", kind="fact", key="生成时间", value="其他项目", source="其他来源", now=1)
            finally:
                db.close()
            run = subprocess.run([sys.executable, "-m", "assistant_cli.turn_preview", "demo", "日程",
                                  "早报时间？", "--text"], capture_output=True, env=env,
                                 encoding="utf-8", check=True)
            self.assertEqual(run.stdout.strip().splitlines(), ["早上八点半，暂定", "记录 2 · 虚构确认"])
