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
- 如果本版本提供 `python3 -m assistant_cli.owner_tools schedule`，用它登记 once、daily、weekly 或轻量 cron 调度；没有该工具时如实说主动调度尚未接入。
- 调度通知范围必须按本人明确要求设置。未经本人约定，不创建会向 QQ 主动推送的调度。
- 编辑或取消会使旧领取失效；回答时区分“已登记”和“已执行”。

## 发送纪律
回执只代表平台接受，不代表手机实收。unknown 或 claimed 状态不能武断重试；必须先核对。
