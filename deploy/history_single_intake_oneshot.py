"""Isolated owner-selected single-record intake, timer and fresh-readback drill."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import knowledge_replay
from assistant_cli.qq_chat import Conversation

PRIVATE_REF = "SYNTHETIC_PRIVATE_REFERENCE_NOT_FOR_PUBLIC"
PRIVATE_SUMMARY = "SYNTHETIC_PRIVATE_QUOTE_NOT_FOR_PUBLIC"


def run(command, *, input_bytes=None, cwd=None):
    result = subprocess.run(command, input=input_bytes, capture_output=True, cwd=cwd)
    assert result.returncode == 0, (command, result.stderr.decode())
    return result


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        private = root/"history-input"/"conversation.sqlite3"
        knowledge = root/"knowledge.sqlite"
        catalog = root/"catalog.json"
        now = int(time.time())
        topic, version = "bilibili-ebike-caption", "BV1y8Eu6EExD-p1"
        with sqlite3.connect(knowledge) as db:
            knowledge_replay.init(db)
        item = json.dumps({"reference": PRIVATE_REF, "summary": PRIVATE_SUMMARY,
                           "observed": now - 120, "signal": "first_topic"}).encode()
        intake_cmd = [sys.executable, "-m", "assistant_cli.history_single_intake", "--input", str(private),
                      "--topic", topic, "--version", version, "--since", str(now - 180),
                      "--retention-seconds", "900", "--grant-seconds", "1200"]
        first = run(intake_cmd, input_bytes=item)
        assert json.loads(first.stdout)["status"] == "recorded"
        duplicate = run(intake_cmd, input_bytes=item)
        assert json.loads(duplicate.stdout)["status"] == "already_recorded"
        for output in (first.stdout, first.stderr, duplicate.stdout, duplicate.stderr):
            assert PRIVATE_REF.encode() not in output and PRIVATE_SUMMARY.encode() not in output

        timer_cmd = [sys.executable, "-m", "assistant_cli.history_review_timer", "--input", str(private),
                     "--knowledge-db", str(knowledge)]
        pending = json.loads(run(timer_cmd).stdout)
        assert (pending["transferred"], pending["reviewed"]) == (1, 0)
        catalog.write_text(json.dumps([{"topic": topic, "version": version, "kind": "community",
            "published": now - 100, "url": "https://www.bilibili.com/video/BV1y8Eu6EExD/?p=1&t=36",
            "finding": "公开平台字幕提到改装成后驱电动车"}], ensure_ascii=False), encoding="utf-8")
        reviewed = json.loads(run([*timer_cmd, "--catalog", str(catalog)]).stdout)
        assert reviewed["result"] == "community_only"
        query = json.dumps({"action": "query", "topic": topic, "version": version}, ensure_ascii=False)
        fresh = json.loads(Conversation("/bin/false", knowledge).tool("fresh-qq-style-session", "knowledge", query))
        assert fresh["status"] == "community_only" and fresh["assessment"] == "community_clue"
        assert "公开平台字幕提到改装成后驱电动车" in fresh["text"] and "北京时间" in fresh["text"]
        with sqlite3.connect(knowledge) as db:
            public_dump = "\n".join(db.iterdump())
        assert PRIVATE_REF not in public_dump and PRIVATE_SUMMARY not in public_dump
        assert str(private) not in public_dump and "history-input" not in public_dump

        service = Path("deploy/systemd/pa-qq-history-review.service").read_text()
        timer = Path("deploy/systemd/pa-qq-history-review.timer").read_text()
        assert "/var/lib/pa-qq-chat/history-input/conversation.sqlite3" in service
        assert "PrivateNetwork=yes" in service and "OnCalendar=*:0/15" in timer
        shaped = root/"pa-qq-history-review.service"
        shaped.write_text(service.replace("@CODE@", str(Path.cwd())), encoding="utf-8")
        run(["systemd-analyze", "verify", str(shaped), "deploy/systemd/pa-qq-history-review.timer"])
    print("history-single-intake oneshot passed: one bounded owner-selected item, dedup, no-source pending,"
          " community review, fresh timestamped readback, private-text isolation and real service shape")


if __name__ == "__main__":
    main()
