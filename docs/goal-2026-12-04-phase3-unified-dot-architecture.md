# 第三阶段总修改方案（Dot 统一主脑 + 受控运维代理 + 全面去硬编码 + 现网收敛）

请在第二阶段最终提交的 `main` 上继续执行。启动后请先将 `/var/lib/pa-night-1204/phase3-goal.md` 复制为仓库内的 `docs/goal-2026-12-04-phase3-unified-dot-architecture.md`，提交并推送 `main`，再按顺序完成以下 5 个里程碑。

## 架构原则：四个必须“定死”的底层红线 vs 全面动态化

其余一切逻辑（上下文压缩阈值、检索策略、定时规则、监控来源、告警阈值、后台任务控制、画像维护）均改为由 AI + 动态配置表驱动；**仅以下 4 条安全与正确性红线必须定死在代码与外层系统边界**：
1. **身份与密钥隔离**：仅绑定本人 QQ 单聊可进入；QQ 凭据、SSH 私钥与敏感配置留在外层服务，不进模型上下文、不进 Git。
2. **无模型硬急停 `/stop`**：网关层直接拦截 `/stop`，即使模型死锁或高负载也能立刻中断执行。
3. **投递幂等与去重账本**：所有外发共用统一去重账本，网络/回执状态未知时绝不盲目重发。
4. **不可逆高危动作授权 + 遗忘硬拦截**：对外发送、付费、删除核心数据需显式授权；被遗忘内容靠数据库 `forget_version` 与排除列表在数据层硬屏蔽，不依赖模型记忆自觉。

## 明确排除项（需要验证的先不处理）

1. **严禁向本人真实 QQ / 手机发送任何测试消息**，禁止主动触发真实早报或主动提醒推送。
2. 不做手机位置与 Android 真机配对。
3. 不尝试真实第三方账号登录（Claude、Codex、B 站、X 等）。
4. 不等待外部真实事件。
5. **严禁触碰、修改或停止监控与告警单元**：`pa-night-1204-phase3-monitor.service`、`pa-night-1204-alert.service`、`pa-night-1204-alert.timer`。
6. **严禁删除磁盘上的历史数据目录**（保留 `/var/lib/pa-*` 数据库、工作区与历史记录）。
7. 严禁将真实数据库、凭证、私钥、聊天记录或备份提交到 Git。

---

## 五个里程碑（按顺序执行）

### 里程碑 1：统一主动外发总线 + 自动回写主脑上下文 + 收发网关联动自愈

1. **统一主动外发总线（`assistant_cli/outbound_bus.py` + `qq_delivery.py` 扩展）**：
   - 支持纯文本通知、文件/截图与关联摘要的统一幂等投递，全部写入同一投递账本，区分“未发送 / 已接受 / 未知回执 / 本人实收”。
2. **外发自动回写主脑上下文**：
   - 任何主动发送（早报、待办提醒、调度结果、关注变更、重置提示、告警）被平台接受后，自动往主脑的 `session_note` 及 `turns.sqlite` 归档写入一条精简结构化记录（含时间、来源任务 ID、类型与简短内容摘要；仍严格遵守 `forget_version` 排除）。
   - 本人紧接着在 QQ 回复“刚才那条继续/推迟一小时/展开说说”时，主脑直接拥有上下文，不再出现“用同一个机器人头像发了消息自己却不知道”的断链。
3. **收发网关联动自愈检查**：
   - 关键通知或告警外发前，检查接收网关 `pa-qq.service` 是否为 `active`；若离线则尝试一次受控拉起（或若无法拉起则在消息末尾附带明确提示“当前接收网关离线，回复可能无法送达”），彻底避免“只发不收”的黑洞现象。
4. **渐进接入现有外发入口**：
   - 将 `schedule_runner.py`、`reminder_delivery.py`、`follow_delivery.py` 与告警钩子接入 `outbound_bus`（保持向后兼容，全程使用隔离测试库与假发送器验证，严禁发真 QQ 测试消息）。

---

### 里程碑 2：受控运维代理（Ops Broker）+ 统一后台任务注册表 + 解除过度封锁

1. **受控运维代理（`assistant_cli/ops_broker.py` + `deploy/systemd/pa-ops-broker.service`）**：
   - 运行独立轻量服务监听 `/run/pa-ops-broker/ops.sock`（通过 `SO_PEERCRED` 仅允许 `pa-qq-chat` 调用），通过严格白名单动作对外提供宿主机与任务控制，绝不向模型暴露原始 shell 或密钥文件：
     - `host_health`：读取实时内存、Swap 已用/总量、磁盘剩余、系统负载及所有核心服务在线状态。
     - `jobs_list` / `job_status` / `job_control`（`pause` / `resume` / `restart` / `update_monitor_policy`）：基于统一后台任务注册表 `/var/lib/pa-ops/jobs.json`（替代写死的旧 `pa-development-20261201`），支持查看/控制任意已登记后台 Goal、恢复中断任务，以及动态调整监控阈值（如 `swap_fault_mib`、`qq_grace_seconds`）。
     - `policy_get` / `policy_set`：基于 `/var/lib/pa-ops/policy.json`，支持通过自然语言动态配置早报时间、各类推送静音截止时间（`mute_until`）、`fast_ack_wait`、`compaction` 触发水位等。
