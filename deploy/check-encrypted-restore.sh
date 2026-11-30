#!/bin/sh
# Offline rehearsal with synthetic state and a newly generated disposable recipient.
set -eu
umask 077
cd "$(dirname "$0")/.."
work=$(mktemp -d /tmp/pa-recovery.XXXXXXXX)
cleanup() {
    for ring in sender receiver; do
        gpgconf --homedir "$work/$ring" --kill gpg-agent >/dev/null 2>&1 || :
    done
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/sender" "$work/receiver" "$work/source" "$work/bundles" "$work/unpacked"
export PYTHONDONTWRITEBYTECODE=1
python3 - "$work" <<'PY'
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3, sys
from assistant_cli import knowledge_queue as queue
from assistant_cli.__main__ import connect, remember
from assistant_cli.backup import snapshot, STORE_FILES
from assistant_cli.tasks import init, set_task, sweep
from deploy.qq_digest import ZONE, dispatch

root = Path(sys.argv[1])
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
        snapshot(path, root / "bundles" / store, revision="f" * 40, store=store)
PY
gpg --homedir "$work/receiver" --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key 'Synthetic drill <drill@example.invalid>' rsa2048 encr 1d >/dev/null 2>&1
fingerprint=$(gpg --homedir "$work/receiver" --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1=="fpr"{print $10;exit}')
test -n "$fingerprint"
gpg --homedir "$work/receiver" --batch --output "$work/public.gpg" --export "$fingerprint"
gpg --homedir "$work/sender" --batch --import "$work/public.gpg" >/dev/null 2>&1
tar -C "$work/bundles" -cf "$work/synthetic.tar" assistant profile knowledge digest qq-claims
gpg --homedir "$work/sender" --batch --trust-model always --recipient "$fingerprint" \
    --output "$work/synthetic.gpg" --encrypt "$work/synthetic.tar"
if gpg --homedir "$work/sender" --batch --decrypt "$work/synthetic.gpg" >/dev/null 2>&1; then
    echo 'Encryption-only keyring unexpectedly decrypted the bundle' >&2; exit 1
fi
gpg --homedir "$work/receiver" --batch --output "$work/restored.tar" --decrypt "$work/synthetic.gpg" 2>/dev/null
tar -C "$work/unpacked" -xf "$work/restored.tar"
python3 - "$work" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3, sys
from assistant_cli import knowledge_queue as queue
from assistant_cli.__main__ import connect
from assistant_cli.backup import restore, STORE_FILES
from assistant_cli.tasks import claim
from datetime import datetime
from types import SimpleNamespace
from assistant_cli.qq_memory import MemoryReplies
from deploy.qq_digest import ZONE, dispatch

root = Path(sys.argv[1])
for store, filename in STORE_FILES.items():
    destination = root / ("restored-" + store)
    restore(root / "unpacked" / store, destination)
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
            bridge = MemoryReplies(root / "source" / STORE_FILES["assistant"], destination / filename,
                                   scope="fixture")
            assert bridge.reply(event, "fixture", 9999999) is None
            assert db.execute("SELECT message_id FROM qq_memory_claim").fetchall() == [("synthetic-request",)]
        else:
            assert claim(db, "fixture", 1, 100) is None
print("encrypted restore passed: 5 synthetic stores, sender cannot decrypt, recovered claims and replies held")
PY
