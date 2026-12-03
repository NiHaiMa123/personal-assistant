"""Synthetic system drill from one approved caption entry to fresh-session knowledge readback."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import bilibili_caption_review as bridge, knowledge_replay
from assistant_cli.qq_chat import Conversation

BVID = "BV1y8Eu6EExD"
RAW_CAPTION = "合成标记开关已开启"
VISUAL_CAPTION = "看画面，这个位置有变化"
REVIEWED = "作者在合成样例里称开关已经开启"


def run(command, *, input_bytes=None):
    result = subprocess.run(command, input=input_bytes, capture_output=True)
    assert result.returncode == 0, (command, result.stderr.decode())
    return result


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        knowledge = root/"knowledge.sqlite"
        topic, version = "合成字幕机制", "v1"
        now = int(time.time())
        with sqlite3.connect(knowledge) as db:
            knowledge_replay.init(db)

        approval = json.dumps({"approval_id": "owner-synthetic-0001", "topic": topic,
            "version": version, "bvid": BVID, "part": 1, "observed": now - 120,
            "expires": now + 1800}, ensure_ascii=False).encode()
        approve_cmd = [sys.executable, "-B", "-m", "assistant_cli.bilibili_caption_queue",
                       "approve", "--db", str(knowledge)]
        approved = json.loads(run(approve_cmd, input_bytes=approval).stdout)
        assert approved["status"] == "approved" and "approval_id" not in approved
        duplicate = json.loads(run(approve_cmd, input_bytes=approval).stdout)
        assert duplicate["status"] == "already_approved"

        worker_cmd = [sys.executable, "-B", "-m", "assistant_cli.bilibili_caption_queue",
                      "run", "--db", str(knowledge)]
        queued = json.loads(run(worker_cmd).stdout)
        assert (queued["status"], queued["enqueued"], queued["bvid"], queued["part"]) == ("enqueued", 1, BVID, 1)
        waiting = json.loads(run(worker_cmd).stdout)
        assert (waiting["status"], waiting["enqueued"]) == ("caption_review_pending", 0)

        catalog = root/"catalog.json"
        catalog.write_text(json.dumps([{"topic": topic, "version": version, "kind": "community",
            "published": now - 90, "url": "https://community.example.invalid/synthetic",
            "finding": "未经字幕复核的目录结论"}], ensure_ascii=False), encoding="utf-8")
        automatic = json.loads(run([sys.executable, "-B", "-m", "assistant_cli.knowledge_replay",
            "--db", str(knowledge), "--catalog", str(catalog), "--pair", topic, version]).stdout)
        assert automatic["status"] == "idle"
        with sqlite3.connect(knowledge) as db:
            assert db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0] == 0
            assert db.execute("SELECT job_id FROM knowledge_evidence").fetchone() == (None,)

        claim = json.loads(run([sys.executable, "-B", "-m", "assistant_cli.knowledge_queue",
            "--db", str(knowledge), "claim", "--pair", topic, version]).stdout)
        assert claim["evidence_ids"] == [approved["evidence_id"]]
        ticket = {key: claim[key] for key in ("topic", "version", "token", "evidence_ids")}

        source = {"status": "ok", "published": now - 100,
                  "excerpts": [{"second": 8, "text": RAW_CAPTION},
                               {"second": 12, "text": VISUAL_CAPTION}]}
        previewed = bridge.evidence(BVID, 1, collect=lambda *_: source)
        cues = previewed["cues"]
        def doc_for(cue):
            return {"bvid": BVID, "part": 1, "ticket": ticket,
                    "reviewed": [{"second": cue["second"], "excerpt_sha256": cue["excerpt_sha256"],
                                  "reviewed_summary": REVIEWED}]}
        visual_doc = doc_for(cues[1])
        correct_doc = doc_for(cues[0])
        with sqlite3.connect(knowledge) as db:
            visual = bridge.review(db, visual_doc, preview=lambda *_: previewed)
            assert visual["status"] == "stale_or_visual_cue"
            changed_source = {"status": "ok", "published": now - 100,
                              "excerpts": [{"second": 8, "text": "字幕内容已经改变"},
                                           {"second": 12, "text": VISUAL_CAPTION}]}
            changed = bridge.evidence(BVID, 1, collect=lambda *_: changed_source)
            stale = bridge.review(db, correct_doc, preview=lambda *_: changed)
            assert stale["status"] == "stale_or_visual_cue"
            assert db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0] == 0
            reviewed = bridge.review(db, correct_doc, preview=lambda *_: previewed)
            assert (reviewed["status"], reviewed["assessment"]) == ("community_only", "community_clue")
            def no_fetch(*_):
                raise AssertionError("completed caption review fetched again")
            assert bridge.review(db, correct_doc, preview=no_fetch)["status"] == "lost_claim"
            assert db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0] == 1

        query = json.dumps({"action": "query", "topic": topic, "version": version}, ensure_ascii=False)
        fresh = json.loads(Conversation("/bin/false", knowledge).tool("fresh-qq-style-session", "knowledge", query))
        assert (fresh["status"], fresh["assessment"]) == ("community_only", "community_clue")
        assert REVIEWED in fresh["text"] and "北京时间" in fresh["text"]
        citation, = fresh["citations"]
        assert citation["kind"] == "community"
        assert citation["url"] == f"https://www.bilibili.com/video/{BVID}/?p=1&t=8"

        with sqlite3.connect(knowledge) as db:
            public_dump = "\n".join(db.iterdump())
        assert RAW_CAPTION not in public_dump and VISUAL_CAPTION not in public_dump
        assert all(token not in public_dump for token in ("auth_key", "buvid", "SESSDATA", "history-input"))

        service = Path("deploy/systemd/pa-bilibili-caption-review.service").read_text()
        timer = Path("deploy/systemd/pa-bilibili-caption-review.timer").read_text()
        assert "assistant_cli.bilibili_caption_queue run" in service
        assert "PrivateNetwork=yes" in service and "SyslogIdentifier=pa-bilibili-caption-review" in service
        assert "bilibili_caption_review" not in service and "history-input" not in service
        assert "OnCalendar=*:0/15" in timer
        shaped = root/"pa-bilibili-caption-review.service"
        shaped.write_text(service.replace("@CODE@", str(Path.cwd())), encoding="utf-8")
        run(["systemd-analyze", "verify", str(shaped), "deploy/systemd/pa-bilibili-caption-review.timer"])
    print("bilibili-caption-queue oneshot passed: explicit approval, one-item timer intake,"
          " automatic-catalog isolation, visual/fingerprint refusal, operator-only community write"
          " and fresh-session readback")


if __name__ == "__main__":
    main()
