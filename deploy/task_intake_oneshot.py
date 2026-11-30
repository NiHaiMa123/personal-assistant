"""Exercise an exported calendar through the intake CLI and the timer's review entry."""
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    with TemporaryDirectory() as folder:
        env = dict(os.environ, XDG_STATE_HOME=folder, LOCALAPPDATA=folder)
        python = [sys.executable, "-B", "-m"]
        intake = [*python, "assistant_cli.task_calendar", "--source", "fixture"]
        review = [*python, "assistant_cli.review_preview"]
        now = datetime.now(timezone.utc)

        def record(uid, seq, status="NEEDS-ACTION", minutes=10, title="合成待办"):
            due = (now + timedelta(minutes=minutes)).strftime("%Y%m%dT%H%M%SZ")
            return ["BEGIN:VTODO", f"UID:{uid}", f"SEQUENCE:{seq}", f"STATUS:{status}",
                    f"SUMMARY:{title}", f"DUE:{due}", "END:VTODO"]

        def load(*records, conflict=False):
            lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//PA//Synthetic//EN"]
            for row in records:
                lines.extend(row)
            body = "\r\n".join([*lines, "END:VCALENDAR", ""]).encode()
            result = subprocess.run(intake, input=body, capture_output=True, env=env)
            if conflict:
                assert result.returncode == 2 and b"conflicting content" in result.stderr
                return
            result.check_returncode()
            return json.loads(result.stdout)

        def eligible():
            return json.loads(subprocess.check_output(review, env=env))["eligible"]

        first = record("demo", 0)
        assert load(first)["created"] == 1 and eligible() == 1
        assert load(first)["unchanged"] == 1
        moved = record("demo", 1, minutes=120)
        assert load(moved)["updated"] == 1 and eligible() == 0
        load(record("another", 0), record("demo", 1, title="冲突版本"), conflict=True)
        assert eligible() == 0
        assert load(record("demo", 2))["updated"] == 1 and eligible() == 1
        assert load(record("demo", 3, "COMPLETED"))["done"] == 1 and eligible() == 0
        assert load(first)["stale"] == 1
        assert load(record("another", 2, "CANCELLED"))["canceled"] == 1
        assert load(record("another", 0))["stale"] == 1 and eligible() == 0
        print("VTODO intake: new 1, rescheduled 0, moved back 1, completed 0 eligible;"
              " duplicate, rollback, stale open and cancellation checked across fresh processes")


if __name__ == "__main__":
    main()
