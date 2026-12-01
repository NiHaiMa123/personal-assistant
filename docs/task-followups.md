# Task follow-up previews

A reminder is not proof that a purchase renewed or that a task was completed.
Task revisions keep an operator-supplied deadline, its source and confidence,
the useful action window, and the owner's completion status separate. A future
scheduler should treat calendar wakes as prompts to query current state, not as
reminders in themselves.

- `python -m assistant_cli.tasks set <id> --title ... --due ... --opens ...
  --closes ... --evidence reported --source ... --expected 0` adds a task.
  Times are UTC Unix seconds. Use the current revision instead of zero to edit.
  For a date-only report, choose a conservative action window and preserve the
  original wording in the source; don't present the internal cutoff as a
  provider-confirmed time.
- `python -m assistant_cli.tasks show <id>` shows the latest version.
- `python -m assistant_cli.tasks history <id>` shows task revisions and their reminder states.
- `python -m assistant_cli.tasks preview` re-reads the current database and
  prints only items still inside their action window. It does not send anything.
- `python -m assistant_cli.tasks close <id> --status done --expected <revision>`
  records completion. Use `canceled` to stop regardless of outcome.


## QQ owner reminder front door

The owner can use natural language in the ordinary QQ conversation. The selected
native agent translates it into this narrow JSON and calls
`python3 -m assistant_cli.owner_tools reminders` (the JSON may be piped on stdin):

- `{"action":"create","title":"给朋友回电话","due":"2026-12-02 18:00","lead_minutes":30}`
- `{"action":"reschedule","title":"给朋友回电话","due":"2026-12-03 09:00","lead_minutes":30}`
- `{"action":"complete","title":"给朋友回电话"}` or `cancel` with the same exact title

Times in JSON are either future UTC Unix seconds or Beijing `YYYY-MM-DD HH:MM`.
The tool validates and stores tasks locally. Exact-title edits must match one
open task; explicit task IDs still require the current revision. The QQ chat
front door refuses `list`, `preview` and `unknown` for the model so private
titles are not exported merely because a model chose the wrong tool. Raw
profile and memory rows are not part of this tool.

## Local QQ reminder echo

Exact owner phrases `待办`, `待办列表`, `复查待办` and `未知回执` are answered
inside the local QQ chat service before the native agent. The service opens
the shared task store read-only and may show titles, deadlines, IDs, revisions
and unknown receipt states directly to the bound owner. Those titles do not
enter the agent context. Natural creation, rescheduling, completion and
cancellation still go to the native agent and its validated
`owner_tools reminders` schema, so the operation capability is preserved. The
outer hook can optionally intercept the same exact phrases when its Unix
account is explicitly granted read access, but the default release keeps the
read boundary in the pa-brain chat service. `enable-qq-reminder-titles.sh` is
the operator-only step that removes `PA_REMINDER_REVIEW_ONLY=1` after a release
containing this boundary is installed; the development session must not run it.

`pa-qq-task-remind.timer` is the production sending unit template. It uses the
already bound owner QQ channel, claims each task after re-reading its revision,
and records provider acceptance as delivery acceptance only. An exception or
missing receipt remains `unknown` and is never retried automatically; use the
existing reconcile command only after matching the provider result. The count-only
`pa-task-review.timer` and the sender share `/var/lib/pa-tasks/tasks.sqlite` with
group-limited access in the provided units.

## Import calendar tasks

From a shell on the machine holding the calendar export, run
`python3 -m assistant_cli.task_calendar --source planner < tasks.ics`.
Choose one stable source name per calendar. The command uses the same local
state location as `tasks preview`. Its output contains only aggregate counts.
Use `python3 -m assistant_cli.tasks preview` to see the titles and IDs of
currently actionable tasks locally.

This entry accepts UTF-8 iCalendar exports up to 1 MiB. Each open VTODO
requires a UID, SUMMARY and UTC DUE such as `20261201T010000Z`.
The review window opens 30 minutes before the deadline by default.
`--lead-minutes` changes the window on newly imported or revised tasks.
Times from the export carry reported confidence. VEVENTs and embedded alarms
are ignored. Date-only or floating deadlines, recurrences and meeting
scheduling messages require conversion before importing. The supported
component and property names follow [RFC 5545](https://www.rfc-editor.org/rfc/rfc5545).

For updates, keep the UID and increase SEQUENCE (initial default zero).
An old sequence is ignored. Conflicting content at the same sequence or an
independent local edit blocks the whole batch. Omitting a task leaves it
alone. An explicit COMPLETED or CANCELLED closes it and invalidates pending
previews. A closure arriving first still prevents late exports from reopening
the task. A new obligation after closure takes a new UID. SQLite commits the
source sequence and task revisions together. The importer retains the title,
deadline, source label and hashed identifiers required for review.

A successful local reserve means only that one worker may try the send. A
provider acceptance is not phone receipt or task completion. Ambiguous results
are held indefinitely instead of retried, even across edits, until reconciled.
A previous acceptance suppresses retries for the same underlying deadline even
when the wording or source changes. A replacement deadline may create a fresh
reminder. Any future sender must re-read just before claiming, use a short
request timeout, and preserve the claim on restart. An external send cannot be
atomic with a concurrent task update, so it must not start long after its claim.
The staged systemd timer runs the count-only preview once a minute. The Linux
drill uses two accelerated user-timer wakes against a synthetic database.

Use `python -m assistant_cli.tasks reconcile <id> <revision> <outcome>
--reference <provider-reference>` after an operator matches the provider
result to that exact reservation. Accepted outcomes record the receipt.
Use `not_delivered` only for a definitive negative result. A timeout or
missing receipt remains unknown. A verified negative ends that reservation;
the same revision cannot be reserved again. A newer open revision can become
eligible after review. Repeated or stale results return `{"updated": false}`.
Neither outcome closes the owner's task.

The VPS system timer was enabled on 2026-11-30. Its first observed natural
wake at 20:23 Beijing time exited successfully with zero eligible and zero
unknown. The service runs only the aggregate review, with a dynamic user,
private networking and its own state directory. A systemd drop-in selects the
verified release under `/opt/pa-task-review/`. Inspect it with
`systemctl status pa-task-review.timer` and
`journalctl -u pa-task-review.service`. To stop future wakes, the operator
can run `sudo systemctl disable --now pa-task-review.timer`.
