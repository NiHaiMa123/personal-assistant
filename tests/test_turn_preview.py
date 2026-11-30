from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
import unittest

from assistant_cli.__main__ import connect, forget, remember
from assistant_cli.context import encode
from assistant_cli.profile import packet, record
from assistant_cli.turn_preview import prepare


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
