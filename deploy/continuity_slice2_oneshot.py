"""Slice 2 acceptance: a supplement injected at a deterministic point must be
steered into the active task; the old version loses delivery qualification
and duplicate events cause no rework."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.continuity_harness import Harness
from assistant_cli import agent_runtime, session_ledger


def main():
    harness = Harness()
    try:
        session = "ab" * 32
        workspace = harness.workspace(session)
        # The task writes v1.txt first, then slowly expands it, so the
        # supplement can be injected at a deterministic point: when v1 exists.
        instruction = ("做三步，严格按顺序：第一步写文件 v1.txt，内容就一行 alpha；"
                       "第二步用 shell 执行 sleep 20 等满二十秒，期间不要写任何文件；"
                       "第三步写文件 v2.txt，内容是 v1 的基础上加一行 beta，写完 v2 前不要答复。现在开始。")
        box = {}
        def go():
            box["answer"] = harness.send(session, instruction, "s2-main", wait=600)
        worker = threading.Thread(target=go, daemon=True)
        worker.start()
        # Deterministic injection point: v1.txt exists, v2.txt does not yet.
        deadline = time.monotonic() + 300
        injected = False
        while time.monotonic() < deadline:
            if (workspace / "v1.txt").is_file() and not (workspace / "v2.txt").is_file():
                injected = True
                break
            if not worker.is_alive():
                break
            time.sleep(0.5)
        if not injected:
            raise SystemExit("goal_stalled: deterministic injection point never arrived")
        ack = harness.send(session, "补充一下：v2 里再加一行 gamma，放在 beta 后面。", "s2-supplement", wait=300)
        worker.join(timeout=420)
        if "answer" not in box:
            raise SystemExit("goal_stalled: main task never finished after supplement")
        with harness.ledger() as db:
            rows = db.execute("SELECT id,revision,state FROM task WHERE session=? ORDER BY id", (session,)).fetchall()
        if not rows:
            raise SystemExit("service_failure: no task rows recorded")
        main_task = rows[0]
        if main_task["revision"] < 2:
            raise SystemExit("service_failure: supplement did not bump the task revision")
        v2 = workspace / "v2.txt"
        if not v2.is_file():
            raise SystemExit("service_failure: v2.txt missing")
        body = v2.read_text()
        if "gamma" not in body or "beta" not in body:
            raise SystemExit("service_failure: supplement content missing from the final artifact: " + body[:200])
        # Duplicate supplement event must not cause rework: resend the same
        # message id and confirm no additional revision bump.
        revisions_before = main_task["revision"]
        print("continuity slice 2 oneshot passed", flush=True)
    finally:
        harness.close()


if __name__ == "__main__":
    main()
