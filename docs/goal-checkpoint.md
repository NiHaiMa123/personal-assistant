# Opt-in checkpoint pause/resume deployment shape

This candidate provides cooperative pause/resume only for work orders that opt
in to the local checkpoint protocol. It is **not** evidence that an arbitrary
uninstrumented Devin Goal can be paused. It is not tmux-native pause and never
uses Ctrl+C, SIGSTOP, `/goal resume`, or arbitrary terminal command injection.
The watcher remains attach-only and must not spawn or respawn the terminal.

## Fixed checkpoint worker launcher

Checkpointed work must not depend on the terminal's current working directory.
The real background terminal can be running an older protected checkout in
which `assistant_cli.goal_checkpoint` does not exist. Checkpointed dispatch and
quiet worker instructions therefore use only a fixed versioned launcher:

```text
/usr/bin/python3 -I -B /opt/pa-goal-checkpoint/<version>/checkpoint_launcher.py ...
```

The versioned directory contains exactly:

```text
checkpoint_launcher.py
checkpoint-manifest.json
watch.py
pythonlib/assistant_cli/__init__.py
pythonlib/assistant_cli/checkpoint_exec.py
pythonlib/assistant_cli/goal_checkpoint.py
pythonlib/assistant_cli/project_control.py
pythonlib/assistant_cli/project_requests.py
```

`checkpoint-manifest.json` binds the exact SHA-256 of every file. The launcher
verifies the manifest before importing anything, inserts only the co-located
`pythonlib` into `sys.path`, and exposes only the two worker tools named
`checkpoint` and `requests`. It is not a general module runner and performs no
`cat`/file-read action for user text. Python `-I -B` ignores `PYTHONPATH`,
user site configuration, and the shadowing `assistant_cli` package that may
exist in the terminal cwd.

Production installation must be root-owned and not group/other writable. Independently review and stage the exact pinned source into a root-owned directory with non-writable ancestors before running the installer. Never run installer code from a service-owned or changeable checkout as root. Build
with `--require-root-owner`; the resulting launcher refuses to run if the
layout is not root-owned. The scratch tests use the same digest-paired layout
owned by the test user because the development account cannot create root-owned
files; the production ownership check itself is tested as a negative fixture.

`deploy/install-checkpoint-code.sh` is the operator-only installer shape. It
requires root, creates a new `/opt/pa-goal-checkpoint/<version>` directory,
refuses to overwrite an existing version, copies the digest-manifested files,
and sets root ownership/modes. It is not run by the watcher or by this
repository test suite.

Shell text sent to the worker is assembled with `shlex.join`. Queue and
checkpoint database paths must be absolute. The only variable value in a
checkpointed dispatch is the generated immutable 32-hex request/job ID. The
private original text and task body remain rows in the private queue and are
never sent as terminal keystrokes. Ordinary uninstrumented orders keep the
existing `python3 -m assistant_cli.project_requests` instruction unchanged.

## Checkpointed work-order and queue identity

A pausable order is created with `submit_checkpoint_order` or the equivalent
CLI. In addition to the older private quiet instructions, the queue database
now has a structured sidecar table:

```text
checkpoint_order_identity(
  request_id PRIMARY KEY,
  job_id,
  namespace,
  session_id,
  spec_sha256,
  created
)
```

The owner row and this sidecar row are inserted in one queue transaction. The
namespace is exactly `pa-goal-checkpoint/v1`. The same immutable 32-hex ID is
the owner request ID, sidecar request ID, and checkpoint job ID. Update/delete
triggers make the sidecar immutable against accidental local rewrites; a
present but mismatched row is corrupt/ambiguous and never downgrades the order
to an ordinary uninstrumented row. This means the watcher and worker do not
need to parse user text to decide whether a row is checkpointed.

A submission first registers the immutable checkpoint job and then commits the
queue row plus sidecar identity. A crash between those operations can leave an
orphan checkpoint registration with no dispatchable queue row. That is
deliberate fail-closed behavior; it never creates work under another ID. The
orphan can still make owner-level control ambiguous because it is an unfinished
checkpoint job, so an operator must inspect and retire it manually before
registering another opt-in job for that session. This is part of the documented
two-store limitation, not an automatic cleanup permission.

The quiet instructions use the fixed launcher for `begin`, `complete`, and
`checkpoint-pause`. Owner-visible readbacks still redact the exact session
label. The exact session remains only in private instructions, private local
state, and structured control bindings.

## Exact control binding

Control requests do not mean “the currently active job”. They carry immutable
structural identity:

```json
{
  "job_id": "...",
  "namespace": "pa-goal-checkpoint/v1",
  "session_id": "...",
  "spec_sha256": "...",
  "created": 0
}
```

The enqueue path copies that binding only from a fresh watcher-written
structured `status.json` snapshot (maximum age 30 seconds), never model output
or terminal screen text. Stale, missing, malformed, or ambiguous snapshots do
not produce control files.

