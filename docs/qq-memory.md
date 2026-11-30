# QQ owner memory preview
 
The QQ bridge can opt into `assistant_cli.qq_memory.MemoryReplies` as a separate
read-only feature after its existing `日报` and pairing handlers. No model or
Tencent API is called by this module. The bridge sends its result only as a
private reply to the original event ID (one attempt, no automatic retry).
 
- `查记忆 <记录名>` reads the currently valid record.
- `查旧记忆 <记录名>` reads the prior superseded version.
- Names are exact; the bot does not guess, update memory, or import chat history.
- Bind the configured scope to the assistant project, not to anything supplied
  by the message. The bot process needs read-only project data and a separate
  private writable SQLite receipt file. Keep both files outside the checkout.
- Replayed message IDs are suppressed for seven days. The claim is committed
  before sending, so an uncertain send will not be replayed; the owner can send
  a new query. This is not proof of delivery to a phone.
- The implementation has no dependency on proactive QQ push or the Devin CLI.

## 本人单聊中的画像审核

本地事件预览可加 `--dialogue-session 会话标识 --profile-db 已有画像库路径`。适配器应从已验证的渠道绑定提供本人身份、项目和会话标识。画像库与记忆库、公共知识库和消息去重库分开放置。

- `查画像 日报` 查看当前项目在「日报」主题下已确认且仍有效的画像。
- `提议画像 日报 偏好 先说结论` 登记本人明确提出的候选并展示当前值、候选值、两者的来源和期限。本人直接提议默认长期保留，仍需确认才能进入对话上下文。
- `审核画像 日报 偏好` 查看已有候选。支持兴趣、偏好、习惯和知识边界四种属性。
- 复制回复中的 `确认画像 编号` 或 `拒绝画像 编号`。编号限本人在同一项目、同一会话中使用，十分钟后失效。候选或原确认值中途改变时，须重新审核。拒绝会保留原确认值。

重复消息保持静默；如果进程在登记消息后中断，可用新消息查看当前画像和待审候选。入口不根据普通聊天推断偏好。示例只在隔离环境使用合成事件。
