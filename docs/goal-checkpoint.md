# Opt-in checkpoint pause/resume for background work items

This candidate adds a cooperative checkpoint protocol. It is **not** evidence
that an uninstrumented Devin Goal can be paused, and it is not a tmux-native
pause. The real CLI check showed that Ctrl+C can cancel the current subprocess
and leave an idle `Canceled` prompt; this candidate never uses Ctrl+C, SIGSTOP,
`/goal resume`, or arbitrary terminal command injection for background Goal
control. The watcher remains attach-only and must not spawn or respawn the
terminal.

## Checkpointed work-order model

A pausable work order is created with
`assistant_cli.project_requests submit_checkpoint_order` or the equivalent CLI:

```sh
python3 -m assistant_cli.project_requests \
  --db PROJECT_ROOT/qq-inbox/requests.sqlite \
  --checkpoint-db PROJECT_ROOT/checkpoint-state/goal-checkpoint.sqlite \
  --owner-session QQ_OWNER_SESSION \
  --goal-session EXACT_DEVIN_SESSION --original PRIVATE_ORIGINAL \
  --task TASK_TEXT --steps step-a,step-b,step-c submit-checkpoint
```

The ordering and properties are:

1. a random immutable 32-hex local job ID is preassigned;
2. the same ID is used for the `owner_request` row and the checkpoint job;
3. the owner-request row keeps the QQ/readback session, while the exact background
   Devin CLI session ID and immutable step IDs are registered in
   `checkpoint-state/goal-checkpoint.sqlite` before the order is queued;
4. quiet checkpoint instructions are stored in the private work order. The
   terminal still receives only the generated request ID, never the private
   original text;
5. owner-visible order readbacks redact the control session label. The exact
   session remains only in private worker instructions, the private checkpoint
   database, and the private watcher runtime snapshot.

The worker must call `python3 -m assistant_cli.goal_checkpoint` immediately
before and after every indivisible step. `begin` is the point where additional
work can be refused; `complete` durably records the step result digest. A later
resume uses the same job and session identity and `begin` returns
`skipped_checkpointed` for completed steps.

Pause is cooperative, not instantaneous freezing:

- no active step: the job becomes `paused` immediately;
- active step with a fresh heartbeat: the job becomes `waiting_to_pause` and
  starts no later step after that step completes;
- stale/missing heartbeat: the job fails closed as `unknown_step` rather than
  claiming a safe pause;
- a newer resume can cancel `waiting_to_pause` only while the active step still
  has a fresh heartbeat.

A crash after a step's effects but before `complete` leaves `active_step`
behind. Re-entering it returns `ambiguous_active`; resume refuses to blind-
retry possible effects. Manual inspection is required before any future
operator-only recovery procedure is added.

## Exact control binding

The review-blocking retargeting case was: request pause while job A is active,
let A finish, register job B for the same session, then have the watcher consume
the old pause and accidentally pause B. Control requests therefore no longer
mean “the currently active job”. They carry an immutable structural binding:

```json
{
  "job_id": "...",
  "session_id": "...",
  "spec_sha256": "...",
  "created": 0
}
```

The enqueue path copies this binding only from a fresh local watcher-written
`status.json` snapshot (maximum age 30 seconds). That snapshot is structured
SQLite state published by the watcher; it is not model output and not terminal
screen text. If the snapshot is stale, missing, malformed, or ambiguous, no
control file is written.

The atomic control file is validated when scanned and again after the watcher
wins the atomic claim. Filename, token, nanosecond sequence, schema, freshness,
and binding must match exactly. The watcher then verifies the same immutable
binding against the durable checkpoint database before calling the state
machine. Consequences:

- an old request bound to finished job A is applied to no other job; it is
  rejected/recorded against A and cannot pause B;
- changed job identity/specification, a missing job, a completed job, an expired
  request, or multiple unfinished jobs for the same session are rejected;
- legacy control files without a binding are invalid and can never be
  redirected to a newer job;
- the binding session label is internal control-plane data and is not copied
  into user-visible project-control or order readback text.

