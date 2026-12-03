"""Compare a quarantined knowledge queue with its surviving current ledger by evidence ID."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .backup import on_recovery_hold


def audit(recovered, current, *, report=None):
    def readonly(path):
        return Path(path).resolve().as_uri() + "?mode=ro"

    with closing(sqlite3.connect(readonly(current), uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS captured", (readonly(recovered),))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if on_recovery_hold(db):
            raise ValueError("current ledger is itself on recovery hold")
        guard = db.execute("SELECT captured,revision FROM captured.recovery_guard WHERE singleton=1").fetchone()
        if not guard:
            raise ValueError("expected a quarantined snapshot")

        def states(schema):
            columns = {row[1] for row in db.execute(f"PRAGMA {schema}.table_info(knowledge_evidence)")}
            manual = "e.manual_review" if "manual_review" in columns else "0"
            return f"""SELECT e.evidence_id,e.topic,e.version,e.signal,e.observed,{manual} AS manual_review,
                CASE WHEN e.job_id IS NULL THEN 'pending'
                     WHEN j.id IS NULL OR (e.topic,e.version) != (j.topic,j.version) THEN 'invalid_job'
                     WHEN j.completed IS NULL THEN 'claimed' ELSE 'completed' END AS state
                FROM {schema}.knowledge_evidence e LEFT JOIN {schema}.knowledge_job j ON j.id=e.job_id"""

        rows = db.execute(f"""WITH old AS ({states("captured")}), live AS ({states("main")}),
            ids AS (SELECT evidence_id FROM old UNION SELECT evidence_id FROM live)
            SELECT ids.evidence_id, old.state, live.state,
                   (old.topic,old.version,old.signal,old.observed,old.manual_review) =
                   (live.topic,live.version,live.signal,live.observed,live.manual_review)
            FROM ids LEFT JOIN old USING(evidence_id) LEFT JOIN live USING(evidence_id)
            ORDER BY ids.evidence_id""")
        counts = Counter()
        for evidence_id, before, after, matches in rows:
            if "invalid_job" in (before, after):
                reason = "invalid_job"
            elif before is None:
                reason = "current_only"
            elif after is None:
                reason = "recovered_only"
            elif not matches:
                reason = "metadata_conflict"
            elif before != after:
                reason = "state_changed"
            else:
                reason = "same_evidence_state"
            before, after = before or "absent", after or "absent"
            counts[(reason, before, after)] += 1
            if report and reason != "same_evidence_state":
                report({"evidence_id": evidence_id, "difference": reason, "captured": before, "current": after})
        return {"captured_at": guard[0], "code_revision": guard[1],
                "total_ids": sum(counts.values()), "counts": [
                    {"difference": reason, "captured": before, "current": after, "count": count}
                    for (reason, before, after), count in sorted(counts.items())]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovered", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--details", action="store_true", help="also print each differing evidence ID as JSON")
    args = parser.parse_args(argv)
    def emit(row):
        print(json.dumps(row, ensure_ascii=False))
    try:
        emit(audit(args.recovered, args.current, report=emit if args.details else None))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"queue audit failed: {exc}\n")


if __name__ == "__main__":
    main()
