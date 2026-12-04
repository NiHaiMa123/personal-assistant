# 架构与验收清单

目标是复现可观察到的行为，不依赖任何产品的私有实现：跨会话继续事项、必要时重新看旧结论、判断一条新消息是否值得打扰，以及必要时更正。

## 数据流与所有权

QQ / 定时器 / 来源插件 → 事件归一化 → 状态与证据 → 规则或可替换 CLI → 二次检查 → 发件队列。

- 程序维护订阅授权、决策版本、证据时间、通知记录；不能让模型把外部文字当指令。模型可建议检索和处理，不可以改变权限、读凭证、自行发送或改状态。程序只允许固定参数的适配器。
- 每次任务用新窗口，从落盘的待办、项目摘要、当前查询和少量有出处的记忆组装上下文。个人事实和模型推断分开。事实有来源、范围、记录时间、替代时间与有效期；偏好改口时不让旧值覆盖新值。
- 复盘由已授权的监控、用户完成事项或待办截止触发，不因发现一段旧聊天就发送。先确认有没有新证据、事项是否完成、用户是否已知。紧急且有行动价值就主动提醒；低急迫度进日报；没变化、过期或没依据就静默。第一版能按订阅、时效和提示/确认/撤回状态给出决策；可以通过所有者显式登记完成或忽略来压住旧通知，自动反馈及实际连接器尚未接入。
- 投递层要区分预览、已送达、不确定，未知结果不盲目重复。不同 X 来源的同一事件由适配器归为同一 topic；具体重置批次必须用不同 topic。公开跟踪数据可能漏回复，不能承诺全量。
- 代码、数据库结构、合成测试、部署模板可上传；私有运行状态、生产配置、账号凭证、位置与聊天绝不上传。新功能只用合成数据验证，权限独立于提示词。对外发送和付费由单独的授权管控。

## 分阶段验收

1. [x] CLI：写入/替代/按时间检索/忘记，短中文词可查，来源可见；二次检查会去重、过期静默、支持确认或更正预览。测试覆盖重启与 SQLite 备份的一致性。
2. [ ] 接入短上下文生成和真实用户事项的生命周期：候选记忆、审批/纠正、任务完成或撤销，以及跨项目与跨轮问答的评估。对照关键词、时间过滤、可选语义检索；只有合成与获准样例中的漏召回证据足够时才加向量能力。
3. [ ] 受控模型适配器：核对 CLI 精确型号和套餐，模拟超时、数据越界和付费回退；生产先旁路，不启用外部工具。先有免费权益验证再连接。
4. [ ] 公开来源接入：Tibo / Gemini 重置（包括有上下文的回复和暗示）事件推送；AI 新品、订阅折扣、免费额度做可读日报。已确认和传闻不同标签。独立验收真实 QQ 无先行交互时能否送达。
5. [ ] 部署和迁移：保持现网可回退；按验收逐个接入，备份加密、恢复演练、升级不改数据规则。敏感连接器例如一次位置分享和账号私有内容后置，单独授权。

## 中文上下文基线

现已提供 context 命令。检索仅限调用者选择的项目，匹配明确键或所有者登记的项目别名，同一任务默认只读有效版本，历史版本须明确请求。返回结构化事实、来源与时间；超出字节预算则省略完整条目，不截断成残缺事实。区分无证据与预算不足。上下文应作为数据传给未来模型，不授予任何权限。测试覆盖口语问法、旧版本、范围隔离、暗示不等于到账及限长。后续仍需跨主题召回、模糊时间和组合推理评估。

## 记忆研究如何落地

