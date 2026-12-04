import tempfile
import types
import unittest
from pathlib import Path

from assistant_cli.agent_runtime import Runtime, format_skill_index, load_skill_index

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = [
    "memory-and-profile",
    "reminders-and-schedules",
    "brief-and-offers",
    "knowledge-and-search",
    "resets-and-subtitles",
    "file-delivery-and-workspace",
    "project-goal-and-ops",
    "dynamic-watchers",
]


class SkillIndexTests(unittest.TestCase):
    def test_all_seven_skill_documents_are_indexed(self):
        skills = load_skill_index(ROOT)
        self.assertEqual([skill["name"] for skill in skills], sorted(EXPECTED))
        self.assertEqual({skill["name"] for skill in skills}, set(EXPECTED))
        for skill in skills:
            self.assertTrue(skill["trigger"], skill)
            self.assertTrue((ROOT / skill["path"]).is_file(), skill)
            self.assertTrue(skill["path"].endswith("/SKILL.md"), skill)

    def test_index_contains_no_skill_bodies_or_tool_schemas(self):
        index = format_skill_index(ROOT)
        for name in EXPECTED:
            self.assertIn(f"`{name}`", index)
            self.assertIn(f"agent/skills/{name}/SKILL.md", index)
        for detail in ('"action":"write"', "source_message_id", '"action":"record"', "bilibili_subtitles BV号"):
            self.assertNotIn(detail, index)

    def test_core_prompt_is_slim_and_details_live_in_skills(self):
        core = (ROOT / "agent/assistant.md").read_text(encoding="utf-8")
        self.assertIn("按需 Skills", core)
        for detail in ('"action":"write"', "source_message_id", "bilibili_subtitles BV号 分P"):
            self.assertNotIn(detail, core)
        memory = (ROOT / "agent/skills/memory-and-profile/SKILL.md").read_text(encoding="utf-8")
        subtitles = (ROOT / "agent/skills/resets-and-subtitles/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("source_message_id", memory)
        self.assertIn("bilibili_subtitles BV号 分P", subtitles)

    def test_runtime_injects_index_only_when_priming_a_native_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(Path(tmp) / "agent-state")
            self.addCleanup(runtime.close)
            session = "a" * 64
            workspace = runtime.workspace(session)
            native = types.SimpleNamespace(primed=False, native_id="fake-native")
            row = {"id": 1, "session": session, "message": "你好", "context": "{}"}
            first = runtime.build_blocks(row, {}, workspace, native, 1)[-1]["text"]
            self.assertIn("按需 Skills", first)
            self.assertIn("memory-and-profile", first)
            self.assertNotIn('"action":"write"', first)
            self.assertTrue(native.primed)
            second = runtime.build_blocks(row, {}, workspace, native, 1)[-1]["text"]
            self.assertNotIn("按需 Skills", second)
            self.assertNotIn("agent/skills/memory-and-profile/SKILL.md", second)


if __name__ == "__main__":
    unittest.main()