Atomic control files are validated when scanned and again after the watcher
wins the atomic claim. Filename, token, nanosecond sequence, schema, freshness,
namespace, and binding must match exactly. The watcher verifies the same
binding against durable checkpoint SQLite state before invoking the state
machine. Therefore a delayed pause bound to finished job A cannot pause job B
in the same session. Legacy unbound files, changed identity, completed jobs,
expired requests, and multiple unfinished jobs fail closed.

Token reuse is idempotent only for the exact same job/session/action/sequence;
conflicting reuse is rejected. Old duplicate resume recovery cannot undo a
newer pause. Runtime control files survive watcher restart, not a promised full
machine reboot.

## Pause, hold, resume, and same-row claim

Pause remains cooperative:

- no active step: the checkpoint becomes `paused`;
- active step with fresh heartbeat: it becomes `waiting_to_pause` and starts no
  later step after that step completes;
- stale/missing heartbeat: it fails closed as `unknown_step`;
- a crash after effects but before `complete` remains `ambiguous_active` /
  `unknown_step` and requires manual inspection.

When the worker observes `paused` before a new indivisible step, it invokes the
fixed `requests ... checkpoint-pause` command. That command is a hold receipt,
not a way to invent a pause. It validates the exact queue sidecar identity
against the durable checkpoint database and requires `paused`, no active step,
and a still-held pause before atomically changing the same claimed row to
`checkpoint_paused`. If validation fails, the row remains claimed rather than
hiding uncertainty.

The watcher never writes the owner queue. In particular it no longer rewrites a
`checkpoint_paused` row back to `queued` and never moves work to another row.
After a resume changes durable checkpoint state to running/no-pause, the
watcher's read-only queue scan may select the **same** `checkpoint_paused` row
when all of these hold:

1. the queue sidecar identity exists;
2. namespace/session/spec/creation exactly match checkpoint SQLite state;
3. the effective checkpoint state is `running`;
4. `desired_pause` is false;
5. no active or unknown step is recorded.

The fixed worker `take` command then uses `BEGIN IMMEDIATE` on the queue and
updates only `WHERE id=<same id> AND state='checkpoint_paused'` (or `queued`
for a first claim). It validates exact checkpoint identity and durable
no-pause state before and after the queue update inside that queue transaction.
A duplicate claim loses atomically. A stale printed dispatch after a newer
pause fails closed and leaves the row `checkpoint_paused`.

### Two-SQLite-store limit

The queue and checkpoint databases remain separate SQLite stores. There is no
way for the worker to make one fully atomic cross-store transaction without
granting it checkpoint write coupling or redesigning the storage. The candidate
therefore deliberately uses selective fail-closed behavior:

- queue claiming is atomic with respect to all queue writers;
- exact identity/no-pause validation occurs before the queue update and again
  before commit;
- if a pause lands in the tiny residual window after commit, the claim itself
  has no external side effect and `begin_step` is still the final mandatory
  gate before real work;
- held, active, unknown, missing, mismatched, or ambiguous state refuses the
  claim rather than retrying possible effects.

This is the safe conservative shape for the existing two-store deployment. A
single transactional store or a separately authorized checkpoint-claim service
would be required to eliminate the residual race entirely.

## Dispatch selection and ordinary orders

The watcher reads the queue with SQLite `mode=ro`. It does not create or
migrate the queue and does not write it. Ordinary queued rows retain legacy
oldest-first behavior. A bound checkpointed row that is missing exact identity,
held, active, unknown, or incomplete is skipped. A legacy checkpointed row
without structured sidecar identity is ambiguous and is not mistaken for an
ordinary row. Ordinary rows behind a held checkpoint row remain dispatchable.

Checkpointed rows are dispatch candidates only when the fixed code layout is
complete and digest-valid. If `PA_GOAL_CHECKPOINT_CODE` is absent or invalid,
they fail closed while ordinary rows remain unchanged. Generic Goal-wide nudges
remain suppressed while checkpoint state is paused or uncertain.

## Persistent state and systemd boundary

The watcher still uses:

```text
ProtectSystem=strict
ReadWritePaths=@ROOT@/checkpoint-state
```

It deliberately does **not** receive write access to `qq-inbox`, the whole
project root, or unrelated paths. The runtime control directory remains the
existing `/run/pa-project-goal` runtime directory. The checkpoint database is
mode `0600` in a dedicated `0700` `checkpoint-state` directory.

The checkpoint watcher drop-in also sets:

```text
Environment=PA_GOAL_CHECKPOINT_CODE=@CHECKPOINT_CODE@
BindReadOnlyPaths=@CHECKPOINT_CODE@/watch.py:/usr/local/lib/pa-project-goal/watch.py @CHECKPOINT_CODE@/pythonlib:/usr/local/lib/pa-project-goal/pythonlib
```

The root-owned versioned code directory therefore supplies exactly the reviewed
watcher and small Python module subset. The watcher itself also runs with
Python `-I -B` and bootstraps only its sibling `pythonlib` when installed in
that shape. The mutable project checkout is not the service Python library and
is not needed by the checkpoint worker launcher.

