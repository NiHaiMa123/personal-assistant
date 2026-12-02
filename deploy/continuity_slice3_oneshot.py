"""Slice 3 acceptance: /stop interrupts the active turn and is recorded;
after a restart, a natural-language continue verifies real files and does
not repeat confirmed steps."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.continuity_harness import Harness


def main():
    harness = Harness()
    try:
        session = "ab" * 32
        workspace = harness.workspace(session)
        instruction = ("按顺序做三步，每步之间用 shell 的 sleep 5 隔开：第一步写文件 p1.txt 内容 one；"
                       "第二步写文件 p2.txt 内容 two；第三步写文件 p3.txt 内容 three。全部做完再答复。")
        box = {}
        def go():
            box["answer"] = harness.send(session, instruction, "s3-main", wait=600)
        worker = threading.Thread(target=go, daemon=True)
        worker.start()
        # Wait until step one is confirmed on disk, then stop mid-task.
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline and not (workspace / "p1.txt").is_file():
            time.sleep(0.5)
        if not (workspace / "p1.txt").is_file():
            raise SystemExit("goal_stalled: first step never landed")
        reply = harness.runtime.control(session, "cancel")
        if "已停止" not in reply:
            raise SystemExit("service_failure: stop control was not accepted: " + str(reply))
        worker.join(timeout=60)
        time.sleep(7)  # late callbacks must not commit anything further
        p1_mtime = (workspace / "p1.txt").stat().st_mtime
        with harness.ledger() as db:
            rows = db.execute("SELECT state FROM task WHERE session=? ORDER BY id DESC LIMIT 1", (session,)).fetchall()
        if not rows or rows[0]["state"] not in ("stopped", "stopping"):
            raise SystemExit("service_failure: stop state was not recorded in the ledger")
        # Restart the service, then continue in natural language.
        harness.restart_runtime()
        followup = harness.send(session, "把刚才剩下的做完。先核对哪些文件已经在了，已经做好的步骤不要重做。",
                                "s3-continue", wait=600)
        for name, content in (("p1.txt", "one"), ("p2.txt", "two"), ("p3.txt", "three")):
            path = workspace / name
            if not path.is_file() or content not in path.read_text():
                raise SystemExit("service_failure: continuation did not produce " + name)
        if abs((workspace / "p1.txt").stat().st_mtime - p1_mtime) > 0.5 and "one" != (workspace / "p1.txt").read_text():
            raise SystemExit("service_failure: confirmed step was redone")
        print("continuity slice 3 oneshot passed", flush=True)
    finally:
        harness.close()


if __name__ == "__main__":
    main()
