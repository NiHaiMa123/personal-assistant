"""Schedule one review pass over explicitly imported, still-authorized history."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from . import conversation_evidence, history_autoreview, knowledge_replay
from .knowledge_public import PUBLIC_PAIRS


def run(private_path, knowledge_path, catalog_path=None, *, clock=time.time):
    if not private_path.is_file():
        return {"status": "no_authorized_input", "transferred": 0, "reviewed": 0}
    if not knowledge_path.is_file() or private_path.samefile(knowledge_path):
        raise ValueError("expected separate existing evidence and knowledge databases")
    catalog = knowledge_replay.read_catalog(catalog_path) if catalog_path and catalog_path.is_file() else []
    with closing(sqlite3.connect(private_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as private:
        conversation_evidence.init(private)
        now = int(clock())
        if not private.execute("SELECT 1 FROM evidence_grant WHERE until>? LIMIT 1", (now,)).fetchone():
            return {"status":"no_active_grants","transferred":0,"reviewed":0}
        with closing(sqlite3.connect(knowledge_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as knowledge:
            knowledge_replay.init(knowledge)
            result = history_autoreview.transfer_pending(private, knowledge, clock=clock)
            # Serialize the final eligibility check with grant revocation.
            private.execute("BEGIN IMMEDIATE")
            with private:
                active = {tuple(r) for r in private.execute("""SELECT topic,version FROM grant_pair
                JOIN evidence_grant ON evidence_grant.id=grant_pair.grant_id WHERE until>?""", (int(clock()),))}
                approved = active - set(PUBLIC_PAIRS.values())
                sources = {}
                for row in catalog:
                    pair = (row["topic"], row["version"])
                    if pair in approved:
                        sources.setdefault(pair, []).append(row)
                reviewed = 0
                for pair, rows in sorted(sources.items()):
                    review = knowledge_replay.review_once(knowledge, lambda *_: rows, clock=clock, pair=pair)
                    if review.get("status") == "recovery_hold":
                        return {"status":"recovery_hold","transferred":result["transferred"],"reviewed":0}
                    if review.get("status") != "idle":
                        reviewed = 1
                        return {"status": "ok", "transferred": result["transferred"], "reviewed": reviewed,
                                "result": review["status"]}
                return {"status":"ok","transferred":result["transferred"],"reviewed":reviewed}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--knowledge-db", type=Path, required=True)
    p.add_argument("--catalog", type=Path)
    a = p.parse_args()
    out = run(a.input, a.knowledge_db, a.catalog)
    print(json.dumps(out))
    return int(out.get("result") in {"lost_claim", "retry_pending"})


if __name__ == "__main__":
    raise SystemExit(main())
