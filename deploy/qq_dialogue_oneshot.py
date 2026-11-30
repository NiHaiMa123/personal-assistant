"""Run one offline conversation through fresh CLI processes using only synthetic state."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import knowledge_public, knowledge_queue, knowledge_replay
from assistant_cli.__main__ import connect, remember


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        memory, claims, knowledge = (root / name for name in ("memory.sqlite", "claims.sqlite", "public.sqlite"))
        now = int(time.time())
        params = dict(scope="demo", kind="fact", key="集合时间", source="虚构日程")
        command = [sys.executable, "-B", "-m", "assistant_cli.qq_memory", "--memory", str(memory),
                   "--receipts", str(claims), "--owner", "fixture", "--scope", "demo",
                   "--dialogue-session", "demo-session", "--knowledge-db", str(knowledge)]

        def message(mid, text, **fields):
            event = dict(chat_scope="c2c", chat_id="fixture", user_id="fixture", message_id=mid, content=text)
            output = subprocess.check_output(command, input=json.dumps(event | fields).encode())
            return json.loads(output)["preview"]

        with closing(connect(memory)) as db:
            old = remember(db, **params, value="08:30，暂定", now=now-30)
        assert message("one", "集合时间？", chat_scope="group") is None
        assert message("hello", "你好").startswith("你好。")
        assert message("hello", "你好") is None
        first = message("one", "集合时间？")
        assert first == f"暂定 08:30 集合。\n记录 {old} · 虚构日程"
        with closing(connect(memory)) as db:
            new = remember(db, **params, value="09:00，已确认", now=now-10)
        correction = message("two", "跟之前有变化吗？")
        assert correction == f"现在是 09:00，已确认。原先暂定 08:30。\n记录 {new} · 虚构日程\n记录 {old} · 虚构日程"
        assert message("two", "跟之前有变化吗？") is None
        with closing(sqlite3.connect(knowledge)) as db:
            knowledge_replay.init(db)
            topic, version = knowledge_public.RELEASE_PAIRS["gemini-cli"]
            knowledge_queue.enqueue(db, evidence_id="fixture", topic=topic, version=version, signal="missing_source", observed=10)
            url = "https://github.com/google-gemini/gemini-cli/releases/tag/v0-fixture"
            row = dict(tag_name="v0-fixture", draft=False, prerelease=False, html_url=url, published_at="1970-01-01T00:00:03Z")
            assert knowledge_public.run_one(db, fetch=lambda: row, clock=lambda: 20, product="gemini-cli")["status"] == "confirmed"
        version_reply = message("three", "这次别联网，Gemini CLI 最新稳定版是多少？")
        assert "核验时" in version_reply and version_reply.endswith(url)
        assert "告诉我名称" in message("four", "跟之前有变化吗？")
        print(first)
        print(correction)
        print(version_reply)
        print("oneshot passed: owner recall, corrected follow-up, duplicate suppression and offline release lookup")


if __name__ == "__main__":
    main()
