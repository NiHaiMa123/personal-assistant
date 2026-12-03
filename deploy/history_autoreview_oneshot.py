"""End-to-end synthetic check for automatic authorized-history retrospective review."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timezone

from assistant_cli import conversation_evidence as evidence
from assistant_cli import history_autoreview as auto
from assistant_cli import knowledge_answer, knowledge_queue as queue, knowledge_replay as replay
from assistant_cli.public_brief import fetch_release, release_evidence


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        env = dict(os.environ, XDG_STATE_HOME=folder)
        cli = [sys.executable, "-B", "-m"]
        def run(module, *args, data=None, code=0):
            result = subprocess.run([*cli, "assistant_cli."+module, *map(str, args)],
                input=json.dumps(data, ensure_ascii=False).encode() if data is not None else None,
                env=env, capture_output=True)
            assert result.returncode == code, (module, result.stderr.decode())
            return json.loads(result.stdout) if result.stdout else None

        now = int(time.time()) - 2
        topic, version = "合成护盾机制", "v2"
        missing_topic = "合成空缺机制"
        retry_topic = "合成恢复机制"
        grant = run("conversation_evidence", "grant", "private-project", "private-channel",
            "--since", now-60, "--until", now+900, "--retention", 600,
            "--pair", topic, version, "--pair", missing_topic, "v1", "--pair", retry_topic, "v1")["grant"]
        private_db = root/"personal-assistant"/"conversation.sqlite3"
        public_db = root/"queue.sqlite"
        catalog = root/"catalog.json"
        assert private_db.is_file()

        def record(reference, item_topic=topic, item_version=version, signal="first_topic", observed=None):
            return {"reference": reference, "summary": "私有原文细节", "observed": now if observed is None else observed,
                    "topic": item_topic, "version": item_version, "signal": signal}
        def source(item_topic, item_version, kind, finding, url, published=None):
            return {"topic": item_topic, "version": item_version, "kind": kind,
                    "published": now if published is None else published, "url": url, "finding": finding}
        def autoreview(rows=(), pair=None, code=0):
            catalog.write_text(json.dumps(list(rows), ensure_ascii=False), encoding="utf-8")
            args = ["--private-db", private_db, "--knowledge-db", public_db, "--catalog", catalog]
            if pair:
                args.extend(["--pair", *pair])
            return run("history_autoreview", *args, code=code)

        first = record("private-first")
        assert run("conversation_evidence", "ingest", grant, data=first)["status"] == "recorded"
        assert run("conversation_evidence", "ingest", grant, data=first)["status"] == "already_recorded"
        community_link = "https://www.bilibili.com/video/BV0000000000/?p=1&t=2"
        result = autoreview([source(topic, version, "community", "社区线索：吸收一次", community_link)],
                            pair=(topic, version))
        assert (result["transferred"], result["review"]["status"], result["review"]["assessment"]) == \
            (1, "community_only", "community_clue")
        assert "private-first" not in json.dumps(result) and "private-project" not in json.dumps(result)

        correction = record("private-correction", signal="correction")
        assert run("conversation_evidence", "ingest", grant, data=correction)["status"] == "recorded"
        official = "https://docs.github.com/en/copilot/get-started/plans"
        result = autoreview([source(topic, version, "official", "已证实事实：吸收两次", official, now+1)],
                            pair=(topic, version))
        assert (result["review"]["status"], result["review"]["assessment"]) == ("confirmed", "confirmed_fact")

        missing = record("private-missing", missing_topic, "v1", "missing_source")
        assert run("conversation_evidence", "ingest", grant, data=missing)["status"] == "recorded"
        result = autoreview([], pair=(missing_topic, "v1"))
        assert (result["review"]["status"], result["review"]["assessment"]) == ("missing_source", "unverified_mechanism")

        # A transient public-source failure does not acknowledge the frozen batch.
        retry_record = record("private-retry", retry_topic, "v1", "correction")
        assert run("conversation_evidence", "ingest", grant, data=retry_record)["status"] == "recorded"
        with closing(sqlite3.connect(private_db, timeout=10)) as private, \
                closing(sqlite3.connect(public_db, timeout=10)) as public:
            evidence.init(private)
            replay.init(public)
            ticks = [now+2]
            clock = lambda: ticks[0]
            def failing(*_):
                raise OSError("synthetic public source timeout")
            failed = auto.run_once(private, public, failing, clock=clock)
            assert failed["review"]["status"] == "retry_pending"
            leased = public.execute("""SELECT e.evidence_id,e.job_id FROM knowledge_evidence e
                JOIN knowledge_job j ON j.id=e.job_id WHERE j.completed IS NULL""").fetchall()
            assert len(leased) == 1
            results_before = public.execute("SELECT count(*) FROM knowledge_result").fetchone()[0]
            ticks[0] += queue.LEASE_SECONDS
            recovered_rows = [source(retry_topic, "v1", "official", "恢复后已证实", official)]
            recovered = auto.run_once(private, public, lambda *_: recovered_rows, clock=clock)
            assert (recovered["review"]["topic"], recovered["review"]["assessment"]) == (retry_topic, "confirmed_fact")
            assert public.execute("SELECT count(*) FROM knowledge_result").fetchone()[0] == results_before + 1
            answer = knowledge_answer.answer(public, (retry_topic, "v1"), ticks[0])
            assert answer["assessment"] == "confirmed_fact" and "恢复后已证实" in answer["text"]

        assert run("conversation_evidence", "revoke", grant)["revoked"] is True
        assert run("conversation_evidence", "ingest", grant, data=first, code=1)["status"] == "inactive"
        with closing(sqlite3.connect(public_db)) as public:
            dump = "\n".join(public.iterdump())
            for private in ("private-", "私有原文细节", "private-project", "private-channel", grant):
                assert private not in dump
            evidence_count = public.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0]
            assert evidence_count == 4, evidence_count
        if "--public" in sys.argv[1:]:
            public_topic = "Codex 稳定版公开核验"
            public_grant = run("conversation_evidence", "grant", "private-project", "public-channel",
                "--since", now-60, "--until", now+900, "--retention", 600,
                "--pair", public_topic, "latest")["grant"]
            item = record("private-public-release", public_topic, "latest", "official_update")
            assert run("conversation_evidence", "ingest", public_grant, data=item)["status"] == "recorded"
            checked = datetime.now(timezone.utc)
            tag, url, published = release_evidence(fetch_release("codex"), checked, "codex")
            result = autoreview([source(public_topic, "latest", "official", tag, url, int(published.timestamp()))],
                                pair=(public_topic, "latest"))
            assert (result["transferred"], result["review"]["status"], result["review"]["assessment"], result["review"]["finding"]) ==                 (1, "confirmed", "confirmed_fact", tag)
            print("public-source check passed: GitHub stable release", tag)

        print("history-autoreview oneshot passed: automatic transfer, fact/clue/unverified categories,"
              " duplicate/revocation rejection, no private leakage and lease recovery")


if __name__ == "__main__":
    main()