Only one unfinished opt-in checkpoint job per session is supported by the
owner-level pause/resume control. Multiple unfinished jobs are ambiguous and
control is rejected rather than guessing.

## Race, malformed input, expiry, and restart behavior

Owner pause/resume requests are independent atomic inbox files, not a shared
`control.json`. The watcher atomically claims each request and writes a durable
processed result. A claimed but unfinished request remains in
`control-processing` and is reprocessed after watcher restart; the checkpoint
token dedupes a partially applied first attempt. SQLite `BEGIN IMMEDIATE`
serializes concurrent writers.

Requests use `(sequence, token)` ordering. A late older request is marked
`superseded` and cannot undo a newer request. Repeating a token is a duplicate
only when job ID, session ID, action, and sequence all match the recorded use;
any different reuse is rejected. In particular, recovery of an old duplicate
resume reconciles the paused order back to `queued` only while the checkpoint
is still verifiably running with no newer pause. If a newer pause has since
landed, the duplicate is recorded but does not requeue work.

Malformed JSON, malformed filenames, filename/sequence/token mismatches,
oversize input, future requests, and expired requests are not interpreted.
They are moved to a bounded `control-invalid` quarantine (32 entries) instead
of remaining as an unbounded expired queue. JSON input is read with a fixed
limit plus one byte; it is never fully read or truncated before the size check.
Processed control results are also retention-capped. The runtime files are
control metadata only and contain no private order text.

The checkpoint database is forced to mode `0600`. Control inbox state lives in
the watcher runtime directory and is preserved across a service restart by
`RuntimeDirectoryPreserve=restart`; preservation across a full machine reboot
is not claimed.

## Queue behavior

Uninstrumented orders do not become pausable. Without a fresh unique checkpoint
binding, pause/resume is rejected before entering the watcher inbox. Dispatch
selection skips only a queued row whose own matching checkpoint job is paused
or has an active step; ordinary queued orders remain dispatchable. The watcher
also reconciles a `checkpoint_paused` row back to `queued` when its own
checkpoint is verifiably running or complete; this is idempotent and does not
retry completed steps. Generic nudges remain suppressed while any checkpoint
job is paused or ambiguous because those nudges address the whole background
Goal.

## Persistent state and production-boundary observation

Read-only inspection on the VPS showed that the currently mounted production
watcher differs from the repository watcher: `pa-project-goal.service` uses a
drop-in bind mount from
`/opt/pa-project-goal-guard/7e82988ea5c936103d2226102b40afa5989e8aef/dot-attach-watch-guarded.py`
onto `/usr/local/lib/pa-project-goal/dot-attach-watch.py`, with
`ProtectSystem=strict` and no project-root `ReadWritePaths`. That production
service was not modified or restarted.

The candidate therefore uses a dedicated persistent state path, not the whole
project root:

```text
PROJECT_ROOT/checkpoint-state/goal-checkpoint.sqlite
```

The rendered service sets `PA_GOAL_CHECKPOINT` to that exact file and grants
only:

```text
ReadWritePaths=@ROOT@/checkpoint-state
```

It does **not** grant `ReadWritePaths=@ROOT@`. The runtime status/control
directory remains `/run/pa-project-goal`. Because the production root-owned
`/var/lib` state directory could not be confirmed as writable without making a
change, the minimal locally available candidate is a new sibling directory of
`repo` inside the existing nonroot project tree, owned by the same `pa-brain`
service UID and mode `0700`. This is still broader than a separate service UID;
do not expand permissions if a future operator can instead provision a dedicated
UID/path such as `/var/lib/pa-goal-checkpoint` with mode `0700`.

For code isolation, deployment should copy the reviewed watcher and the small
required `assistant_cli` subset into a versioned read-only directory such as
`/opt/pa-project-goal-checkpoint/<sha>/`, then project it into the service as
`/usr/local/lib/pa-project-goal/pythonlib` and exactly one reviewed watcher
file. Do not use the mutable project checkout as the service Python library.
The existing QQ/Telegram/model ingress and the loose handoff boundary are not
expanded; the watcher still sends only generated request IDs to the terminal.

## Validation

Focused validation is synthetic/disposable only:

