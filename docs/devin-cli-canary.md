# Pinned Devin CLI synthetic integration

Run `python -m assistant_cli.devin_canary --binary /absolute/path/to/devin` on a
dedicated nonroot service account that is already signed in. The wrapper makes
a single bounded local CLI call for a hard-coded fictional fixture. It never
takes private records, changes billing, logs a prompt or raw response, or runs
a cloud session. The binary build, recent model inventory and response schema
must match; provider schema changes should be checked on the signed-in host.
Fresh working directories and tool-deny rules are safeguards for the canary,
not a filesystem sandbox. No retries, automatic paid fallback or other models.

The production service can use the selected model when it is free or within
an authorized included plan quota. The included-quota path should only be
enabled when a provider-side account limit prevents spillover or an explicit
per-request no-overage option is verified. A price label alone cannot prove
that either limit exists. Do not enable auto-reload, buy credits, or change a
subscription as part of the integration. Until that account guard is verified,
this synthetic runner uses the existing free-only preflight. See
[Devin plan and on-demand usage](https://docs.devin.ai/admin/billing/self-serve#on-demand-credits).

The same account can run `python -m assistant_cli.public_highlight --binary /absolute/path/to/devin`
for one public daily brief preview. It constructs candidates locally from a recent upstream
release and dated, reviewed public offers. The selected ID resolves to the original text, date
and source. The output records whether the CLI or the local fallback made the selection.
