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
                with patch("assistant_cli.turn_preview.copilot_terms",
                           lambda day: public_brief.copilot_terms(day, unavailable)):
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
        print("Plan terms: failed question queued once; original batch confirmed; same-second correction"
              " consumed separately; CLI and owner preview withdrew the old allowance.")


if __name__ == "__main__":
    main()
