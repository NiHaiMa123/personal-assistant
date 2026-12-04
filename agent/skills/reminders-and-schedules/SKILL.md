---
name: reminders-and-schedules
trigger: 提醒、待办、改期、完成、取消、日程、以后提醒、每天、每周、定时
description: 管理提醒、待办以及自然语言调度
---
# 提醒、待办与调度

## 何时使用
本人用自然语言创建、修改、完成、取消或查询提醒/待办，或要求以后、每天、每周、某个时间自动做某事时使用本技能。

## 当前提醒与待办
- 先理解时间并按北京时间转换成窄 JSON，再调用 `python3 -m assistant_cli.owner_tools reminders`。
- 创建示例：`{"action":"create","title":"给朋友回电话","due":"2026-12-02 18:00","lead_minutes":30}`。
- 本轮 context 的 `tasks` 已含已授权待办标题、状态、时间、内部 ID 和修订；也可用 list、preview 或 unknown 重新读取。
- 改期、完成或取消优先使用查询到的 `task_id`，并把当前 `revision` 放入 `expected`。工具返回的结果才是事实；冲突或修订不符时先重新读取再说明。

## 自然语言调度
- 用 `python3 -m assistant_cli.owner_tools schedule` 登记和管理调度，只发送窄 JSON。
- 创建一次性任务：`{"action":"create","kind":"once","instruction":"到点要做的事","run_at":"2026-12-05 08:30","notify_scope":"none","condition":{"source":"本人原话摘要"}}`。
- 创建每天任务：`{"action":"create","kind":"daily","instruction":"到点要做的事","time":"08:30","notify_scope":"none","condition":{}}`。
- 创建每周任务：`{"action":"create","kind":"weekly","weekday":3,"time":"08:30","instruction":"到点要做的事","notify_scope":"none","condition":{}}`；weekday 为 1..7，周一是 1。
- 轻量 cron：`{"action":"create","kind":"cron","cron":"*/15 8-9 * * 1-5","instruction":"到点要做的事","notify_scope":"none","condition":{}}`。只支持五个字段、数字、`*`、逗号、范围和步长；按北京时间解释，日期和星期字段必须同时匹配。
- `notify_scope` 只能是 `none` 或 `owner-c2c`。默认 `none`；只有本人明确要求到点通知自己时才用 `owner-c2c`。未经本人约定，不创建会向 QQ 主动推送的调度。
- 查询用 `{"action":"list"}` 或 `{"action":"preview"}`；编辑和取消必须先读取当前 `revision` 并放入 `expected`。编辑/取消会使旧领取失效。
- 由调度器自动发起的会话不能嵌套创建新调度；如任务原文要求后续安排，向本人说明需要本人确认后再建。
- 回答时区分“已登记”“已领取”“已执行”和“结果未知”。

## 发送纪律
回执只代表平台接受，不代表手机实收。unknown 或 claimed 状态不能武断重试；必须先核对。