```sh
python3 -m unittest \
  tests.test_goal_checkpoint \
  tests.test_project_control \
  tests.test_project_requests -q
python3 -m deploy.goal_checkpoint_oneshot
```

The fixture covers waiting-to-pause, checkpointed resume, delayed retargeting,
legacy unbound rejection, exact binding corruption/ambiguity, token reuse,
duplicate old resume after a newer pause, malformed/oversize/expired controls,
duplicate and racing requests, out-of-order suppression, commit/pause racing,
stale active-step refusal, restart recovery, split runtime/project roots,
ordinary-order passthrough, user-visible session redaction, and the intended
CLI entry points. It creates no real Goal and touches no production terminal.

## Operator deployment plan (not performed here)

This repository candidate is not installed. A later operator deployment should
be reversible and use a disposable acceptance fixture first:

1. build the normal staging bundle and verify it in a scratch directory;
2. copy the current deployed watcher, code projection, and systemd unit/drop-ins
   to timestamped backups; reconcile any existing watcher bind-mount drop-in
   (including the older native-goal guard) so exactly one reviewed watcher
   implementation is active;
3. install the reviewed watcher and required Python modules into a versioned
   read-only checkpoint code directory, render
   `pa-project-goal.service.d/checkpoint-watcher.conf` with that directory as
   `@CHECKPOINT_CODE@`, and project the module subset as
   `/usr/local/lib/pa-project-goal/pythonlib` for this service only;
4. create `PROJECT_ROOT/checkpoint-state` as a new dedicated directory owned by
   the service user with mode `0700`; do not reuse QQ, runtime, repository, or
   other in-use directories;
5. render the candidate unit with `PA_GOAL_CHECKPOINT` pointing at the exact
   database file and only `ReadWritePaths=@ROOT@/checkpoint-state`;
6. run `systemd-analyze verify` on the rendered unit, then reload systemd and
   restart only `pa-project-goal.service` after disposable acceptance passes;
7. confirm ordinary status and one ordinary synthetic uninstrumented queue row
   still work;
8. rollback by restoring the backed-up watcher/code projection/unit,
   daemon-reloading, and restarting the same watcher service. Do not delete
   `checkpoint-state/goal-checkpoint.sqlite`; it is the audit record needed to
   avoid blind retries.

## Disposable native CLI acceptance plan (future)

Do not run this against production. With owner approval, use a temporary
project root, temporary tmux socket, disposable Git checkout, and a real Devin
CLI session operating only on synthetic files:

1. start the real CLI manually in tmux (the watcher remains attach-only and
   must not spawn/respawn it);
2. submit a checkpointed order with three harmless file-writing steps;
3. request pause while step two is running and verify status says
   `waiting_to_pause`, not paused;
4. let step two finish; verify step three does not start and the same request
   becomes `checkpoint_paused`;
5. restart only the watcher process and verify durable state survives;
6. request resume; verify the same request ID is requeued, the completed steps
   report `skipped_checkpointed`, and step three runs once;
7. repeat with duplicate and reversed pause/resume submissions;
8. reproduce delayed binding explicitly: request pause for job A, finish A,
   register B for the same session, consume the old request, and verify B is
   not paused;
9. crash the worker inside a step before `complete`; verify resume refuses as
   `unknown_step`/`ambiguous_active` and no retry occurs;
10. inspect terminal input/screen evidence sufficient to show no Ctrl+C,
    SIGSTOP, `/goal resume`, or arbitrary command feed was used;
11. run a control case with an ordinary uninstrumented order and verify control
    is rejected while ordinary queue behavior remains unchanged.

Only after those observations may the capability be described as accepted for
**instrumented** checkpoint jobs. It still must not be described as a generic
pause primitive for arbitrary existing Goals.

## Native CLI pilot evidence

A disposable real Devin CLI session ran the same three-step fixture twice under the same job and native session. Step two accepted the pause request while it was running; the pending third step did not begin until the same checkpoint was resumed. Both completed steps reported skips and step three ran exactly once. The observer functions were exercised in separate processes. This is not a production daemon or QQ transport acceptance, and does not promise that a running indivisible step can be frozen.
