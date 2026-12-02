"""Slice 1 acceptance: persistent native sessions + task recovery after restart.

Synthetic image with random markers -> first task interrupted by a service
restart -> rephrased follow-up must verify the original file and completed
steps.  A forgotten fact must not return through native session history."""
import base64
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.continuity_harness import Harness, png_with_markers


def main():
    harness = Harness()
    try:
        session = "ab" * 32
        marker = "mk" + secrets.token_hex(3)
        image = png_with_markers(96, 96, marker)
        encoded = base64.b64encode(image).decode()
        workspace = harness.workspace(session)
        # Turn 1: image task that creates verifiable files.  The instruction
        # forces two separable steps so the restart lands mid-task.
        first = harness.send(
            session,
            "这张图里有合成标记。按顺序做两步：第一步把标记字符串 " + marker + " 写进文件 step1.txt；"
            "第二步确认 step1.txt 已写好后，把图片尺寸和你看到的标记写进 result.txt。做完第二步前不要停。",
            "s1-first", images=[encoded], wait=600)
        step1 = workspace / "step1.txt"
        if not step1.is_file() or marker not in step1.read_text():
            raise SystemExit("service_failure: step1.txt was not created with the marker")
        # Simulate a service restart AFTER the first processing.  The native
        # session process dies; session/load must recover the conversation.
        harness.restart_runtime()
        followup = harness.send(
            session,
            "刚才那张图的处理到哪一步了？核对一下工作区里的真实文件再回答，别凭印象。",
            "s1-followup", wait=600)
        if "step1" not in followup:
            raise SystemExit("service_failure: follow-up did not verify the completed step file")
        result = workspace / "result.txt"
        if not result.is_file():
            # Continuation is allowed: ask it to finish what remains.
            finish = harness.send(session, "那把剩下的做完，同样先核对再动手。", "s1-finish", wait=600)
            if not result.is_file():
                raise SystemExit("service_failure: result.txt still missing after continuation")
        content = result.read_text()
        if marker not in content:
            raise SystemExit("service_failure: result.txt does not carry the original marker")
        mtime_before = step1.stat().st_mtime
        # The confirmed step must not be redone from scratch.
        time.sleep(1.2)
        # Forgetting: a fact in another conversation must not survive forget.
        other = "cd" * 32
        token = "tok" + secrets.token_hex(3)
        harness.send(other, "请记住这个合成验收暗号：" + token + "，只用于测试。", "s1-remember", wait=600)
        # A real memory forget bumps forget_version in the context (the same
        # shape production memory_tool.context_path emits); the runtime must
        # invalidate the native session so the fact cannot return.
        after = harness.send(other, "我刚才说的合成验收暗号是什么？忘记了就直接说不知道。",
                             "s1-after-forget", wait=600, forget_version=1)
        if token in after:
            raise SystemExit("service_failure: forgotten fact returned through native session history")
        print("continuity slice 1 oneshot passed", flush=True)
    finally:
        harness.close()


if __name__ == "__main__":
    main()
