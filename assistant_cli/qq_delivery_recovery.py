"""Audit two local QQ attachment ledgers without changing either or sending files."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .backup import on_recovery_hold


VALID = frozenset(("registered", "claimed", "uploading", "uploaded", "sending",
                   "sent", "unknown", "superseded", "cancelled", "failed"))
SQL = """
WITH ids AS (SELECT id FROM captured.delivery UNION SELECT id FROM main.delivery)
SELECT ids.id, old.state, live.state, old.send_receipt, live.send_receipt,
       (old.target,old.filename,old.file_type,old.sha256,old.size,old.revision,old.created)
       IS (live.target,live.filename,live.file_type,live.sha256,live.size,live.revision,live.created)
FROM ids LEFT JOIN captured.delivery AS old USING(id)
         LEFT JOIN main.delivery AS live USING(id)
ORDER BY ids.id
"""


def _receipt(value):
    return isinstance(value, str) and bool(value.strip())


def _assessment(before, after, old_receipt, new_receipt, identity):
    if before is not None and after is not None and not identity:
        return "immutable_conflict", "hold_conflict"
    if any(state is not None and (state not in VALID or
           ((state == "sent") != _receipt(receipt)))
           for state, receipt in ((before, old_receipt), (after, new_receipt))):
        return "inconsistent_receipt", "hold_conflict"
    if before == "sent" and after is not None and (after != "sent" or old_receipt != new_receipt):
        return "receipt_conflict", "hold_conflict"
    if after == "sent":
        return ("current_only_receipt" if before is None else "matched_current_receipt",
                "recorded_accepted")
    if before == "sent":
        return "captured_only_receipt", "recorded_accepted"
    if before in ("sending", "unknown") or after in ("sending", "unknown"):
        return "outcome_unknown", "hold_unknown"
    # No known attempt in either retained copy cannot establish what happened during a gap.
    reason = "current_only" if before is None else "captured_only" if after is None else "not_proven"
    return reason, "hold_unproven"


def audit(recovered, current, *, report=None):
    recovered, current = Path(recovered).resolve(strict=True), Path(current).resolve(strict=True)
    if not (recovered.is_file() and current.is_file()) or recovered.samefile(current):
        raise ValueError("expected two distinct SQLite files")
    with closing(sqlite3.connect(current.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS captured", (recovered.as_uri() + "?mode=ro",))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if on_recovery_hold(db):
            raise ValueError("current comparison ledger is also quarantined")
        if not db.execute("SELECT 1 FROM captured.sqlite_schema WHERE type='table' "
                          "AND name='recovery_guard'").fetchone():
            raise ValueError("expected a quarantined recovered ledger")
        guard = db.execute("SELECT captured,revision FROM captured.recovery_guard WHERE singleton=1").fetchone()
        if not guard:
            raise ValueError("expected a quarantined recovered ledger")
        # Reject views, so a substituted schema cannot turn the audit into arbitrary reads.
        for schema in ("main", "captured"):
            if not db.execute(f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='table' "
                              "AND name='delivery'").fetchone():
                raise ValueError("expected the attachment ledger schema")
        counts = Counter()
        for ident, before, after, old_receipt, new_receipt, identity in db.execute(SQL):
            reason, evidence = _assessment(before, after, old_receipt, new_receipt, identity)
            counts[reason, evidence] += 1
            if report is not None:
                report({"delivery_id": ident, "reason": reason, "evidence": evidence,
                        "captured": before if before in VALID else None,
                        "current": after if after in VALID else None})
        return {"status": "review_only", "captured_at": guard[0], "total_ids": sum(counts.values()),
                "counts": [{"reason": reason, "evidence": evidence, "count": count}
                           for (reason, evidence), count in sorted(counts.items())]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovered", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True,
                        help="a separate authoritative survivor or privately retained later copy")
    parser.add_argument("--details", action="store_true", help="also show local delivery IDs, no receipt or content")
    args = parser.parse_args(argv)
    try:
        def emit(row):
            print(json.dumps(row, ensure_ascii=False))
        emit(audit(args.recovered, args.current, report=emit if args.details else None))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(2, f"attachment audit refused: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
