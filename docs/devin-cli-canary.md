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

## 生成带要点的隔离日报

在已有登录态的非 root 专用账号下运行以下命令，输出目录使用独立状态目录。

    python3 -m assistant_cli.public_brief --state-dir /private/report run --public --devin-binary /absolute/path/to/devin

采集器只读取一轮固定公开来源。模型候选限最近七天的已核验 Codex 稳定版和本轮官方文档匹配的有效权益。模型只返回编号；发布器将相应原始条目移到「今日要点」，保留日期、适用条件及出处。版本、费用、响应编号或调用失败时，按本地规则选择。无候选时省略要点。命令输出的 `lead.route`、`lead.evidence_id` 和 `lead.source` 记录数据库里实际保存的选择。再次采集时，条款有变的旧金额会从要点和正文中撤下。

上述参数仅对 `collect` 和 `run` 的 `--public` 模式生效。VPS 可用 `deploy/stage_release.py SSH_ALIAS --oneshot brief-highlight --model-user SERVICE_USER --model-binary /absolute/path/to/devin` 从提交的源码运行一次公开日报。服务采用临时状态目录，不安装定时器。项目现有定时模板继续使用默认采集命令。

此版本 CLI 将登录信息和会话库存放在同一数据目录。隔离服务将账号目录挂为只读，每次调用创建独立的 XDG 数据目录，通过符号链接让 CLI 读取已有登录文件。CLI 写入的会话、锁和缓存随调用结束清理。`lead.route` 为 `swe-2-high` 表示实际使用了模型选出的编号，为 `local_rules` 时可查看 `lead.fallback_reason` 了解回退原因。
