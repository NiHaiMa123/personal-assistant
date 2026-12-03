# 今晚开发 Goal（2026-12-04）

基线提交：`main@d001a91`（请以启动时实际 `HEAD` 为准）。

## 运行环境与权限说明

- 本轮运行于独立管理员工作目录 `/var/lib/pa-night-1204/repo`，运行用户为 `ubuntu`（具备免密 `sudo` 与完整主机访问权限），Devin CLI 为 `--permission-mode dangerous --respect-workspace-trust false`。
- Git 提交与推送已配置为 `main` 分支（`git push origin main`）；使用仓库既有作者身份提交，**严禁**将真实数据库、凭证、SSH 私钥、聊天记录、个人位置或备份提交到 Git。
- 已参考 `plan.md`、`README.md` 与 `docs/progress.md`，本轮重点推进仓库内可独立实现、可本地/隔离测试并可干净部署收敛的工程与能力项。

## 明确排除项（需要验证的先不处理）

1. **禁止向本人真实 QQ / 手机发送测试消息**，禁止主动触发真实早报推送或待办/提醒推送。
2. **不做手机位置与 Android 真机配对**（按既定状态搁置）。
3. **不尝试真实第三方账号登录**（Claude Code、Codex CLI、B 站、X 等）。
4. **不等待外部真实事件**（如真实 X 重置帖、次日 08:30 早报定时送达、真实外部软件版本发布）。
5. **严禁触碰、修改或停止监控与告警单元**：`pa-night-1204-monitor.service`、`pa-night-1204-alert.service`、`pa-night-1204-alert.timer`。

---

## 五个里程碑（按顺序推进）

### 里程碑 1：统一单提交生产发布收口与主机清理

- 新增 `deploy/deploy-core-release.sh`（支持 `--dry-run`、指定目标提交 SHA 以及回退），从单一 Git 提交干净部署 `pa-owner-agent`、`pa-qq-chat`、`pa-qq-delivery` 与 `pa-qq` hook。
- 清理零散的单文件 `BindReadOnlyPaths` 临时叠加 drop-in（`95-public-tools-1203.conf`、`96-qq-subtitle-entry.conf`、`97-round-control-1203.conf`、`99-follow-release.conf`、`99-memory-release.conf`），保留所有 `/var/lib/pa-*` 数据库、凭证、owner 绑定与现有定时器。
- 清理主机上的历史残留失败单元 `pa-history-fixture-b5a8cbfbc3b7.service`（`systemctl reset-failed`）以及误建的 0 字节文件 `/var/lib/pa-qq-delivery/ledger.sqlite?mode=ro`。
- 核对 `deploy/stage-files.txt` 完整性，运行全量 `unittest`，确认核心服务与 Unix socket 健康（不向 QQ 发任何消息）。

### 里程碑 2：按需加载的 Agent Skills 架构（`plan.md` 第 4 节）

- 新增 `agent/skills/<skill-name>/SKILL.md`，覆盖以下 7 个能力域：
  1. `memory-and-profile`
  2. `reminders-and-schedules`
  3. `brief-and-offers`
  4. `knowledge-and-search`
  5. `resets-and-subtitles`
  6. `file-delivery-and-workspace`
  7. `project-goal-and-ops`
- 将 `agent/assistant.md` 瘦身为常驻核心职责、授权边界、事实与出处纪律以及“按需读取对应 Skill 说明”的指引。
- 在 `assistant_cli/agent_runtime.py` 中增加轻量 Skill 索引加载器，会话启动时仅注入 Skill 名称、简短触发条件与路径（按需读取全文）；将 `agent/skills/**` 纳入 `deploy/stage-files.txt` 并补充单元测试。

### 里程碑 3：自然语言主动调度与周期唤醒引擎（`plan.md` 第 4 节）

- 新增 `assistant_cli/schedules.py`：基于 SQLite 的调度表，支持 `once` / `daily` / `weekly` / 轻量 cron（按 `Asia/Shanghai` 北京时间）、触发条件元数据、通知范围、修订号、`(schedule_id, revision, due_ts)` 原子领取、编辑/取消使旧领取失效、重启后错过到期项合并，以及限流防循环保护。
- 新增 `assistant_cli/schedule_tool.py`，并接入 `assistant_cli/owner_tools.py`（`schedule` 子命令）与 `assistant_cli/qq_chat.py`。
- 新增 `assistant_cli/schedule_runner.py` 以及 `deploy/systemd/pa-owner-schedule.service` 与 `.timer`，复用 `owner-agent` 运行时（带自发消息防循环护栏）。通过完整单元测试与隔离/dry-run 验证（不触发任何未经请求的主动 QQ 推送）。

### 里程碑 4：专属工作区后台进程管理与无头浏览器能力（`plan.md` 第 3 节）

- 新增 `assistant_cli/task_process.py`（按任务登记后台进程组 PGID、命令、日志路径与超时控制），接入 `assistant_cli/agent_runtime.py`，确保 `/stop` 或任务结束时干净回收整个进程组（`SIGTERM` → `SIGKILL`）。
- 在 VPS 安装 Playwright 与匹配版本的 Chromium（严格控制内存占用、启用 `--disable-dev-shm-usage`、严格超时与单实例上限，确保不挤占 `pa-qq` / `pa-owner-agent` 内存）。
- 新增 `assistant_cli/workspace_browser.py` CLI，供 `pa-owner-agent` 打开网页或本地 HTML、提取正文/标题并在当前工作区保存 PNG 截图（可直接对接 `deliver_tool`），具备内网/SSRF 防护与自动清理。补充单元测试及隔离本地 HTTP 截图测试。

### 里程碑 5：多主脑（Claude Code / Codex CLI）适配器与统一运维备份收口（`plan.md` 第 3、4 节）

- 替换 `assistant_cli/agent_runtime.py` 中的 `provider_not_devin` 占位分支，为 `claude` 与 `codex` 实现清晰的 provider 适配器（保持现有 Devin ACP 适配器不受影响），共享工作区、常驻提示、Skill 索引、图片输入、`owner_tools` 环境变量、超时与 `/stop` 取消机制；使用假 CLI 测试夹具完成验证（无需真实登录账号）。
- 扩展 `assistant_cli/ops_tool.py`，输出当前主脑 provider、调度计数与投递账本计数（只输出计数，不泄露私密内容），并补充统一的六库 + 工作区清单备份/校验 CLI 包装入口与测试。
- 使用 `deploy/deploy-core-release.sh` 执行最终单提交统一部署，跑通全量 `unittest` 回归，确认现网核心服务（`pa-qq`、`pa-qq-chat`、`pa-owner-agent`、`pa-qq-delivery`）全部 `active`，更新 `docs/progress.md`，提交并推送 `main`。

---

## 执行与完成协议

1. **每完成一个里程碑**：按文件提交到 `main` 并执行 `git push origin main`，同步更新 `docs/progress.md`，并向 `/var/lib/pa-night-1204/progress.txt` 追加一行带北京时间时间戳的状态摘要。
2. **全部完成后**：在确认所有 5 个里程碑测试通过、最终提交已推送 `origin/main` 后，将最终 40 位提交 SHA 写入 `/var/lib/pa-night-1204/completion`（仅一行 SHA），随后结束本 Goal。
3. **遇到不可恢复阻塞时**：将单个错误码（`disk`、`memory`、`rate_limit`、`provider_error`、`service_failure`、`sync_failure`、`goal_stalled` 之一）写入 `/var/lib/pa-night-1204/worker-issue` 后立即停止。
