"""Exercise owner decisions across message processes, starting with a legacy profile ledger."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from assistant_cli import profile
from assistant_cli.__main__ import connect


def main():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        state = root / "personal-assistant"
        state.mkdir()
        memory, private = state / "assistant.sqlite3", state / "profile.sqlite3"
        params = dict(scope="demo", topic="日报", attribute="preference")
        with closing(connect(memory)):
            pass
        with closing(connect(private)) as db:
            profile.record(db, **params, value="先列来源", status="confirmed", source="合成设置", now=10)
            candidate = profile.record(db, **params, value="先列日期", status="candidate", source="合成建议", now=20)
            db.execute("""CREATE TABLE profile_review(candidate INTEGER PRIMARY KEY, prior INTEGER,
                        token TEXT NOT NULL UNIQUE)""")
            db.execute("INSERT INTO profile_review VALUES(?,?,?)", (candidate, 1, "old-local-ticket"))
            db.commit()
            assert profile.decide(db, **params, token="old-local-ticket", decision="reject")["status"] == "rejected"
        env = dict(os.environ, LOCALAPPDATA=folder, XDG_STATE_HOME=folder)
        command = [sys.executable, "-B", "-m", "assistant_cli.qq_memory", "--memory", str(memory),
                   "--receipts", str(root / "receipts.sqlite"), "--owner", "owner", "--profile-db", str(private)]

        def message(mid, text, *, session="one", scope="demo", **event):
            payload = dict(chat_scope="c2c", chat_id="owner", user_id="owner", message_id=mid, content=text)
            data = subprocess.check_output([*command, "--scope", scope, "--dialogue-session", session],
                                          input=json.dumps(payload | event).encode(), env=env)
            return json.loads(data)["preview"]

        def ticket(text):
            return re.search(r"^确认画像 ([0-9a-f]{16})$", text, re.MULTILINE)[1]

        proposal = "提议画像 日报 偏好 先说结论"
        assert message("group", proposal, chat_scope="group") is None
        assert message("other", proposal, user_id="stranger") is None
        shown = message("proposal", proposal)
        assert all(value in shown for value in ("先列来源", "先说结论", "本人单聊提议", "长期保留"))
        assert message("proposal", proposal) is None
        old = ticket(shown)
        assert "先说结论" not in message("before", "查画像 日报")
        assert "失效" in message("wrong-session", "确认画像 " + old, session="two")
        assert "失效" in message("wrong-project", "确认画像 " + old, scope="other")
        # The candidate changes after display without issuing a new channel ticket.
        with closing(connect(private)) as db:
            profile.record(db, **params, value="先说结论，再附出处", status="candidate", source="合成更正",
                           now=int(time.time()), expires=int(time.time()) + 86400)
        assert "失效" in message("late", "确认画像 " + old)
        corrected = message("review", "审核画像 日报 偏好")
        assert "先说结论，再附出处" in corrected and "有效至" in corrected
        accept = "确认画像 " + ticket(corrected)
        assert "已确认" in message("accept", accept)
        assert message("accept", accept) is None
        assert "失效" in message("replay", accept)
        next_session = message("new", "查画像 日报", session="two")
        assert "先说结论，再附出处" in next_session and "本人确认 · 合成更正" in next_session
        dismissed = ticket(message("proposal-2", proposal))
        assert "已拒绝" in message("reject", "拒绝画像 " + dismissed)
        expired = ticket(message("proposal-3", proposal))
        with closing(connect(private)) as db, db:
            db.execute("UPDATE profile_review SET deadline=? WHERE token=?", (int(time.time()), expired))
        assert "失效" in message("expired", "确认画像 " + expired)
        turn = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.turn_preview",
                          "demo", "日报", "你好"], env=env))
        assert [r["value"] for r in turn["profile"]["entries"]] == ["先说结论，再附出处"]
        print("Profile dialogue: explicit proposal, scoped approval, correction, rejection and next-session context passed.")


if __name__ == "__main__":
    main()