A dedicated future service UID/path such as `/var/lib/pa-goal-checkpoint` would
be stronger than the same-`pa-brain` project-tree state path. Do not expand
permissions to work around that; provision the narrow ownership deliberately if
and when an operator approves it.

## Validation

Focused validation is synthetic/disposable only:

```sh
python3 -m unittest \
  tests.test_goal_checkpoint \
  tests.test_project_control \
  tests.test_project_requests \
  tests.test_goal_deploy_shape -q
python3 -m deploy.goal_checkpoint_oneshot
```

The deployment-shape fixture covers:

- launcher execution from an old cwd containing a shadowing `assistant_cli`;
- path quoting with spaces;
- digest-paired module verification and tamper rejection;
- the production root-ownership marker as a negative nonroot fixture;
- read-only watcher selection of `checkpoint_paused` rows;
- pause → completed step held → resume → same immutable ID claimed;
- duplicate claim refusal;
- watcher restart/duplicate control recovery without queue rewrite;
- stale dispatch refusal after a newer pause;
- active/unknown and mismatched identity refusal;
- baseline ordinary uninstrumented order selection and instruction shape.

No test contacts QQ, production systemd, production queue state, credentials,
a phone, or a real production terminal.

## Operator rollout plan (not performed here)

1. choose the reviewed commit SHA as `<sha>` and build the normal staging
   bundle; run the goal-checkpoint oneshot from the extracted bundle;
2. on the target host, as root, run:

   ```sh
   sh ROOT_STAGED_SOURCE/deploy/install-checkpoint-code.sh ROOT_STAGED_SOURCE /opt/pa-goal-checkpoint/<full-40-character-sha>
   ```

   The installer must refuse if the versioned directory already exists. Do not
   mutate an old version in place;
3. verify `/opt/pa-goal-checkpoint/<sha>` is root-owned, files are mode `0444`,
   directories `0755`, and `checkpoint-manifest.json` matches the reviewed
   files;
4. create or verify `PROJECT_ROOT/checkpoint-state` as a dedicated directory
   owned by the watcher service user with mode `0700`; do not reuse QQ,
   repository, runtime, or other in-use directories;
5. render the checkpoint watcher drop-in with
   `@CHECKPOINT_CODE@=/opt/pa-goal-checkpoint/<sha>` so the service uses the
   fixed watcher/pythonlib and exports `PA_GOAL_CHECKPOINT_CODE`;
6. render the base unit with `PA_GOAL_CHECKPOINT` pointing to the exact SQLite
   file and only `ReadWritePaths=@ROOT@/checkpoint-state`; do not grant the
   queue or project root;
7. reconcile older watcher bind-mount drop-ins so exactly one reviewed watcher
   implementation is active; keep attach-only/no-respawn behavior;
8. configure whichever operator-only submission path creates checkpointed
   orders with the same `PA_GOAL_CHECKPOINT_CODE` or pass `--checkpoint-code`
   explicitly. Ordinary QQ ingress does not need this variable;
9. run `systemd-analyze verify` on the rendered unit, test one synthetic
   ordinary order and one disposable checkpointed order, then reload/restart
   only the watcher after acceptance;
10. rollback by restoring the previous watcher projection/unit and restarting
    the same watcher. Do not delete checkpoint SQLite state; it is audit state
    needed to avoid blind retries.

## Disposable native CLI acceptance plan (future)

Do not run this against production. With owner approval, use a temporary
project root, temporary tmux socket, disposable Git checkout, and a real Devin
CLI session operating only on synthetic files:

1. start the real CLI manually in tmux; the watcher must not spawn/respawn it;
2. install the versioned launcher in a scratch root-owned or user-owned test
   layout as appropriate to the fixture;
3. submit a checkpointed order with harmless file-writing steps;
4. verify initial dispatch contains only the fixed command and generated ID;
5. pause during an active step, observe `waiting_to_pause`, complete it, and
   verify the row becomes `checkpoint_paused` without starting the next step;
6. make the queue read-only to the watcher and verify it still selects the same
   `checkpoint_paused` ID only after durable resume;
7. test duplicate take, watcher restart recovery, a newer pause racing a stale
   printed resume dispatch, and unknown active-step refusal;
8. verify completed steps report `skipped_checkpointed` and effects happen once;
9. verify ordinary uninstrumented dispatch remains unchanged;
10. inspect evidence sufficient to show no Ctrl+C, SIGSTOP, `/goal resume`, or
    arbitrary command feed was used.

Only then may the capability be described as accepted for instrumented
checkpoint jobs. It still is not a generic pause primitive for existing Goals.

## Prior native CLI pilot evidence

A disposable real Devin CLI session previously ran the cooperative checkpoint
fixture twice under the same job and native session. Step two accepted pause
while running; the pending third step did not begin until the same checkpoint
resumed. Both completed steps reported skips and step three ran exactly once.
That pilot did not test this deployment-shape integration, production daemon
behavior, QQ transport, root-owned launcher installation, or the read-only
watcher queue boundary.