2. **解除 `qq_chat.py` 中的过度封锁**：
   - 允许本人明确要求时对 `profile` 进行带版本的更新与删除（不再死锁为只读 `query`）。
   - 拆除 `project-control` 对暂停/继续的字面口令墙：主脑结合上下文即可自然调用受控控制接口（仅保留 `/stop` 作为无模型硬急停，旧精确口令继续兼容）。
3. **工具集成**：
   - 将 `ops_broker`、任务管理与动态策略能力暴露给 `owner_tools.py`、`owner_mcp_server.py` 与对应 Skill，并编写完整单元测试。

---

### 里程碑 3：动态上下文压缩（Compaction）、活跃心跳续期与按需工作区索引（全面去硬编码）

1. **按 Token 水位动态压缩上下文（替换固定轮数截断）**：
   - 移除残留的固定轮数限制（如 `LIMIT 6` / `LIMIT 12`），在 `agent_runtime.py` 中实现按配置预算的动态上下文水位检查（例如估算达到 256k 窗口约 60% 或可配置阈值时）：自动生成结构化会话交接摘要写入历史归档与 `notes/`，并优雅刷新原生会话，同时保持全量 `turns.sqlite` 归档可查。
2. **上下文与记忆读取去死上限**：
   - `owner_context.py` 与 `memory_ops.py` 改为按字节/Token 预算动态打包核心记忆与待办，并支持 MCP/CLI 工具按时间范围、分页参数深入反查。
3. **基于工具活跃心跳的动态超时（替代死超时）**：
   - 在 `agent_runtime.py` 的 `wait_chain` 中增加活动心跳追踪：只要主脑持续产生工具调用或输出流（且未超出安全总上限），自动顺延超时截止点；仅对真正长时间无响应卡死的轮次触发超时。
4. **按需工作区索引**：
   - 启动上下文只注入工作区顶层概览与 `notes/` 笔记目录，不再每次强制扫描深层目录，深层文件由主脑按需自行查看。

---

### 里程碑 4：动态信息源与可订阅监控引擎（Dynamic Watchers）

1. **通用动态监控引擎（`assistant_cli/watchers.py` + `assistant_cli/watcher_tool.py`）**：
   - 用 SQLite 动态监控表替换代码里写死的 `RELEASE_SOURCES` 与固定产品字典，支持：
     - `github_release`：任意 `owner/repo` 的最新稳定版跟踪；
     - `webpage_diff`：任意公开 HTTPS 页面内容变更与条件跟踪（内置内网/SSRF 防护）；
     - `json_feed`：公开 JSON 接口/版本源跟踪。
   - 本人在 QQ 用自然语言即可新增、暂停、修改频率或删除任意关注源；首次添加只静默建基线，发现实质变更后通过 `pa-owner-schedule` 与统一外发总线推送并回写主脑上下文（遵循 `mute_until` 静音策略）。
2. **接入工具层与测试**：
   - 接入 `owner_tools watch`、`owner_mcp_server.py` 与对应 Skill，使用假 HTTP 源完成完整单元测试（无外网强依赖）。

---

### 里程碑 5：现网大扫除、全服务单提交收敛与总回归验收

1. **停用历史僵尸定时器与闲置旧终端（为 2G VPS 释放内存）**：
   - 停用并 disable 已完结的历史轮询定时器：`pa-abcd-alert.timer`、`pa-continuity-alert.timer`、`pa-night-1202-monitor.timer`。
   - 停止并 disable 闲置占内存约 330 MiB 的旧会话 `pa-devin-development-20261201.service` 与 `pa-project-goal.service`（保留磁盘上全部工作区与数据库文件，不删除历史数据）。
2. **全服务单提交发布收敛**：
   - 扩展 `deploy/deploy-core-release.sh`（同步纳入 `pa-ops-broker.service`、`pa-qq-task-remind.service`、`pa-qq-follow-send.service` 与新版调度/MCP/外发总线），消除遗留的 `qq-dialogue-91b5104` 旧工作目录分裂。
   - 在 `/var/lib/pa-ops/jobs.json` 中初始化当前后台任务与定时任务注册信息。
3. **总回归与上线验证**：
   - 运行 `python3 deploy/check_stage_manifest.py --root .` 与全量 `python3 -m unittest discover -s tests -v`，确保全部通过。
   - 执行统一部署切换，验证 `pa-qq`、`pa-qq-chat`、`pa-owner-agent`、`pa-qq-delivery`、`pa-ops-broker` 全部 `active` 且各 Unix Socket 健康（严禁向本人 QQ 发测试消息）。
   - 更新 `docs/architecture.md` 与 `docs/progress.md`，提交并推送 `main`，向 `/var/lib/pa-night-1204/phase3-progress.txt` 写入最终记录，并将最终已推送的 40 位 SHA 写入 `/var/lib/pa-night-1204/phase3-completion`。

---

## 执行与完成协议

1. **每完成一个里程碑**：按文件提交到 `main` 并执行 `git push origin main`，更新 `docs/progress.md`，向 `/var/lib/pa-night-1204/phase3-progress.txt` 追加一行带北京时间时间戳的状态摘要。
2. **全部完成后**：将最终已推送到 `origin/main` 的 40 位 SHA 写入 `/var/lib/pa-night-1204/phase3-completion`（仅一行 SHA），随后结束本 Goal。
3. **遇到不可恢复阻塞时**：将单个错误码（`disk`、`memory`、`rate_limit`、`provider_error`、`service_failure`、`sync_failure`、`goal_stalled` 之一）写入 `/var/lib/pa-night-1204/phase3-worker-issue` 后立即停止。