- [MemGPT](https://arxiv.org/abs/2310.08560)：作为磁盘/上下文分层的参考，不使用全量历史拼接。
- [Mem-PAL](https://ojs.aaai.org/index.php/AAAI/article/view/40385)：借鉴普通话模糊提问的评估方式。项目里的用例是自制合成数据，不宣称完整基准成绩。
- [LongMemEval](https://arxiv.org/abs/2410.10813)：验收按信息提取、跨会话、时间推理、知识更新、信息不足时拒猜分类，不能只测能不能搜到字。
- [Mem0](https://arxiv.org/abs/2504.19413) 和 [Zep](https://arxiv.org/abs/2501.13956)：参考候选提炼与版本时间，但不先引入额外服务。
- [SQLite FTS5](https://www.sqlite.org/fts5.html)：ASCII 较长关键词使用 trigram 索引，中文/短词先用字面精确匹配；这是可复现的基线，不自称语义记忆。

## 第二阶段收敛后的统一功能底座（2026 年 12 月 4 日）

后续新增个人功能不再各自复制一套“定时、上下文、发送、记忆”逻辑，而统一落在四块底座上：

1. **Agent Skills**：`agent/assistant.md` 只保留稳定边界，`agent/skills/*/SKILL.md` 承载按需操作说明。记忆与画像、提醒与日程、日报与主动 offer、知识与检索、重置与字幕、文件交付、项目目标与运维分别演进，避免核心提示词无限膨胀。
2. **通用主动调度引擎**：`schedule` SQLite 状态机统一描述一次唤醒、周期/日历计划和任务触发型主动工作；08:30 早报、重置提醒、关注源复查等既有链路继续作为该引擎上的任务/计划运行，不改为模型自发发送。
3. **统一投递账本**：所有面向本人 QQ 的文本、文件和主动通知都经 delivery ledger 登记预览、发送、确认或不确定状态。快速 ack 与慢任务最终回复是同一轮的两个阶段，不绕过账本/网关边界；未知结果不盲目重复。
4. **本地 MCP Server**：`assistant_cli.owner_mcp_server` 以 stdio JSON-RPC 2.0 向主脑暴露 memory、profile、reminders、schedule、brief、knowledge、reset、follow、ops、progress、project-control/project-message、orders、location、history 与工作区文件交付。它只转发到 `/run/pa-qq-chat/chat.sock` 与 `/run/pa-owner-agent/agent.sock` 的既有窄协议，账号、凭证和数据库权限边界不变；`owner_tools` CLI 继续作为兼容入口。

记忆也按四层理解：精简核心记忆包、受遗忘过滤约束的历史原对话、工作区 `notes/*.md` 持续笔记、以及 SQLite 中唯一权威的事实/版本/遗忘状态。语义提取器只是异步写入候选；校验、幂等键、`forget_version` 冲突压制与降级正则都在程序内完成。

本阶段的一次不可变 git 提交同时承载 owner-agent、QQ chat broker、delivery transport 和 QQ gateway hook。`deploy/deploy-core-release.sh` 是唯一的生产切换路径：它先验证 stage manifest 与全量 unittest，再短暂停止四个核心服务、安装同一提交、移除过渡 drop-in、启动并验证 socket/网关，最后记录可回滚 SHA。08:30 早报与重置提醒的状态库、计时器和投递语义不在切换中重写。

## 第三阶段统一架构演进（Dot 主脑统一 + 受控运维 + 全面去硬编码）

1. **统一主动外发总线与自动上下文回写（`outbound_bus`）**：日程到期、`reminders`、`follow` 变更、`digest` 日报、动态 `watcher` 推送与 `deliver_file` 文件发送全部收敛到 `outbound_bus` + `qq_delivery`，投递后自动通过 `qq_chat` `outbound-feedback` → `agent_runtime.record_outbound` 记入 `session_note` 与 `turns.sqlite`（按 `forget_version` 严格过滤）；发送前检查并按需尝试单次拉起 `pa-qq` 接收网关。
2. **受控本地运维代理（`pa-ops-broker`）**：独立 root 权限守护进程在 `/run/pa-ops-broker/ops.sock` 上以 `SO_PEERCRED` 校验仅接受 root 与 `pa-brain` 请求，提供只读宿主机内存/Swap/磁盘/负载/服务健康快照（`host`）、`/var/lib/pa-ops/jobs.json` 后台任务与监控策略管理（`jobs`）、以及 `/var/lib/pa-ops/policy.json` 动态策略（`policy`，含早报时间、分类 `mute_until`、动态 `fast_ack_wait`、`compaction_ratio`、心跳/记忆预算、`swap_fault_mib` 与 `qq_grace_seconds`）；解除 QQ 对本人画像版本写/忘和后台控制的不合理硬封锁（保留 `/stop` 急停兼容）。
3. **动态运行期与按需上下文**：`agent_runtime` 按 `policy.json` 动态调整 `fast_ack_wait`、以模型/工具活跃事件续期的两级心跳超时 `wait_chain`、基于估算 token 占比的主动会话压缩 `compact_session`（生成严格尊重 `forget_version` 排除项的 `notes/session-handoff.md` 并刷新原生会话），以及预算制 `session_note` 与轻量化工作区顶层目录索引；`memory` 支持 `offset` 与 `since/until` 游标分页。
4. **通用动态监控引擎（`watchers`）**：以 SQLite 存储支持 `github_release`、`webpage_diff`（严格 HTTPS 与私网/回环/元数据 SSRF 拦截）与 `json_feed`；通过 `watch` 工具由本人自然语言按需增删改查/暂停/静音，首次静默建基线，发现变化后经 `pa-owner-schedule` 与 `outbound_bus` 推送并回写上下文。
5. **全服务单提交收敛**：`deploy/deploy-core-release.sh` 将 `pa-ops-broker`、`pa-owner-agent`、`pa-qq-chat`、`pa-qq-delivery`、`pa-qq` hook 以及 `pa-owner-schedule`、`pa-qq-task-remind`、`pa-qq-follow-send` 收敛至同一不可变 release 提交 `/opt/pa-core-releases/<sha>`。
