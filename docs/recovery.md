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

## 交给长期接收方保管

Linux 上的 `assistant_cli.backup_archive` 可复用接收方自己的 GnuPG 加密公钥。接收方保管私钥，用独立渠道向创建备份的人确认完整主密钥指纹。发送端只需公钥文件及已核对的指纹。[GnuPG 公钥文件收件人](https://ftp.gnupg.org/documentation/manuals/gnupg/GPG-Key-related-Options.html)

1. 在仓库外准备私有 JSON 对象，把 `assistant`、`profile`、`knowledge`、`digest`、`qq-claims` 各自映射到一个明确核对过的绝对数据库路径。主库和画像库共用记忆表结构，需人工确认各自用途。每库单独生成 SQLite 一致快照；需要跨库同一时点时，先安排停写。
2. 在发送端运行以下命令。成功后新目录里只有 `backup.gpg`。把标准输出的回执单独保管，包含密文 SHA-256、接收方指纹及 Git 提交号。操作者自行选择保管位置和传输方式；命令只生成本地文件。

       python3 -m assistant_cli.backup_archive seal --sources /private/store-paths.json --recipient-key /private/recipient.pub --fingerprint "$RECIPIENT_FINGERPRINT" --revision "$REVISION" --destination /private/new-sealed-directory

3. 接收端使用可信回执中的校验值和提交号。配有私钥的 GnuPG 需能正常解密，可由接收方自己的 agent 解锁私钥。命令成功后，五个库一起出现在新目录的 `stores/<库名>/` 下，每个库都带恢复隔离标记。

       python3 -m assistant_cli.backup_archive restore --archive /private/backup.gpg --sha256 "$RECEIPT_SHA256" --revision "$REVISION" --keyring /private/receiver-gnupg --destination /private/new-quarantine

两端均需要 Python 3.11+、SQLite 和 GnuPG。临时目录会存放明文快照或解包内容，应位于本机私有磁盘并预留几份原库的空间。正常退出或可处理的错误会清理临时文件；主机断电或被强制终止后，恢复操作前应检查私有临时目录与未完成的输出目录。明文 tar 默认上限 512 MiB，可用 `--max-mib` 调整。密文校验值需来自可信交接记录；只持有公钥的人也能制作发往该接收方的密文。生产密钥托管和实际保管位置仍由所有者确定。

A full service recovery plan must map the actual paths of the QQ read-only
memory, dedup and delivery records, public-source collector baselines, service
configuration and reinstallable code. Use the verified recovery-aware binaries
in quarantine. Existing production binaries may predate these guards. Reissue
credentials separately rather than putting them in a general backup. Choose a
user-controlled encrypted off-server destination and test restoration before
relying on it. Confirm one primary sender and stage rollback. Never commit data,
backup bundles, encryption keys, or provider credentials to Git.


### QQ attachment receipts

If a separately verified, later copy of the same attachment ledger survives,
compare it with the quarantined copy:

    python3 -m assistant_cli.qq_delivery_recovery --recovered QUARANTINE/ledger.sqlite --current LATER/ledger.sqlite

Use consistent private copies, not a changing production file. The audit joins
only on the local delivery ID and checks its immutable target, filename, type,
content digest, size, revision and creation time. It reports later-only receipts
too; matching bytes and filenames do not make two sends the same. An acceptance
in a surviving ledger is evidence of platform acceptance, not of reading the
attachment. Conflicting or missing records do not authorize replay. Use
`--details` only locally if you need the delivery IDs. The report has no provider
receipt IDs, recipient identifiers, filenames or attachment contents.

Both files are opened read-only; this command cannot merge data, remove the hold,
or run the sender. If the newer ledger is absent, leave the old window
unverified. A private synthetic drill covered five identities with zero fake
transport calls. The legacy five-store archive omits attachment ledgers and workspaces.
See [six-store and selected workspace recovery](qq-archive-recovery.md) for current options.
