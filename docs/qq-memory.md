# QQ 本人单聊

在绑定的 QQ 私聊直接和当前主脑说话。它在自己的持久工作区读写文件、运行命令、调用项目工具，能接着前文处理「就按第二个改」。要了解另一个正在运行的项目，可问「项目最近的 Git 提交是什么？」。后台项目收件箱作为按需使用的工具保留。
 
例如先问「帮我想两个晚饭菜名」，再说「把第二个的做法存成晚饭.md」。切换主脑、服务重启后可继续使用同一工作区和最近六轮上下文。发「新对话」可以清空引用前文的范围。每个会话的私有状态库最多保留十二个已结束的轮次；QQ 身份和记忆库留在原服务中。

默认主脑是 Devin CLI 的普通 SWE-2。可在对话中提出「下一条起用 Claude Code」或「换 Codex」。服务检测对应 CLI 的登录状态，通过后才切换；改回时同理。VPS 已安装三款 CLI；Claude Code 和 Codex 需要助理服务账号自己的登录。项目规则见 `agent/assistant.md`，默认程序与模型见 `agent/brain.toml`。运维可在 `/etc/pa-owner-agent/brain.toml` 覆盖默认配置，如只写 `provider = "codex"`。已有会话的显式选择优先。修改仓库规则后从该提交运行 `deploy/stage_release.py TARGET --activate-owner-agent` 发布。长轮次转入后台后可在原对话追问结果。

发「日报」可查看当日日报。问「日报时间？」可查已保存的记录，有引用时可接着问「之前是几点？」。支持的官方知识问法包括「Gemini CLI 最新稳定版是多少？」和「Copilot Free 每月有多少次代码补全？」。

官方知识核验结果保存在 VPS。发「这次别联网，Gemini CLI 最新稳定版是多少？」会返回上次核验时间、版本和官方链接。VPS 每十五分钟检查待补查证据，满一天的已核验来源也会复查。复查结果可在下次提问时读取。

The bridge replies privately to the incoming event ID. Explicit memory lookups use the local read-only project database.
 
- `查记忆 <记录名>` reads the currently valid record.
- `查旧记忆 <记录名>` reads the prior superseded version.
- Names are exact; the bot does not guess, update memory, or import chat history.
- Bind the configured scope to the assistant project, not to anything supplied
  by the message. The bot process needs read-only project data and a separate
  private writable SQLite receipt file. Keep both files outside the checkout.
- Replayed message IDs are suppressed for seven days. The claim is committed
  before sending, so an uncertain send will not be replayed; the owner can send
  a new query. This is not proof of delivery to a phone.
- Local memory lookup runs independently of the chat model.

## 本人单聊中的画像审核

本地事件预览可加 `--dialogue-session 会话标识 --profile-db 已有画像库路径`。适配器应从已验证的渠道绑定提供本人身份、项目和会话标识。画像库与记忆库、公共知识库和消息去重库分开放置。

- `查画像 日报` 查看当前项目在「日报」主题下已确认且仍有效的画像。
- `提议画像 日报 偏好 先说结论` 登记本人明确提出的候选并展示当前值、候选值、两者的来源和期限。本人直接提议默认长期保留，仍需确认才能进入对话上下文。
- `审核画像 日报 偏好` 查看已有候选。支持兴趣、偏好、习惯和知识边界四种属性。
- 复制回复中的 `确认画像 编号` 或 `拒绝画像 编号`。编号限本人在同一项目、同一会话中使用，十分钟后失效。候选或原确认值中途改变时，须重新审核。拒绝会保留原确认值。

重复消息保持静默；如果进程在登记消息后中断，可用新消息查看当前画像和待审候选。入口不根据普通聊天推断偏好。示例只在隔离环境使用合成事件。
