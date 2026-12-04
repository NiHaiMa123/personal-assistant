"""Isolated single-shot dynamic watcher acceptance fixture.

Uses only a temporary SQLite watcher DB, temporary outbound ledger, temporary
policy JSON, pure synthetic timestamps, and a strict max-1-call sender guard.
Never uses direct `watch check` (which runs with sender=None and swallows changes),
never retries on failure, never touches production DBs or systemd units, and
always pauses/removes the temporary watcher and cleans up on exit.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant_cli import outbound_bus, watchers


DEFAULT_BASELINE_TS = "2026-12-04T21:00:00+08:00"
DEFAULT_CHANGED_TS = "2026-12-04T21:45:00+08:00"


class SingleShotSender:
    """Enforce at most one invocation of the wrapped QQ sender."""

    def __init__(self, sender=None, *, max_calls=1):
        self._sender = sender or (lambda body, _row: "fake-receipt-1")
        self.max_calls = int(max_calls)
        self.calls = 0
        self.bodies = []
        self.errors = []

    def __call__(self, body, row):
        if self.calls >= self.max_calls:
            raise RuntimeError("single-shot sender budget exceeded")
        self.calls += 1
        self.bodies.append(body)
        try:
            return self._sender(body, row)
        except Exception as exc:
            self.errors.append(f"{type(exc).__name__}: {exc}")
            raise


def run_oneshot_acceptance(
    sender=None,
    *,
    baseline_ts=DEFAULT_BASELINE_TS,
    changed_ts=DEFAULT_CHANGED_TS,
    now=1796391900,
):
    """Run one-shot watcher baseline -> change -> repeat verification in a temp dir."""
    guarded = SingleShotSender(sender=sender, max_calls=1)
    baseline = None
    changed = None
    repeat = None
    ledger_state = None
    remaining_watchers = None
    summary_after_cleanup = None
    temp_root = None

    with tempfile.TemporaryDirectory(prefix="pa-watcher-oneshot-") as tmp:
        temp_root = Path(tmp)
        watcher_db = temp_root / "watchers.sqlite"
        ledger_db = temp_root / "ledger.sqlite"
        policy_path = temp_root / "policy.json"
        policy_path.write_text(json.dumps({"mute_until": {}}), encoding="utf-8")

        def baseline_fetcher(_url):
            return json.dumps({"synthetic_ts": baseline_ts})

        def changed_fetcher(_url):
            return json.dumps({"synthetic_ts": changed_ts})

        with closing(watchers.connect(watcher_db)) as db:
            item = watchers.add_watcher(
                db,
                name="合成时间戳单次验收",
                kind="json_feed",
                target="https://127.0.0.1/synthetic-oneshot",
                interval_minutes=60,
                rule="synthetic_ts",
                ident="synthetic-oneshot-ts",
                now=now,
                allow_private=True,
            )
            wid = item["id"]
            try:
                baseline = watchers.check_watcher(
                    db,
                    wid,
                    fetcher=baseline_fetcher,
                    now=now,
                    sender=guarded,
                    ledger_path=ledger_db,
                    policy_path=policy_path,
                    allow_private=True,
                )
                changed = watchers.check_watcher(
                    db,
                    wid,
                    fetcher=changed_fetcher,
                    now=now + 60,
                    sender=guarded,
                    ledger_path=ledger_db,
                    policy_path=policy_path,
                    allow_private=True,
                )
                repeat = watchers.check_watcher(
                    db,
                    wid,
                    fetcher=changed_fetcher,
                    now=now + 120,
                    sender=guarded,
                    ledger_path=ledger_db,
                    policy_path=policy_path,
                    allow_private=True,
                )
                if ledger_db.is_file():
                    with closing(outbound_bus.connect(ledger_db)) as ldb:
                        row = ldb.execute(
                            "SELECT state FROM outbound_message ORDER BY created DESC LIMIT 1"
                        ).fetchone()
                        if row is not None:
                            ledger_state = row["state"]
            finally:
                try:
                    if watchers.get_watcher(db, wid) is not None:
                        watchers.set_status(db, wid, "paused", now=now + 180)
                        watchers.remove_watcher(db, wid)
                finally:
                    remaining_watchers = len(watchers.list_watchers(db))
                    summary_after_cleanup = watchers.summary_readonly(watcher_db)

    temp_dir_removed = temp_root is not None and not temp_root.exists()
    cleanup_verified = (
        remaining_watchers == 0
        and isinstance(summary_after_cleanup, dict)
        and summary_after_cleanup.get("total") == 0
        and temp_dir_removed
    )
    return {
        "status": "ok",
        "baseline": baseline,
        "changed": changed,
        "repeat": repeat,
        "sender_calls": guarded.calls,
        "sent_bodies": guarded.bodies,
        "sender_errors": guarded.errors,
        "ledger_state": ledger_state,
        "remaining_watchers": remaining_watchers,
        "summary_after_cleanup": summary_after_cleanup,
        "temp_dir_removed": temp_dir_removed,
        "cleanup_verified": cleanup_verified,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ts", default=DEFAULT_BASELINE_TS)
    parser.add_argument("--changed-ts", default=DEFAULT_CHANGED_TS)
    parser.add_argument("--now", type=int, default=1796391900)
    parser.add_argument(
        "--send-real-qq",
        action="store_true",
        help="Explicit opt-in for operator acceptance only: use schedule_runner.load_qq_sender() once.",
    )
    args = parser.parse_args(argv)
    sender = None
    if args.send_real_qq:
        from assistant_cli import schedule_runner
        sender = schedule_runner.load_qq_sender()
    result = run_oneshot_acceptance(
        sender=sender,
        baseline_ts=args.baseline_ts,
        changed_ts=args.changed_ts,
        now=args.now,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["cleanup_verified"] else 2


if __name__ == "__main__":
    sys.exit(main())
