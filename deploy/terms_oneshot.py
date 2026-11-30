"""Run a synthetic failed plan lookup, queued recovery and later withdrawal."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from assistant_cli import knowledge_public, knowledge_queue, knowledge_terms, public_brief
from assistant_cli.__main__ import connect
from assistant_cli.turn_preview import prepare


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        db_path = root / "knowledge.sqlite"
        memory_path = root / "memory.sqlite"
        query = "Copilot Free 每月有多少次代码补全？"
        now = int(time.time()) - 10
        env = dict(os.environ, XDG_STATE_HOME=folder, LOCALAPPDATA=folder)
        cli = [sys.executable, "-B", "-m"]
        dialogue = [*cli, "assistant_cli.turn_preview", "fixture", "plans", "只看本地记录，" + query,
                    "--text", "--knowledge-db", str(db_path)]

        def unavailable():
            raise TimeoutError("fixture")

        def submit(now):
            with closing(connect(memory_path)) as memory, closing(sqlite3.connect(db_path)) as db:
                with patch("assistant_cli.knowledge_terms.check",
                           lambda product, day: public_brief.copilot_terms(day, unavailable)):
                    return prepare(memory, None, scope="fixture", topic="plans", query=query, now=now,
                                   allow_public=True, review_db=db, review_id="fixture-1", observed=now)

        assert submit(now)["review"] == "queued"
        assert submit(now)["review"] == "already_recorded"
        with closing(sqlite3.connect(db_path)) as db:
            def correction_during_lookup():
                with closing(sqlite3.connect(db_path)) as writer:
                    knowledge_queue.enqueue(writer, evidence_id="fixture-2", topic=knowledge_terms.PAIR[0],
                                            version=knowledge_terms.PAIR[1], signal="correction", observed=now)
                return public_brief.COPILOT_TERMS_DIGEST

            def run(when, checker):
                return knowledge_public.run_one(db, product=knowledge_terms.PRODUCT, clock=lambda: when, fetch=checker)

            assert run(now + 1, correction_during_lookup)["status"] == "confirmed"
            spoken = subprocess.check_output(dialogue, env=env).decode()
            assert "核验时" in spoken and "2,000" in spoken and public_brief.COPILOT_PLANS in spoken
            assert run(now + 2, lambda: "changed-fixture")["status"] == "terms_changed"
            assert run(now + 3, unavailable)["status"] == "idle"
            withdrawn = subprocess.check_output(dialogue, env=env).decode()
            assert "2,000" not in withdrawn and "待重新核验" in withdrawn

        bridge = [*cli, "assistant_cli.qq_memory", "--memory", str(memory_path),
                  "--receipts", str(root / "receipts.sqlite"), "--owner", "fixture", "--scope", "demo",
                  "--dialogue-session", "synthetic", "--knowledge-db", str(db_path)]
        event = dict(chat_scope="c2c", chat_id="fixture", user_id="fixture", message_id="one", content=query)
        reply = json.loads(subprocess.check_output(bridge, input=json.dumps(event).encode(), env=env))["preview"]
        assert reply == withdrawn.strip()

        cloud_query = "Google AI Pro 每月有多少云额度？"
        free_query = "Gemini Developer API 有免费层吗？"
        paths = []
        def read_document(host, path):
            paths.append((host, path))
            if host == "developers.google.com":
                raise TimeoutError("fixture")
            return public_brief.GEMINI_PRICING_DIGEST

        with closing(connect(memory_path)) as memory, closing(sqlite3.connect(db_path)) as db:
            def ask(question, key):
                return prepare(memory, None, scope="fixture", topic="plans", query=question, now=now,
                               allow_public=True, review_db=db, review_id=key, observed=now)
            with patch("assistant_cli.knowledge_terms.markdown_digest", read_document):
                for question in ("只看本地记录，" + cloud_query, "我这个月的 Google AI Pro 云额度还剩多少？",
                                 "请润色：" + free_query):
                    assert "public_answer" not in ask(question, "unused")
                assert not paths
                assert ask(cloud_query, "cloud-1")["review"] == "queued"
                assert ask(cloud_query, "cloud-1")["review"] == "already_recorded"
                free = ask(free_query, "free-1")["public_answer"]
                assert free["status"] == "confirmed" and free["source"] == public_brief.GEMINI_PRICING
                assert "可用地区" in free["text"] and "受用量限制" in free["text"]
                assert paths == [("developers.google.com", "/profile/help/benefits?hl=en")] * 2 + [
                    ("aistudio.google.com", "/docs/pricing")]
            assert knowledge_public.run_one(db, product="google-ai-pro", clock=lambda: now + 1,
                fetch=lambda: public_brief.GOOGLE_BENEFITS_DIGEST)["status"] == "confirmed"
            assert knowledge_public.enqueue_due(db, "google-ai-pro", now + 3, 1)
            def preview(question, message_id):
                payload = dict(event, message_id=message_id, content=question)
                return json.loads(subprocess.check_output(bridge, input=json.dumps(payload).encode(), env=env))["preview"]
            cloud = preview(cloud_query, "cloud-matched")
            assert "10 美元" in cloud and "须领取" in cloud and public_brief.GOOGLE_BENEFITS in cloud
            assert knowledge_public.run_one(db, product="google-ai-pro", clock=lambda: now + 3,
                fetch=lambda: "changed")["status"] == "terms_changed"
            cloud = preview(cloud_query, "cloud-withdrawn")
            assert "10 美元" not in cloud and "待重新核验" in cloud
            assert public_brief.GOOGLE_BENEFITS in cloud
            assert preview(free_query, "free-matched").endswith(public_brief.GEMINI_PRICING)
            assert preview(query, "copilot-unchanged") == withdrawn.strip()
        print("Plan terms: failed question queued once; original batch confirmed; same-second correction"
              " consumed separately; Google credits withdrawal preserved Gemini and Copilot history.")


if __name__ == "__main__":
    main()
