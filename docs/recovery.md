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

This only snapshots the CLI database. A full service recovery plan separately
inventories the QQ read-only memory, dedup and delivery records, public-source
collector baselines, service configuration and reinstallable code. Reissue
credentials separately rather than putting them in a general backup. Choose a
user-controlled encrypted off-server destination and test restoration before
relying on it. Confirm one primary sender and stage rollback. Never commit data,
backup bundles, encryption keys, or provider credentials to Git.

