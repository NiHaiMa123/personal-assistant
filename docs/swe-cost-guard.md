# SWE-2 evaluation cost guard

The owner QQ chat uses standard `swe-2-high` directly and surfaces provider
rate limits. The catalog checks and calendar cutoff below apply to the
separate evidence-selection runner.

The evaluation path fixes ordinary `swe-2-high` with Fast Mode off. It must
obtain fresh authenticated model inventory for the same account before each
evaluation and stop on missing, ambiguous, stale or paid metadata. Model-list
data is a preflight check, not a billing receipt or an entitlement guarantee.

[Devin's model documentation](https://docs.devin.ai/desktop/models) gives a
self-serve SWE-2 extra-usage pricing boundary after November 30, 2026 Pacific
time. [The plan announcement](https://devin.ai/blog/devin-teams-plan) also
describes included plan benefits. Don't infer unlimited free calls from that
combination. At 2026-12-01 08:00 UTC the known pricing window ends. The guard
stops one minute early so a bounded call need not straddle the change. Fresh
account-specific evidence and a review of the current terms are required before
a subsequent code change extends that boundary. There is no paid model fallback.

This is the tested policy layer only. A future adapter must validate the exact
CLI build/schema, bind inventory and invocation to the same account, use an
isolated no-tools session with timeouts, verify billed model identity if exposed,
and keep private facts out unless their transmission has been authorized. The
adapter must not mint a fresh timestamp from an old cached list. If these
constraints cannot be met, use the local result. Model output is an ID from
previously vetted evidence, not user-facing generated text. Nothing here is
enabled in the live QQ bridge, daily brief, or reminder sender.
