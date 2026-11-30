"""Exercise sealed archive handoff and receipt-bound quarantine with five synthetic stores."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from assistant_cli.backup import STORE_FILES
from assistant_cli.knowledge_queue import claim
from deploy.recovery_fixture import prepare


def main():
    revision = os.environ["PA_STAGE_REVISION"]
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        ring = root / "receiver"
        ring.mkdir(mode=0o700)
        gpg = ["gpg", "--no-options", "--homedir", str(ring), "--batch"]
        cli = [sys.executable, "-B", "-m", "assistant_cli.backup_archive"]
        try:
            subprocess.run([*gpg, "--pinentry-mode", "loopback", "--passphrase", "", "--quick-generate-key",
                            "Archive fixture <fixture@example.invalid>", "rsa2048", "encr", "1d"],
                           stderr=subprocess.DEVNULL, check=True)
            listing = subprocess.check_output([*gpg, "--with-colons", "--list-keys"], stderr=subprocess.DEVNULL)
            fingerprint = next(line.split(b":")[9].decode() for line in listing.splitlines() if line.startswith(b"fpr:"))
            keyfile = root / "public.gpg"
            keyfile.write_bytes(subprocess.check_output([*gpg, "--export", fingerprint]))
            prepare(root, revision)
            sources = root / "paths.json"
            sources.write_text(json.dumps({s: str(root / "source" / name) for s, name in STORE_FILES.items()}))
            seal = [*cli, "seal", "--recipient-key", str(keyfile), "--sources", str(sources), "--revision", revision]
            dest = root / "sealed"
            mismatch = subprocess.run([*seal, "--fingerprint", "0"*40, "--destination", str(dest)], capture_output=True)
            assert mismatch.returncode == 2 and b"fingerprint" in mismatch.stderr and not dest.exists()
            receipt = json.loads(subprocess.check_output([*seal, "--fingerprint", fingerprint,
                                                         "--destination", str(dest)]))
            archive, = dest.iterdir()
            assert archive.name == "backup.gpg" and receipt["stores"] == 5 and receipt["recipient"] == fingerprint
            open_cmd = [*cli, "restore", "--archive", str(archive), "--keyring", str(ring)]
            for expected, digest, reason in [(revision, "0"*64, b"ciphertext differs"),
                                             ("0"*40, receipt["sha256"], b"revision differs")]:
                failed = subprocess.run([*open_cmd, "--revision", expected, "--sha256", digest,
                                         "--destination", str(root / "restore")], capture_output=True)
                assert failed.returncode == 2 and reason in failed.stderr and not (root / "restore").exists()
            result = json.loads(subprocess.check_output([*open_cmd, "--revision", revision, "--sha256", receipt["sha256"],
                                                         "--destination", str(root / "restore")]))
            assert result == {"stores": 5, "revision": revision, "status": "review_only"}
            for store, name in STORE_FILES.items():
                path = root / "restore" / "stores" / store / name
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
                    assert db.execute("SELECT revision FROM recovery_guard").fetchall() == [(revision,)]
                    if store == "knowledge":
                        assert claim(db) is None
                        assert db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0] == 5
            print("Archive custody: pinned recipient, sealed five stores, refused wrong receipt/revision;"
                  " five guarded databases published together and held queue remained idle.")
        finally:
            subprocess.run(["gpgconf", "--homedir", str(ring), "--kill", "gpg-agent"], check=True)


if __name__ == "__main__":
    main()
