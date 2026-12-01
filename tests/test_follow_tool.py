import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from assistant_cli import knowledge_public, knowledge_queue, knowledge_replay
from assistant_cli.follow_tool import execute_paths
from assistant_cli.qq_chat import Conversation


class FollowToolTests(unittest.TestCase):
    def test_cross_session_correction_pending_display_and_token_bound_seen(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, knowledge = root/"state.sqlite", root/"knowledge.sqlite"
            now = 100
            pair = knowledge_public.RELEASE_PAIRS["gemini-cli"]

            def row(tag):
                return {"tag_name": tag, "html_url": f"https://github.com/google-gemini/gemini-cli/releases/tag/{tag}",
                        "published_at": "1970-01-01T00:01:00Z", "draft": False, "prerelease": False}

            def seed(eid, signal="missing_source"):
                db = sqlite3.connect(knowledge); knowledge_replay.init(db)
                knowledge_queue.enqueue(db, evidence_id=eid, topic=pair[0], version=pair[1], signal=signal, observed=10)
                db.close()

            def review(tag):
                db = sqlite3.connect(knowledge); knowledge_replay.init(db)
                result = knowledge_public.run_one(db, fetch=lambda: row(tag), product="gemini-cli", clock=lambda: now)
                db.close()
                self.assertEqual(result["status"], "confirmed")

            seed("baseline"); review("v1")
            base = {"scope":"owner-c2c", "topic":"助理项目", "product":"gemini-cli"}
            followed = execute_paths(json.dumps({"action":"follow", **base}), state, knowledge, now)
            self.assertEqual((followed["status"], followed["baseline"]), ("following", "v1"))

            seed("release-correction", "official_update"); review("v2")
            # A fresh state/knowledge connection is the cross-session QQ view.
            pending = execute_paths(json.dumps({"action":"pending","scope":"owner-c2c","topic":"助理项目"}), state, knowledge, now)
            self.assertEqual(len(pending["items"]), 1)
            item = pending["items"][0]
            self.assertEqual(item["tag"], "v2")
            self.assertIn("上次看的是 v1", item["text"])
            self.assertIn("https://github.com/google-gemini/gemini-cli/releases/tag/v2", item["citations"][0]["url"])

            stale = execute_paths(json.dumps({"action":"seen", **base, "token":"0"*64}), state, knowledge, now)
            self.assertEqual(stale["status"], "stale")
            seen = execute_paths(json.dumps({"action":"seen", **base, "token":item["token"]}), state, knowledge, now)
            self.assertEqual(seen["status"], "seen")
            again = execute_paths(json.dumps({"action":"pending","scope":"owner-c2c","topic":"助理项目"}), state, knowledge, now)
            self.assertEqual(again["items"], [])
            replayed = execute_paths(json.dumps({"action":"seen", **base, "token":item["token"]}), state, knowledge, now)
            self.assertEqual(replayed["status"], "stale")

    def test_unified_agent_receives_pending_public_change_and_stops_after_seen(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, knowledge = root/"state.sqlite", root/"knowledge.sqlite"
            now = 100
            pair = knowledge_public.RELEASE_PAIRS["gemini-cli"]
            def row(tag):
                return {"tag_name": tag, "html_url": f"https://github.com/google-gemini/gemini-cli/releases/tag/{tag}",
                        "published_at": "1970-01-01T00:01:00Z", "draft": False, "prerelease": False}
            def seed_review(eid, tag):
                db = sqlite3.connect(knowledge); knowledge_replay.init(db)
                knowledge_queue.enqueue(db, evidence_id=eid, topic=pair[0], version=pair[1], signal="official_update", observed=10)
                result = knowledge_public.run_one(db, fetch=lambda: row(tag), product="gemini-cli", clock=lambda: now)
                db.close(); self.assertEqual(result["status"], "confirmed")
            seed_review("base", "v1")
            base = {"scope":"owner-c2c", "topic":"助理项目", "product":"gemini-cli"}
            execute_paths(json.dumps({"action":"follow", **base}), state, knowledge, now)
            seed_review("update", "v2")

            captured = []
            def fake_exchange(endpoint, data, timeout=55):
                captured.append(data)
                return "看到了"
            with patch.dict("os.environ", {"PA_OWNER_AGENT_SOCKET":"/unused", "PA_FOLLOW_STATE":str(state)}), \
                 patch("assistant_cli.qq_chat.exchange", fake_exchange):
                reply = Conversation("/bin/false", knowledge).reply("owner", "你好")
            self.assertEqual(reply, "看到了")
            followups = captured[0]["context"]["followups"]
            self.assertEqual(followups[0]["tag"], "v2")
            self.assertEqual(followups[0]["topic"], "助理项目")
            self.assertIn("token", followups[0])

            execute_paths(json.dumps({"action":"seen", **base, "token":followups[0]["token"]}), state, knowledge, now)
            captured.clear()
            with patch.dict("os.environ", {"PA_OWNER_AGENT_SOCKET":"/unused", "PA_FOLLOW_STATE":str(state)}), \
                 patch("assistant_cli.qq_chat.exchange", fake_exchange):
                Conversation("/bin/false", knowledge).reply("owner", "继续聊")
            self.assertNotIn("followups", captured[0]["context"])

    def test_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                execute_paths('{"action":"pending","raw":1}', Path(folder)/"state", Path(folder)/"knowledge", 1)


if __name__ == "__main__":
    unittest.main()
