import base64
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest

from assistant_cli.agent_runtime import Runtime
from assistant_cli.provider_print import extract_output, flatten_blocks

SESSION = "b" * 64

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
prompt = sys.stdin.read()
n = 0
while True:
    try:
        path = "prompt-%d.txt" % n
        if not os.path.exists(path): break
        n += 1
    except Exception: break
open(path, "w").write(prompt)
open("argv.json", "w").write(json.dumps(sys.argv[1:]))
if "sleepprobe" in prompt:
    time.sleep(20)
print(json.dumps({"type":"assistant","message":{"content":[{"type":"text","text":"fake answer workspace="+os.environ.get("PA_AGENT_WORKSPACE","")+" owner="+os.environ.get("PA_OWNER_SESSION","")}]}}), flush=True)
'''


def install_fake(directory, name):
    path = Path(directory) / name
    path.write_text(FAKE, encoding="utf-8")
    path.chmod(0o755)
    return path


class PrintProviderTests(unittest.TestCase):
    def fake_path_env(self, directory):
        install_fake(directory, "claude")
        install_fake(directory, "codex")
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = str(directory) + os.pathsep + old
        self.addCleanup(lambda: os.environ.__setitem__("PATH", old))

    def test_claude_end_to_end_workspace_env_images_and_repeat_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.fake_path_env(Path(tmp) / "bin" if False else Path(tmp))
            runtime = Runtime(Path(tmp) / "state")
            self.addCleanup(runtime.close)
            workspace = runtime.workspace(SESSION)
            (workspace / ".assistant-provider").write_text("claude", encoding="utf-8")
            first = runtime.submit(SESSION, "first request", "{}", message_id="first-1")
            self.assertIn("fake answer", first)
            self.assertIn(str(workspace), first)
            self.assertIn(SESSION, first)
            second = runtime.submit(SESSION, "second request", "{}", message_id="second-1")
            self.assertIn("fake answer", second)
            prompts = sorted(workspace.glob("prompt-*.txt"))
            self.assertGreaterEqual(len(prompts), 2)
            self.assertIn("按需 Skills", prompts[0].read_text(encoding="utf-8"))
            self.assertIn("按需 Skills", prompts[1].read_text(encoding="utf-8"))
            argv = json.loads((workspace / "argv.json").read_text(encoding="utf-8"))
            self.assertIn("--output-format", argv)

    def test_cancel_reaps_running_provider_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.fake_path_env(Path(tmp))
            runtime = Runtime(Path(tmp) / "state")
            self.addCleanup(runtime.close)
            workspace = runtime.workspace(SESSION)
            (workspace / ".assistant-provider").write_text("codex", encoding="utf-8")
            result = {}
            thread = threading.Thread(target=lambda: result.setdefault("answer", runtime.submit(
                SESSION, "sleepprobe cancel me", "{}", message_id="sleep-1")), daemon=True)
            thread.start()
            deadline = time.time() + 5
            native = runtime.native(SESSION, "exec")
            while time.time() < deadline and not (native.client and native.client.proc):
                time.sleep(0.05)
            self.assertIsNotNone(native.client.proc)
            proc = native.client.proc
            reply = runtime.control(SESSION, "cancel")
            self.assertIn("已停止", reply)
            deadline = time.time() + 4
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll())
            thread.join(timeout=5)

    def test_flatten_blocks_writes_workspace_image_and_extracts_json_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = base64.b64encode(b"\x89PNGfake").decode()
            text = flatten_blocks([{"type": "text", "text": "look"},
                                   {"type": "image", "data": png, "mimeType": "image/png"}], tmp)
            self.assertIn("provider-input/image-", text)
            matches = list((Path(tmp) / "provider-input").glob("image-*.png"))
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].read_bytes(), b"\x89PNGfake")
        line = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "visible"}]}})
        self.assertEqual(extract_output(line)[0], "visible")


if __name__ == "__main__":
    unittest.main()
