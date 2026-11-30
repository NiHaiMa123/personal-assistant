"""Exchange a synthetic Windows subtitle review with one isolated VPS queue."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import caption_handoff, knowledge_queue, knowledge_replay
from assistant_cli.media_captions import MAX_SUBTITLES

BVID = "BV0000000000"
FINDING = "合成样例的开关已打开"


def send_fixture(command, archive):
    # The source SRT stays on the workstation. Only the constant fixture finding,
    # its validated timestamps and the remote claim can enter the SSH payload.
    raw = sys.stdin.buffer.read(MAX_SUBTITLES + 1)
    if len(raw) > MAX_SUBTITLES:
        raise ValueError("fixture subtitle too large")
    selected = caption_handoff.inspect(raw.decode("utf-8-sig"), BVID, 2, "交接样例")
    if [(r["second"], r["needs_visual"]) for r in selected["candidates"]] != [(2, False), (4, True)]:
        raise ValueError("expected the two synthetic subtitle cues at seconds 2 and 4")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(archive)
            proc.stdin.flush()
            line = proc.stdout.readline(8193)
            if not line or len(line) > 8192:
                raise ValueError("missing fixture claim")
            ticket = json.loads(line)
            envelope = caption_handoff.handoff(selected, ticket, BVID, 2, 1, [(2, FINDING)])
            proc.stdin.write(json.dumps(envelope).encode("ascii") + b"\n")
        finally:
            proc.stdin.close()
        for line in proc.stdout:
            sys.stdout.buffer.write(line)
        return proc.wait()


def main():
    with TemporaryDirectory() as tmp:
        path = Path(tmp)/"fixture.sqlite"
        pair = ("subtitle-fixture", "v1")
        now = int(time.time())
        with closing(sqlite3.connect(path)) as db:
            knowledge_replay.init(db)
            def add(eid):
                knowledge_queue.enqueue(db, evidence_id=eid, topic=pair[0], version=pair[1],
                                        signal="correction", observed=now)
            add("before")
            ticket = knowledge_queue.claim(db, pair=pair)
            print(json.dumps(ticket), flush=True)
            add("during")
            raw = sys.stdin.buffer.readline(65537)
            assert len(raw) <= 65536 and "交接样例" not in json.dumps(json.loads(raw), ensure_ascii=False)
            receiver = [sys.executable, "-B", "-m", "assistant_cli.caption_review", "--db", str(path),
                        "--handoff-stdin"]
            def submit(data):
                return subprocess.run(receiver, input=data, capture_output=True)
            response = submit(raw)
            assert response.returncode == 0, response.stderr
            result = json.loads(response.stdout)
            assert result["status"] == "community_only" and result["finding"] == FINDING
            base = f"https://www.bilibili.com/video/{BVID}/?p=2&t="
            assert result["citations"][0]["url"] == base+"2" and result["visual_references"] == [base+"4"]
            next_ticket = knowledge_queue.claim(db, pair=pair)
            assert next_ticket["evidence_ids"] == ["during"]
            replay = submit(raw)
            assert replay.returncode == 1 and json.loads(replay.stdout)["status"] == "lost_claim"
            assert knowledge_queue.complete(db, token=next_ticket["token"], evidence_ids=["during"])
        print("Windows subtitle handoff: one reviewed finding and one visual pointer; replay left the new claim intact.")


if __name__ == "__main__":
    main()
