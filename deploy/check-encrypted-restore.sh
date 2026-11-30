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
from pathlib import Path
import sqlite3, sys
from assistant_cli import knowledge_queue as queue
from assistant_cli.__main__ import connect, remember
from assistant_cli.backup import snapshot, STORE_FILES
from assistant_cli.tasks import init, set_task, sweep

root = Path(sys.argv[1])
for store, filename in STORE_FILES.items():
    path = root / "source" / filename
    with closing(sqlite3.connect(path) if store == "knowledge" else connect(path)) as db:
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
tar -C "$work/bundles" -cf "$work/synthetic.tar" assistant profile knowledge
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

root = Path(sys.argv[1])
for store, filename in STORE_FILES.items():
    destination = root / ("restored-" + store)
    restore(root / "unpacked" / store, destination)
    with closing(connect(destination / filename) if store != "knowledge"
                 else sqlite3.connect(destination / filename)) as db:
        assert db.execute("SELECT count(*) FROM recovery_guard").fetchone()[0] == 1
        if store == "knowledge":
            assert db.execute("SELECT count(*) FROM knowledge_job WHERE completed IS NOT NULL").fetchone()[0] == 1
            token, = db.execute("SELECT token FROM knowledge_job WHERE completed IS NULL").fetchone()
            assert not queue.complete(db, token=token, evidence_ids=["interrupted"], now=3)
            assert queue.claim(db, now=9999) is None
        elif store == "profile":
            assert db.execute("SELECT value FROM memory").fetchone()[0] == "short"
        else:
            assert claim(db, "fixture", 1, 100) is None
print("encrypted restore passed: 3 synthetic stores, sender cannot decrypt, recovered claims held")
PY
