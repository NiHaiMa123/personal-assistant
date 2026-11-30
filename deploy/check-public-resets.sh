#!/bin/sh
# Read public originals into a disposable source-review ledger.
set -eu
umask 077
cd "$(dirname "$0")/.."
python3 -B - <<'PY'
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

def cli(module, *args):
    return json.loads(subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli." + module, *args]))

leads = cli("reset_sources", "discover", "codex")
assert leads and len(leads) == len(set(leads))
release_url, = cli("reset_sources", "discover", "gemini")
release = cli("reset_sources", "inspect", release_url)
assert release["publisher"] == "github:google-gemini/gemini-cli" and release["text"]
url = "https://x.com/thsottiaux/status/2107913674593644711"
post = cli("reset_sources", "inspect", url)
assert post["publisher"] == "thsottiaux" and post["reply_context"] == "check_original_thread"
with TemporaryDirectory(prefix="pa-reset-drill-") as work:
    root = Path(work)
    # A statement from October is deliberately outside its preview window.
    annotation = {"url": url, "parent": None, "product": "codex", "cycle": "2026-10-07",
                  "statement": "announcement", "event_type": "banked_credit",
                  "summary": "Public rollout of a banked reset to paid accounts",
                  "observed": 1791400757, "expires": 1791487157,
                  "original_sha256": "5e8b14f5150254ea7ff3b04acf14433dc682865f06337cf270facf7904688db4"}
    assert post["original_sha256"] == annotation["original_sha256"]
    (root/"posts.json").write_text(json.dumps([annotation]))
    (root/"registry.json").write_text(json.dumps({"codex": {"thsottiaux": "publisher"}}))
    result = cli("reset_replay", "--db", str(root/"queue.sqlite"), "--posts", str(root/"posts.json"),
                 "--registry", str(root/"registry.json"), "--verify-originals")
    assert result == {"changes": [], "context_gaps": 0}
    with sqlite3.connect(root/"queue.sqlite") as db:
        assert db.execute("SELECT url FROM reset_post").fetchall() == [(url,)]
        assert not db.execute("SELECT 1 FROM reset_preview").fetchone()
print(f"public reset sources passed: {len(leads)} discovery links, verified expired X notice, official Gemini release")
PY
