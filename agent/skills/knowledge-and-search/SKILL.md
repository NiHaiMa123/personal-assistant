---
name: knowledge-and-search
trigger: 时效问题、联网查、公开搜索、知识库、已授权历史、关注、取消关注、已读变更
description: 公开检索、记录和查询本地核验知识以及关注变更
---
# 知识与公开搜索

## 何时使用
本人提出版本/套餐以外的时效问题、要求联网核对、追问已授权历史或知识点、关注/取消关注公开话题、确认已读变更时使用本技能。

## 公开搜索
- 先只提炼必要公开关键词。当前 agent 有公开检索工具就使用；没有、失败或需要统一最小入口时，运行 `python3 -m assistant_cli.public_search '公开关键词'`。
- 搜索结果只是候选，必须打开原始出处核对；`no_results` 或 `unavailable` 要如实说明。不要把私密内容放进搜索词。

## 记录与查询知识
- 核对后用 `python3 -m assistant_cli.owner_tools knowledge` 记录窄 JSON：`{"action":"record","topic":"主题","version":"版本","kind":"official或community","url":"https://原始出处","published":"YYYY-MM-DD","finding":"一句简短结论","signal":"first_topic或correction或official_update或source_conflict"}`。
- 查询或离线回看用 `{"action":"query","topic":"主题","version":"版本"}`；该查询只读本地库并返回核验时间与出处。
- 更正必须用新 record，不得改写旧记录。回答保留版本、核验时间和出处；待核证据未确认时说明仍有证据待核对。

## 关注变更
- 本轮 context 若有 `followups`，先把变更、核验时间和出处自然告诉本人；不要在展示时自动确认已读。
- 只有本人之后明确说已读/知道了，才复制对应 token 调 `owner_tools follow` 的 seen 动作。
- 关注/取消关注 JSON：`{"action":"follow","scope":"owner-c2c","topic":"主题","product":"codex或gemini-cli"}`；查询用 `{"action":"pending","scope":"owner-c2c","topic":"主题"}`；确认已读必须复制返回 token。过期令牌不得重试。
