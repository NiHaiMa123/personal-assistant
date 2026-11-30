# Recovery drill: do not replay old reminders

`python -m assistant_cli.backup snapshot <new-private-dir> --revision <full-commit>`
captures the current CLI SQLite state using the [SQLite backup API](https://sqlite.org/backup.html),
including WAL commits. The manifest records capture start/end, code revision
and a content checksum. The directory must not exist and must be outside the
checkout. A checksum is an integrity check, not authentication or encryption.

`python -m assistant_cli.backup restore <bundle> <new-quarantine-dir>`
validates before making the restored database available. Use current recovery
code, keep the configured live state untouched, and keep network transports
off. The restored DB carries a hold on task reminder claims, including future
processes. There is intentionally no one-command unhold.

A current snapshot keeps accepted and ambiguous reminders. An older valid
snapshot may reintroduce deleted memory, closed tasks, changed due dates or
sends confirmed after capture. Before any cutover reconcile these against
newer owner actions and provider receipts; never infer a failed delivery from
missing information. Do not surface recovered personal memory until deletions
and newer revisions have been checked. Keep any legacy event alert sender off
during the drill; its separate data and sender are not covered by the CLI hold.

The default snapshot captures the CLI database. Use `--store profile` for the
separate profile DB and `--store knowledge --source PATH` for a knowledge queue.
Use `--store digest --source PATH` for the daily delivery ledger and
`--store qq-claims --source PATH` for the memory bridge's request IDs.
Restore each ledger to its own new directory. The recovery-aware digest
sender skips every day while held, including dates absent from the snapshot.
The memory bridge suppresses replies if its request ledger or its memory
database is held. A missing receipt continues to mean an unknown outcome.
Each store gets its own new bundle and quarantine directory. Older format-1
main-store bundles remain readable. Each SQLite snapshot is consistent on its
own; stop writers when a single cross-store cut is required. Restored profiles
are withheld from dialogue. Restored queues refuse imports, claims and old
worker acknowledgements.

When a more recent copy of the same knowledge queue survives, compare it
with the quarantined snapshot before deciding what needs reconciliation:

    python -m assistant_cli.queue_recovery --recovered QUARANTINE/knowledge.sqlite3 --current CURRENT/knowledge.sqlite3

The report counts each evidence ID once. It compares topic, version, signal,
observation time and whether the ID is pending, claimed or completed in each
ledger. Add `--details` locally to list the differing IDs. A correction can
have an observation time earlier than the snapshot and still be new to that
snapshot. A missing ID gives no proof of completion or authorization to
requeue it. Use a current ledger independently identified as belonging to the
same queue. The command opens both files read-only and leaves the recovery
hold in place. Equal evidence states alone do not verify the source findings.

`sh deploy/check-encrypted-restore.sh` rehearses five synthetic WAL stores.
It uses disposable GnuPG keyrings, encrypts for the test recipient, checks the
sender cannot decrypt, decrypts as the recipient, restores into new directories
and checks held work. It runs on one machine and cleans up its test material.

To rehearse recovery on a separate receiver, first stage the current Git commit
on the VPS with `deploy/stage_release.py`. From that same checkout on the
receiver run `python -m deploy.offhost_restore SSH_ALIAS`. It accepts
`--identity PATH` and `--gpg PATH`. The receiver needs GnuPG with gpgconf
and Python with the Asia/Shanghai time zone available. On Windows the
`tzdata` package supplies the time zone. SSH verifies the known host key.
The receiver sends a disposable public key. The VPS creates five new fixture
databases in a private temporary directory, encrypts their snapshots, checks
its keyring cannot decrypt them, and returns the ciphertext. The receiving
machine checks the revision, checksums and SQLite integrity, then exercises
the restored application guards. Both sides remove their temporary material.
Permanent off-server storage, long-term key custody and production cutover
still require their own validation.

A full service recovery plan must map the actual paths of the QQ read-only
memory, dedup and delivery records, public-source collector baselines, service
configuration and reinstallable code. Use the verified recovery-aware binaries
in quarantine. Existing production binaries may predate these guards. Reissue
credentials separately rather than putting them in a general backup. Choose a
user-controlled encrypted off-server destination and test restoration before
relying on it. Confirm one primary sender and stage rollback. Never commit data,
backup bundles, encryption keys, or provider credentials to Git.

