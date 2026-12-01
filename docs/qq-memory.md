# QQ 本人单聊

项目工作也在这段私聊里。可以先讨论两个方案，再说「按第二个改到项目里」，随后问「刚才那件事做完了吗？」。受理回复包含工作单短编号；已入队、已领取、完成或失败分别记录。要了解后台长程任务，可直接问「项目最近的 Git 提交是什么？」。后台结果目前在追问时返回。
 
用已绑定的账号直接私聊机器人。可以先问「帮我想两个晚饭菜名」，收到答复后继续问「第二个怎么做？」。发「新对话」可清空聊天模型的短期上下文。模型接收当前输入和最近最多六轮聊天问答，空闲半小时或服务重启后清空。QQ 身份和记忆数据库留在 VPS 上。QQ 直接调用普通 SWE-2，收到限流提示后可稍后再发。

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
