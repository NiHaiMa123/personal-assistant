"""Create and verify only the five synthetic WAL stores used by recovery drills."""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from assistant_cli import knowledge_queue as queue
from assistant_cli.__main__ import connect, remember
from assistant_cli.backup import restore, snapshot, STORE_FILES
from assistant_cli.profile import packet
from assistant_cli.qq_memory import MemoryReplies
from assistant_cli.tasks import claim, init, set_task, sweep
from deploy.qq_digest import ZONE, dispatch


def prepare(root, revision):
    (root / "source").mkdir(mode=0o700)
    (root / "bundles").mkdir(mode=0o700)
    for store, filename in STORE_FILES.items():
        path = root / "source" / filename
        with closing(connect(path) if store in ("assistant", "profile") else sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            if store == "knowledge":
                queue.init(db)
                for key in ("reviewed", "interrupted"):
                    queue.enqueue(db, evidence_id=key, topic="fixture", version="1", signal="correction", observed=1)
                    ticket = queue.claim(db, now=2)
                    if key == "reviewed":
                        assert queue.complete(db, token=ticket["token"], evidence_ids=[key], now=3)
            elif store == "profile":
                remember(db, scope="fixture", kind="confirmed.preference", key="topic",
                         value="short", source="synthetic", now=1)
            elif store == "digest":
                day = datetime(2026, 1, 1, 8, 30, tzinfo=ZONE)
                assert dispatch(db, day, "synthetic", lambda _: None) == "unknown_no_receipt"
            elif store == "qq-claims":
                db.execute("CREATE TABLE qq_memory_claim(message_id TEXT PRIMARY KEY, claimed INTEGER NOT NULL)")
                with db:
                    db.execute("INSERT INTO qq_memory_claim VALUES ('synthetic-request',1)")
            else:
                init(db)
                set_task(db, task_id="fixture", title="fixture", due=300, opens=5, closes=250,
                         evidence="reported", source="fixture", now=1, expected=0)
                sweep(db, 10)
            snapshot(path, root / "bundles" / store, revision=revision, store=store)
            if store == "knowledge":
                # These changes exist only in the surviving source after capture.
                assert queue.complete(db, token=ticket["token"], evidence_ids=["interrupted"], now=4)
                for key, observed in (("correction", 2), ("same-second", 1), ("late", 0)):
                    queue.enqueue(db, evidence_id=key, topic="fixture", version="1", signal="correction",
                                  observed=observed)


def verify(root, revision):
    if not __debug__:
        raise RuntimeError("verification needs Python assertions enabled")
    for store, filename in STORE_FILES.items():
        destination = root / ("restored-" + store)
        result = restore(root / "unpacked" / store, destination)
        assert result["code_revision"] == revision and result["status"] == "review_only"
        with closing(connect(destination / filename) if store in ("assistant", "profile")
                     else sqlite3.connect(destination / filename)) as db:
            assert db.execute("SELECT count(*) FROM recovery_guard").fetchone()[0] == 1
            if store == "knowledge":
                assert db.execute("SELECT count(*) FROM knowledge_job WHERE completed IS NOT NULL").fetchone()[0] == 1
                token, = db.execute("SELECT token FROM knowledge_job WHERE completed IS NULL").fetchone()
                assert not queue.complete(db, token=token, evidence_ids=["interrupted"], now=3)
                assert queue.claim(db, now=9999) is None
            elif store == "profile":
                assert db.execute("SELECT value FROM memory").fetchone()[0] == "short"
                assert packet(db, scope="fixture", topic="topic", now=10)["entries"] == []
            elif store == "digest":
                def unexpected_send(_):
                    raise AssertionError("quarantined digest attempted delivery")
                for day in (1, 2):
                    assert dispatch(db, datetime(2026, 1, day, 8, 30, tzinfo=ZONE),
                                    "synthetic", unexpected_send) == "recovery_hold"
                assert db.execute("SELECT state FROM digest_delivery").fetchall() == [("unknown",)]
            elif store == "qq-claims":
                event = SimpleNamespace(chat_scope="c2c", chat_id="fixture", user_id="fixture",
                                        message_id="after-snapshot", content="查记忆 测试")
                control = root / "control.sqlite"
                with closing(connect(control)) as current:
                    remember(current, scope="fixture", kind="fact", key="测试", value="control",
                             source="fixture", now=1)
                assert "control" in MemoryReplies(control, root / "control-claims.sqlite", scope="fixture").reply(
                    event, "fixture", 9999999)
                bridge = MemoryReplies(control, destination / filename, scope="fixture")
                assert bridge.reply(event, "fixture", 9999999) is None
                assert db.execute("SELECT message_id FROM qq_memory_claim").fetchall() == [("synthetic-request",)]
            else:
                assert claim(db, "fixture", 1, 100) is None
    print("encrypted restore passed: 5 synthetic stores, recovered claims and replies held")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "verify"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("revision")
    args = parser.parse_args()
    (prepare if args.action == "prepare" else verify)(args.directory, args.revision)
