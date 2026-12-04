# 第二阶段开发 Goal（Dot / Grok Bot 体验升级 + 先回应再办完回传机制）

请在第一阶段最终提交的 `main` 上继续执行。启动后请先将 `/var/lib/pa-night-1204/phase2-goal.md` 复制为仓库内的 `docs/goal-2026-12-04-phase2-dot-experience.md`，提交并推送 `main`，再按顺序完成以下 4 个里程碑。

## 运行环境与明确排除项

- 运行用户为 `ubuntu`（免密 `sudo` 与完整主机访问权限），工作目录为 `/var/lib/pa-night-1204/repo`。
- **明确排除项（需要真机/人工登录验证的先不处理）**：
  1. **严禁向本人真实 QQ / 手机发送任何测试消息**，禁止主动触发真实早报或主动提醒推送。
  2. 不做手机位置与 Android 真机配对。
  3. 不尝试真实第三方账号登录（Claude、Codex、B 站、X 等）。
  4. 不等待外部真实事件。
  5. 严禁触碰、修改或停止监控与告警单元（`pa-night-1204-*`）。
  6. 严禁将真实数据库、凭证、私钥、聊天记录或备份提交到 Git。

---

## 四个里程碑（按顺序执行）

### 里程碑 1：Dot 式“先回应一声 + 耗时完成再回复”机制（Fast-Ack + Async Final Delivery）

像职场里收到交代先回一句“收到，我去查/处理一下，好了发你”，耗时任务完成后再把最终结果发回来：

1. **快慢分流与短暂回声窗口**：
   - 在 `assistant_cli/agent_runtime.py` 中，将首次同步等待拆分为两段（例如约 `6` 秒的快速完成窗口 `PA_FAST_ACK_WAIT`）：
     - 如果请求在快速窗口内完成（普通快答、简单查询），**只返回最终结果**（不发多余的两条消息）。
     - 如果超过快速窗口仍在执行（或主脑忙、带图处理、工具链较慢），`submit()` 返回带简短确认语的未决响应：`{"pending_turn": ident, "ack": "<自然简短的一句确认>"}`。
   - 确认语（`ack`）根据消息内容和附件简短自然生成（一句短话，例如看图、查资料、整理文件或处理日程的对应回应，不要模板腔、不啰嗦），并确保即时控制指令（`/stop`、`暂停助手`、`继续助手`、`取消助手`、`后台任务状态`、`暂停后台任务`、`继续后台任务`）**绝不**发出额外 ack。
   - **关键约束**：`ack` 绝对不能把 `turn` 当作已完成（`turn.state` 仍保持 `working`/`queued`），后续轮询 `pending_turn` 仍能正确拿回最终答案；同一 `message_id` 重放时，持久记录 `ack_sent` 标记，绝不重复发第二遍 ack。

2. **两阶段 QQ 网关投递链路**：
   - 更新 `assistant_cli/qq_chat.py`、`assistant_cli/qq_memory.py`、`deploy/prepare_qq_entry.py` 以及现网 QQ 入口（`/opt/personal-assistant/qq-bot.py` 的托管模板与 `deploy/deploy-core-release.sh`）：
     - `qq_chat.request()` 收到 `{"pending_turn": ..., "ack": ...}` 时，支持可选异步回调/两阶段返回，让 `qq-bot.py` 的 `on_msg` 先通过 `api.send_text("c2c", event.chat_id, ack, reply_to=event.message_id, markdown=False, retries=1)` 立即发出确认（`qqbot_agent_sdk` 的 `build_text_body` 已自动递增 `msg_seq`）。
     - 发送完 `ack` 后继续异步等待 `pending_turn` 的最终结果；最终结果返回后再次发送给本人。若因腾讯被动回复时间窗口过期（超过 5 分钟）导致带 `reply_to` 失败，优雅降级为不带 `reply_to`（或只记未确认而不死循环重试）。
     - 若任务被 `/stop` 中断，仍按真实停止结果回复最终消息。

3. **单元测试**：
   - 补充完整单测，覆盖：快答仅发 1 条最终回复；慢任务先发 1 条短 ack + 完成后发 1 条最终回复；重复 `message_id` 重放不重复发 ack；控制口令不发 ack；被动回复窗口过期降级处理。

---

### 里程碑 2：Dot / Grok Bot 四层记忆架构升级

将记忆系统从“纯正则提取 + 窄词表召回”升级到与 Dot / Grok Bot 对齐的四层结构（全部遵守 `forget_version` 遗忘隔离与本人作用域）：

1. **常驻核心记忆层（Core Memory Packet）**：
   - 在 `assistant_cli/owner_context.py` 与 `assistant_cli/memory_ops.py` 增加精简的 `core_memory_packet`（按约 1.5k–2.5k 字节预算控制，优先保留生效中的 baseline 与当前有效 exception，严格按 `forgotten IS NULL` 过滤）。
   - 在 `agent_runtime.py` 会话首次初始化（prime）以及 `memory_revision` 发生变化时自动注入核心记忆摘要，避免因未命中硬编码同义词表而遗漏“我通常/我不喜欢/按我的习惯”等跨话题长期偏好。

