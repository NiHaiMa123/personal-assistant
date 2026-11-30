"""Review a permitted fictional game question from local history through a new session."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        env = dict(os.environ, XDG_STATE_HOME=folder)
        def run(module, *args, data=None, code=0):
            result = subprocess.run([sys.executable, "-B", "-m", "assistant_cli."+module, *map(str, args)],
                                    input=json.dumps(data).encode() if data is not None else None,
                                    env=env, capture_output=True)
            assert result.returncode == code, (module, result.stderr)
            return json.loads(result.stdout)

        now = int(time.time()) - 2
        queue = root/"queue.sqlite"
        topic, version = "虚构护盾机制", "v2"
        intake = "conversation_evidence"
        grant = run(intake, "grant", "private-project", "private-channel", "--since", now,
                    "--until", now+300, "--retention", 300, "--pair", topic, version)["grant"]
        record = dict(reference="private-reference", summary="private-summary", observed=now,
                      topic=topic, version=version, signal="source_conflict")
        assert run(intake, "ingest", grant, data=record | {"version": "v1"}, code=1)["status"] == "outside_scope"
        assert run(intake, "ingest", grant, data=record)["status"] == "recorded"
        assert run(intake, "ingest", grant, data=record)["status"] == "already_recorded"
        assert run(intake, "queue", grant, "--knowledge-db", queue)["processed"] == 1
        assert run(intake, "queue", grant, "--knowledge-db", queue)["processed"] == 0
        # A second authorized topic from a different workflow shares this queue.
        run("knowledge_queue", "--db", queue, "enqueue", "unrelated", "other", "v1", "correction", now)
        catalog = root/"catalog.json"
        worker = ("--db", queue, "--catalog", catalog, "--pair", topic, version)
        catalog.write_text("[]")
        assert run("knowledge_replay", *worker, code=2)["status"] == "missing_catalog_pair"
        def review(kind, finding, url):
            catalog.write_text(json.dumps([dict(topic=topic, version=version, published=now, kind=kind,
                                               finding=finding, url=url)]))
            return run("knowledge_replay", *worker)
        def answer():
            return run("turn_preview", "fixture", "game", "查知识 "+topic+" | "+version, "--knowledge-db", queue)["answer"]
        assert review("community", "吸收一次", "https://example.invalid/fixture-demo")["status"] == "community_only"
        assert "吸收一次" in answer()["text"]
        correction = record | {"reference": "private-correction", "signal": "correction"}
        assert run(intake, "ingest", grant, data=correction)["status"] == "recorded"
        assert run(intake, "queue", grant, "--knowledge-db", queue)["processed"] == 1
        assert answer()["status"] == "pending"
        assert run(intake, "revoke", grant)["revoked"]
        assert run(intake, "ingest", grant, data=record, code=1)["status"] == "inactive"
        official = "https://example.invalid/fixture-patch-notes"
        assert review("official", "吸收两次", official)["status"] == "confirmed"
        spoken = answer()
        assert "吸收两次" in spoken["text"] and "吸收一次" not in spoken["text"]
        assert spoken["citations"][0]["url"] == official
        with sqlite3.connect(queue) as db:
            assert db.execute("SELECT job_id FROM knowledge_evidence WHERE evidence_id='unrelated'").fetchone() == (None,)
            dump = "\n".join(db.iterdump())
            assert all(value not in dump for value in ("private-", grant))
        print("Version-bound history grant: wrong version rejected, replay deduplicated, official correction recalled,"
              " unrelated task untouched, private fields absent and revoked import refused.")


if __name__ == "__main__":
    main()
