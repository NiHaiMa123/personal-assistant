"""Exercise sealed archive handoff and receipt-bound quarantine with legacy five-store and expanded six-store archives."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from assistant_cli import qq_delivery, session_ledger
from assistant_cli.backup import ARCHIVE_STORES, STORE_FILES
from assistant_cli.qq_delivery_recovery import audit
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
            ledger = root / "source" / ARCHIVE_STORES["qq-delivery"]
            with closing(session_ledger.connect(ledger)) as db:
                session_ledger.init(db)
                task_id = session_ledger.open_task(db, session="fixture", origin_turn=1,
                                                   summary="fixture", now=1)
                for delivery_id, time in (("a", 2), ("b", 3)):
                    assert session_ledger.register_delivery(
                        db, delivery_id=delivery_id, task_id=task_id, revision=1,
                        filename=delivery_id + ".txt", body=b"synthetic", target="fixture", now=time
                    )["status"] == "registered"
                assert session_ledger.claim_deliveries(db, 4, limit=1)[0]["id"] == "a"
                assert session_ledger.mark_uploading(db, "a", 5)
                assert session_ledger.mark_uploaded(db, "a", "fixture-ref", 6)
                assert session_ledger.begin_send(db, "a", 7)
                # Keep the writer open so this validates the actual WAL snapshot path.
                sources.write_text(json.dumps({s: str(root / "source" / n)
                                               for s, n in ARCHIVE_STORES.items()}))
                expanded = root / "expanded"
                full = json.loads(subprocess.check_output([*seal, "--fingerprint", fingerprint,
                                                            "--destination", str(expanded)]))
                assert full["stores"] == 6
                assert session_ledger.mark_sent(db, "a", "later-fixture-receipt", 8)
            for source, count, digest in ((archive, 6, receipt["sha256"]),
                                          (expanded / "backup.gpg", 5, full["sha256"])):
                refused = subprocess.run([*open_cmd, "--archive", str(source), "--revision", revision,
                                          "--sha256", digest, "--expect-stores", str(count),
                                          "--destination", str(root / "miscount")], capture_output=True)
                assert refused.returncode == 2 and b"count differs" in refused.stderr
                assert not (root / "miscount").exists()
            restored = root / "restored-expanded"
            returned = json.loads(subprocess.check_output([*open_cmd, "--archive", str(expanded / "backup.gpg"),
                                           "--revision", revision, "--sha256", full["sha256"],
                                           "--expect-stores", "6", "--destination", str(restored)]))
            assert returned["stores"] == 6
            recovered = restored / "stores" / "qq-delivery" / "ledger.sqlite"
            def should_not_send(*_):
                raise AssertionError("quarantined ledger attempted a transport phase")
            with closing(session_ledger.connect(recovered)) as db:
                assert session_ledger.recover_interrupted(db, 100) == {"unknown": 0, "released": 0}
                assert qq_delivery.run_once(db, 101, should_not_send)["claimed"] == 0
                assert session_ledger.delivery_state(db, "a")["state"] == "sending"
                assert session_ledger.delivery_state(db, "b")["state"] == "registered"
            outcome = audit(recovered, ledger)
            assert outcome["total_ids"] == 2
            assert {item["reason"] for item in outcome["counts"]} == {"matched_current_receipt", "not_proven"}
            workspace = root / "selected-workspace"
            workspace.mkdir(mode=0o700)
            (workspace / "fixture.txt").write_bytes(b"synthetic workspace\n")
            (workspace / "not-selected.txt").write_bytes(b"not selected")
            selection = root / "selection.json"
            selection.write_text('["fixture.txt"]')
            combined = root / "combined"
            receipt_ws = json.loads(subprocess.check_output([*seal, "--fingerprint", fingerprint,
                        "--workspace-root", str(workspace), "--workspace-selection", str(selection),
                        "--destination", str(combined)]))
            assert receipt_ws["stores"] == 6 and receipt_ws["workspace_files"] == 1
            rejected = subprocess.run([*open_cmd, "--archive", str(expanded / "backup.gpg"),
                        "--revision", revision, "--sha256", full["sha256"], "--expect-workspace",
                        "--destination", str(root / "no-workspace")], capture_output=True)
            assert rejected.returncode == 2 and b"missing the expected workspace" in rejected.stderr
            assert not (root / "no-workspace").exists()
            received = root / "workspace-restore"
            ws_result = json.loads(subprocess.check_output([*open_cmd, "--archive", str(combined / "backup.gpg"),
                        "--revision", revision, "--sha256", receipt_ws["sha256"], "--expect-stores", "6",
                        "--expect-workspace", "--destination", str(received)]))
            assert ws_result["workspace_in_quarantine"]
            combined_root, = received.iterdir()
            assert combined_root.name == "quarantine"
            workspace_files = combined_root / "workspace" / "files"
            fixture, = workspace_files.iterdir()
            assert fixture.name == "fixture.txt" and fixture.read_bytes() == b"synthetic workspace\n"
            assert fixture.stat().st_mode & 0o077 == 0
            assert (combined_root / "stores" / "qq-delivery" / "ledger.sqlite").is_file()
            print("Workspace custody: selected file round-trips in same encrypted archive; no live files touched.")
            print("Expanded archive: six stores held; newer fixture receipt checked without sending.")
            print("Archive custody: pinned recipient, sealed five stores, refused wrong receipt/revision;"
                  " five guarded databases published together and held queue remained idle.")
        finally:
            subprocess.run(["gpgconf", "--homedir", str(ring), "--kill", "gpg-agent"], check=True)


if __name__ == "__main__":
    main()
