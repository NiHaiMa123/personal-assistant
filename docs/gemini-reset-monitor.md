# Gemini/Antigravity reset monitor candidate

`assistant_cli.gemini_reset_monitor` is an isolated candidate, not a deployed monitor. It polls only the bounded public `geminireset.com/history/` discovery feed and a bounded number of recent `/resets/.../` detail pages. The archive is a lead source, not proof. Each allowlisted X URL is independently checked through `publish.x.com` oEmbed for exact canonical URL, author, text and timestamp. No X login, private/undocumented X API, proxy evasion or paid API is used.

## State and alert semantics

- First successful initialization is a baseline and emits no old alerts.
- Post identity, story state and outbox fingerprints persist in a local SQLite file, so reruns and restarts do not duplicate events.
- A later self-contained broad confirmation linked to the same curated story emits one upgrade. Repeating it does not create another pending row.
- `planned`, `hint`, `confirmed` and `corrected` are distinct. Future promises and ambiguous replies are not completions.
- Explicit corrections are preserved in story state; a same-time or newer correction becomes the current assessment until a newer verified statement supersedes it.
- Feed, detail or original inspection failure returns `source_error` and advances no state/watermark. Failure is never treated as an empty feed.
- Only narrow Gemini quota/reset statements on Antigravity/AGY with broad user scope can become `confirmed`. Individual quota statements and unrelated product posts are out of scope.

## Linkage limitation

Archive detail grouping is reported as `archive_unverified_story_link`; `parent_verified` is always `false`. publish.x.com oEmbed verifies the original author/text/time but not direct reply parentage. Therefore the candidate may link a promise and confirmation at the curated-story level, but must not claim full direct reply coverage, direct parentage, absence of replies, or live handset receipt. Structured comments by non-allowlisted authors are ignored as leads. A future operator-supplied authorized X v2 lookup export could establish direct parents, but this candidate does not require or use one.

## Local deterministic acceptance

```sh
python3 -m unittest tests.test_gemini_reset_monitor -v
python3 -m deploy.gemini_reset_monitor_oneshot
```

The CLI fixture mode is only for acceptance data:

```sh
python3 -m assistant_cli.gemini_reset_monitor --db /tmp/monitor.sqlite --fixture-dir FIXTURE run
python3 -m assistant_cli.gemini_reset_monitor --db /tmp/monitor.sqlite --fixture-dir FIXTURE pending
python3 -m assistant_cli.gemini_reset_monitor --db /tmp/monitor.sqlite --fixture-dir FIXTURE ack ID...
```

Live read-only smoke, using a fresh throwaway DB so old events are baseline-only:

```sh
python3 -m assistant_cli.gemini_reset_monitor --db /tmp/gemini-monitor-smoke.sqlite --detail-limit 3 run
```

## Safe deploy/transport proposal

The service and timer templates are capture-only. Prepare a root-owned immutable release outside home directories, substitute @RELEASE@ in the service, and use its systemd-managed private state directory. Start it once and verify a successful baseline with no pending notifications before enabling the timer. This does not install or run any QQ sender. A separate single-sender transport may durably claim one pending row before sending and then mark it exactly `accepted` or `unknown`; it must not retry after an ambiguous send call. This avoids the read-pending/send/ack race and keeps capture isolated from transport. The monitor itself must remain sendless. Rollback is stopping the timer and removing only the new unit/drop-in; do not delete the state DB during rollback review.

非 root 捕获模板见 `deploy/systemd/pa-gemini-reset-monitor.service`；默认只写本地 SQLite pending，无 QQ 发送能力。传输必须由单独 sender durable claim 后只落 accepted/unknown，ambiguous 不重试。
