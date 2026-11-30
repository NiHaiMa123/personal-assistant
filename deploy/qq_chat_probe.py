"""Exercise a real model conversation through synthetic owner events on the VPS."""
from contextlib import closing
from pathlib import Path
import secrets
import tempfile
import time
from types import SimpleNamespace

from assistant_cli.__main__ import connect
from assistant_cli.qq_chat import SOCKET
from assistant_cli.qq_memory import MemoryReplies


def main():
    with tempfile.TemporaryDirectory() as tmp:
        memory = Path(tmp) / "memory.sqlite"
        with closing(connect(memory)):
            pass
        bridge = MemoryReplies(memory, Path(tmp) / "claims.sqlite", scope="fixture",
                               dialogue_session="probe", chat_socket=SOCKET)
        def message(mid, content):
            event = SimpleNamespace(user_id="fixture", chat_id="fixture", chat_scope="c2c",
                                    message_id=mid, content=content)
            return bridge.reply(event, "fixture", int(time.time()))
        token = secrets.token_hex(4)
        for mid, prompt in (("1", "请只重复这个虚构口令：" + token), ("2", "刚才的虚构口令是什么？请只写口令。")):
            reply = message(mid, prompt)
            if not reply or token not in reply:
                from assistant_cli.qq_chat import NO_QUOTA, OFFLINE
                reason = "quota" if reply == NO_QUOTA else "unavailable" if reply == OFFLINE else "unexpected answer"
                raise SystemExit(f"Synthetic conversation turn {mid} failed ({reason})")
        assert message("2", "重复") is None
        assert message("3", "新对话") == "已开始新对话。"
        print("Owner chat passed two real model turns including token recall, duplicate suppression and reset.")


if __name__ == "__main__":
    main()
