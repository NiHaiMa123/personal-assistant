"""Verify public plan answers on fixed sources and withdraw a synthetic changed clause."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import knowledge_public, knowledge_queue, knowledge_terms
from assistant_cli.public_brief import (GEMINI_FREE, GOOGLE_PRO, JETBRAINS_ARTICLES, STUDENT_PACK, article_url)


def main():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "terms.sqlite"
        env = dict(os.environ, XDG_STATE_HOME=tmp)
        def ask(question, *, public=False):
            command = [sys.executable, "-B", "-m", "assistant_cli.turn_preview", "fixture", "plans",
                       question, "--knowledge-db", str(path)]
            if public:
                command.append("--public")
            return json.loads(subprocess.check_output(command, env=env))

        student = "JetBrains 学生包可以商用吗？"
        for product, question, offer in (("google-ai-pro", "Google AI Pro 每月有多少云额度？", GOOGLE_PRO),
                                         ("gemini-api-free", "Gemini Developer API 有免费层吗？", GEMINI_FREE),
                                         ("jetbrains-student", student, STUDENT_PACK)):
            live = ask(question, public=True)["public_answer"]
            assert live["source"] == offer.url and live["status"] in ("confirmed", "unverified")
            assert (offer.benefit in live["text"]) == (live["status"] == "confirmed")
            if live["status"] == "confirmed":
                saved = ask("只看本地记录，" + question)["previous_public_check"]
                assert offer.benefit in saved["text"] and offer.conditions in saved["text"]
                assert saved["source"] == live["source"] and "核验时" in saved["text"]
                if product == "jetbrains-student":
                    assert {r["url"] for r in saved["citations"]} == {article_url(k) for k in JETBRAINS_ARTICLES}
            print(f"{product} official lookup: {live['status']}", flush=True)

        # Isolate the synthetic withdrawal from the authentic observations.
        path = Path(tmp) / "synthetic.sqlite"
        ask("只看本地记录，" + student)
        now = int(time.time()) - 3
        product = "jetbrains-student"
        topic, version = knowledge_terms.PAIRS[product]
        changed = next(iter(JETBRAINS_ARTICLES))
        with closing(sqlite3.connect(path)) as db:
            for when, signal, fetch in ((now, "missing_source", JETBRAINS_ARTICLES.__getitem__),
                                        (now+1, "correction", lambda k: "changed" if k == changed else JETBRAINS_ARTICLES[k])):
                knowledge_queue.enqueue(db, evidence_id=signal, topic=topic, version=version,
                                        signal=signal, observed=when)
                result = knowledge_public.run_one(db, product=product, fetch=fetch, clock=lambda: when)
                saved = ask("只看本地记录，" + student)["previous_public_check"]
                if signal == "missing_source":
                    assert result["status"] == "confirmed" and STUDENT_PACK.benefit in saved["text"]
                else:
                    assert result["status"] == "terms_changed" and STUDENT_PACK.benefit not in saved["text"]
                    assert saved["citations"] == [{"url": article_url(changed)}]
        print("Synthetic recheck: one changed article withdrew the conclusion and remained cited after restart.")


if __name__ == "__main__":
    main()