2. **历史原对话检索（Past Chats Recall）**：
   - 在 `assistant_cli/agent_runtime.py` 中不再把 `turn` 表裁到只剩 12 条（改为保留滚动归档，例如最近 500 条），并建立 SQLite FTS5 索引（`turn_fts`，支持中文分词/trigram 或子串兜底检索）。
   - 通过 `owner_tools`（如 `history` 子命令）与 `qq_chat.py` 暴露可控的历史原对话检索能力：主脑说“还是按我们上周聊的来”时可按关键词与时间窗口找回原对话片段。
   - **遗忘严格生效**：被 `forget()` 标记的 `source_message_id`、片段或早于遗忘受影响范围的记录，在历史检索中同样被过滤排除。

3. **持续工作笔记（Working Notes）**：
   - 在工作区建立 `notes/` 长期工作笔记目录约定；在 `agent_runtime.py` 的工作区索引中优先摘要展示 `notes/*.md`，并更新 `agent/skills/memory-and-profile/SKILL.md` 指导主脑将跨天持续事项、调研结论与工作约定沉淀到可读 Markdown 笔记（SQLite 仍为事实与版本唯一写入口）。

4. **后台异步 LLM 记忆整理器升级**：
   - 升级 `assistant_cli/memory_ops.py` 的 `memory_event` 后台提取链路，支持可插拔的语义提取器接口（由当前配置的主脑/轻量模型异步提取偏好、决定、一次性例外区间与更正关系，保留既有正则 `infer()` 作为离线/降级兜底）。
   - 严格校验提取器输出 JSON Schema、幂等 `operation_key`、`expected_forget_version` 冲突压制与来源可追溯性；用假 CLI 测试夹具完成端到端单测，不依赖真实外网调用。

---

### 里程碑 3：本地 MCP Server 工具层升级

1. **纯标准库本地 MCP Server（`assistant_cli/owner_mcp_server.py`）**：
   - 基于 Python 标准库实现 stdio JSON-RPC 2.0 MCP Server（支持 `initialize`、`notifications/initialized`、`tools/list`、`tools/call`）。
   - 将现有 `owner_tools` 全部核心能力（`memory`、`profile`、`reminders`、`schedule`、`brief`、`knowledge`、`reset`、`follow`、`ops`、`progress`、`project-control`、`project-message`、`orders`、`location`、`history`）以及工作区交付 `deliver_tool` 封装为带清晰 JSON Schema 的 MCP 工具。
   - 工具调用继续通过现有的本机 Unix Socket（`/run/pa-qq-chat/chat.sock` 与 `/run/pa-owner-agent/agent.sock`）转发，**完全保留原有的账号隔离、凭证隔离与权限边界**。

2. **接入 `agent_runtime.py`**：
   - 在 `agent_runtime.py` 的 ACP `session/new` / `session/load` 中将 `owner_mcp_server.py` 注入 `mcpServers`，并适配 Claude Code / Codex CLI 适配器配置；同时保留 `python3 -m assistant_cli.owner_tools` 命令行方式向后兼容。
   - 更新 `deploy/stage-files.txt`，并使用假 MCP 客户端 / ACP 夹具编写完整单元测试。

---

### 里程碑 4：功能底座收敛与最终统一部署回归

1. **架构收敛文档与清理检查**：
   - 更新 `docs/architecture.md` 与 `docs/progress.md`，明确后续新增个人功能统一走 **`Agent Skills + 通用主动调度引擎 + 统一投递账本 + 本地 MCP Server`** 底座；确保既有的 08:30 早报与重置提醒链路兼容无损。
2. **最终统一部署与全量回归**：
   - 使用 `deploy/deploy-core-release.sh`（同步包含新版 `qq-bot.py` 两阶段回复支持与所有新增文件）完成单提交生产切换。
   - 运行 `python3 deploy/check_stage_manifest.py --root .` 与全量 `python3 -m unittest discover -s tests -v`，确认全部通过。
   - 验证现网四大核心服务（`pa-qq`、`pa-qq-chat`、`pa-owner-agent`、`pa-qq-delivery`）全部 `active`、各 Unix Socket 可连通（严禁向本人 QQ 发测试消息）。
   - 提交并推送 `main`，向 `/var/lib/pa-night-1204/phase2-progress.txt` 写入完成记录，并将最终推送的 40 位 SHA 写入 `/var/lib/pa-night-1204/phase2-completion`。

---

## 执行与完成协议

1. **每完成一个里程碑**：按文件提交到 `main` 并执行 `git push origin main`，更新 `docs/progress.md`，向 `/var/lib/pa-night-1204/phase2-progress.txt` 追加一行带北京时间时间戳的状态摘要。
2. **全部完成后**：将最终已推送到 `origin/main` 的 40 位 SHA 写入 `/var/lib/pa-night-1204/phase2-completion`（仅一行 SHA），随后结束本 Goal。
3. **遇到不可恢复阻塞时**：将单个错误码（`disk`、`memory`、`rate_limit`、`provider_error`、`service_failure`、`sync_failure`、`goal_stalled` 之一）写入 `/var/lib/pa-night-1204/phase2-worker-issue` 后立即停止。
