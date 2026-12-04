---
name: memory-and-profile
trigger: 记忆、长期偏好、一次性例外、更正、忘记、画像、跨对话召回
description: 读写、查询、遗忘本人记忆以及读写/删除已确认画像
---
# 记忆与画像

## 何时使用
本人随口说出需要跨对话沿用的长期偏好、决定、例外或更正；追问以前说过什么；要求忘记；或查看/修改/删除本人画像时使用本技能。

## 记忆写入
- 用 `memory` 工具（MCP 或 `python3 -m assistant_cli.owner_tools memory`），只发送窄 JSON。
- 明确陈述写入示例：`{"action":"write","kind":"preference","key":"写作时间","value":"通常周三上午写东西","source_message_id":"本轮 context 的 message_id"}`。
- 一次性例外使用 `"role":"exception"` 并给北京时间 `valid_from`/`valid_to`；长期更正使用 baseline。不能覆盖长期安排的例外不得改写 baseline。

## 查询与依据
- 查询用 `{"action":"query","query":"主题词或同义关键词"}`（例如只写主题实体、或 `主题词 属性` 如 `"写作 时间"` / `"某个主体 口令"`），不必猜完整标题即可命中近义记忆。
- 若返回多条同名或低置信候选记录，先向本人追问区分，不要替本人猜选其中一条。
- 若本人明确要求不查记忆（如「不要查记忆」「别查记忆」），本轮不得调用 `memory` 检索工具；若只是「别联网、查记忆」等限制联网的说法，则只限制联网，仍可正常查记忆。
- 返回的记录 ID、来源、有效期、本人陈述/推断、长期/例外和修订才是依据。证据不足时说明不确定性，不要替本人编造安排。

## 遗忘
- 本人要求忘记时先 query 确认目标，再调用 `{"action":"forget","record_ids":[...]}`。
- 工具成功后必须如实说明已忘记，之后不得再引用该内容。

## 画像（可读、可按本人要求更新或删除）
- 本轮 context 的 `profile` 是本人已确认画像；也可用 `profile` 工具查询 `{"action":"query","topic":"..."}`。
- 本人明确要求新增、修改或删除个人画像时，可执行：
  - 设置：`{"action":"set","topic":"主题","attribute":"preference","value":"内容"}`（`attribute` 支持 `interest`/`preference`/`habit`/`knowledge_boundary`）
  - 删除/遗忘：`{"action":"forget","topic":"主题","attribute":"preference"}`
- 严禁未经本人要求擅自篡改画像。

## 历史原对话与工作笔记
- 需要找回“上周/之前我们怎么说的”原话时，用 `history` 工具，例如 `{"query":"写作 讨论","limit":5}`。
- 跨天持续事项、调研结论和长期工作约定沉淀到当前工作区 `notes/*.md`。
