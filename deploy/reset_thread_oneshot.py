"""Drive a synthetic public thread through lookup inspection, intake and current-state queries."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def main():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        cli = [sys.executable, "-B", "-m"]
        lookup, posts, registry, db = [root / name for name in ("lookup.json", "posts.json", "roles.json", "reset.db")]
        common = [*cli, "assistant_cli.reset_replay", "--registry", str(registry), "--db", str(db)]
        registry.write_text(json.dumps({"codex": {"fixturepublisher": "publisher"}}))
        stamp = int(time.time()) - 10
        def original(num, author, parent=None):
            post = dict(id=str(num), author_id=author, conversation_id="101", text=f"Fixture original {num}",
                        created_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat())
            if parent:
                post["referenced_tweets"] = [{"type": "replied_to", "id": str(parent)},
                                             {"type": "quoted", "id": "999"}]
            return post
        lookup.write_text(json.dumps({"data": [original(101, "10"), original(102, "20", 101),
                                  original(103, "20", 102), original(104, "20", 103)],
            "includes": {"users": [dict(id="10", username="fixturequestion", protected=False),
                                   dict(id="20", username="fixturepublisher", protected=False)]}}))

        def permalink(num):
            name = "fixturequestion" if num == 101 else "fixturepublisher"
            return f"https://x.com/{name}/status/{num}"

        def ingest(num, kind, parent=None, *, wrong=False):
            url = permalink(num)
            inspected = json.loads(subprocess.check_output(
                [*cli, "assistant_cli.reset_sources", "inspect-lookup", str(lookup), url]))
            item = dict(url=url, parent=permalink(parent) if parent else None, product="codex",
                        event_type="banked_credit", cycle="fixture", statement=kind, summary=f"fixture {kind}",
                        observed=inspected["published"], expires=stamp+600, original_sha256=inspected["original_sha256"])
            posts.write_text(json.dumps([item]))
            run = subprocess.run([*common, "--posts", str(posts), "--x-lookup", str(lookup)], capture_output=True)
            if wrong:
                assert run.returncode == 2 and b"direct reply parent" in run.stderr
                return
            run.check_returncode()
            return json.loads(run.stdout)

        def show():
            return json.loads(subprocess.check_output([*common, "--show", "codex", "fixture",
                                                       "--event-type", "banked_credit"]))

        ingest(102, "announcement", 999, wrong=True)
        pending = ingest(102, "announcement", 101)
        assert pending["changes"] == [] and pending["missing_parent_ids"] == ["101"]
        assert show()["current"] is None
        confirmed, = ingest(101, "context")["changes"]
        assert confirmed["threads"] == [[permalink(102), permalink(101)]] and confirmed["phase"] == "confirmed"
        assert ingest(104, "withdrawal", 103)["missing_parent_ids"] == ["103"]
        assert show()["current"] is None
        withdrawn, = ingest(103, "correction", 102)["changes"]
        assert withdrawn["phase"] == "withdrawn" and withdrawn["threads"] == [[permalink(n) for n in (104,103,102,101)]]
        assert ingest(102, "announcement", 101)["changes"] == []
        assert show()["current"] == withdrawn
        with sqlite3.connect(db) as conn:
            assert "Fixture original" not in "\n".join(conn.iterdump())
        print("Reset thread: rejected quoted parent, late root restored context, later withdrawal held the"
              " preview until its parent arrived, same-second ancestry survived a restart.")


if __name__ == "__main__":
    main()
