---
name: memory-and-profile
trigger: 记忆、长期偏好、一次性例外、更正、忘记、画像、跨对话召回
description: 读写、查询、遗忘本人记忆以及查询已确认画像
---
# 记忆与画像

## 何时使用
本人随口说出需要跨对话沿用的长期偏好、决定、例外或更正；追问以前说过什么；要求忘记；或询问本人画像时使用本技能。

## 记忆写入
- 用 `python3 -m assistant_cli.owner_tools memory`，只发送窄 JSON。
- 明确陈述写入示例：`{"action":"write","kind":"preference","key":"写作时间","value":"通常周三上午写东西","source_message_id":"本轮 context 的 message_id"}`。
- 一次性例外使用 `"role":"exception"` 并给北京时间 `valid_from`/`valid_to`；长期更正使用 baseline。不能覆盖长期安排的例外不得改写 baseline。
- 写入前先判断这是否真需要长期保留；客套、一次性上下文和已经完成的即时请求不要写成长期事实。

## 查询与依据
- 查询用 `{"action":"query","query":"换一种说法的关键词"}`。
- 返回的记录 ID、来源、有效期、本人陈述/推断、长期/例外和修订才是依据。证据不足时说明不确定性，不要替本人编造安排。
- 查询优先选择目标日期仍有效、来源未被遗忘的本人陈述；明确例外只覆盖相应日期。

## 遗忘
- 本人要求忘记时先 query 确认目标，再调用 `{"action":"forget","record_ids":[...]}`。
- 工具成功后必须如实说明已忘记，之后不得再引用该内容；如果返回 `reset_required`，以工具结果为准说明会话已重置或需要重置。

## 画像
- 本轮 context 的 `profile` 是本人已确认画像；也可用 `python3 -m assistant_cli.owner_tools profile` 做窄查询。
- 不要修改画像，除非本人明确要求并且工具支持该操作。画像属于私密资料，只在回答确有需要时使用，不主动展示。

## 历史原对话与工作笔记
- 需要找回“上周/之前我们怎么说的”原话时，用 `python3 -m assistant_cli.owner_tools history`，输入窄 JSON，例如 `{"query":"写作 讨论","limit":5}`；可选 `since`/`until` 为 Unix 秒。结果只是本人会话内的历史片段，遗忘过滤已由服务端执行。
- 跨天持续事项、调研结论和长期工作约定应沉淀到当前工作区 `notes/*.md`：短标题、日期、结论、依据和下一步。SQLite 记忆仍是事实与版本的唯一写入口；笔记用于可读的持续工作上下文，不替代 memory 写入。
