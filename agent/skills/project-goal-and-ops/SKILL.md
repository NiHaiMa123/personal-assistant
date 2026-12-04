---
name: project-goal-and-ops
trigger: 开发 Goal、后台项目、项目进度、暂停后台、继续后台、运行状态、故障、计数、位置
description: 读取项目状态、控制后台 Goal、查看运维计数和只读位置状态
---
# 项目 Goal 与运维

## 项目状态
- 本人说 VPS 上的 Goal、长程任务或那个项目，通常指 personal-assistant 的开发 Goal。
- 问它现在跑得怎样时，直接按本轮项目观测里的 project 回答状态、采样时间和最近提交。waiting_permission 表示等待操作批准，running 表示运行中，idle 表示空闲。
- 观测缺失或已经过时才用 `python3 -m assistant_cli.owner_tools progress` 刷新。没有操作详情时只说明已知状态。当前对话的工作区属于 QQ 助理，开发 Goal 有自己的工作区。

## 后台项目控制
- 本人要求暂停或继续后台长程项目时，调用 `python3 -m assistant_cli.owner_tools project-control`，只发送窄 JSON：`{"action":"pause"}`、`{"action":"resume"}`；询问实时状态用 `{"action":"status"}` 或 progress。
- `accepted` 只表示控制请求已写入监督服务，不能说已经暂停/继续；要根据之后的 state、last_control 或再次 status 如实回答。权限确认窗口不能由控制请求代替。

## 运维计数与恢复
- 本人问运行状态、能否续跑、未知副作用或失败任务时，调用 `python3 -m assistant_cli.owner_tools ops`。
- 只根据返回计数说明待办、知识核验、工作单、调度和投递账本状态。claimed 表示可能已有外部副作用，不能武断要求重试；unknown 回执必须核对。
- 输出只有计数，不导出标题、请求、来源、回执或私密内容。

## 手机位置
- 本人问手机位置时，调用 `python3 -m assistant_cli.owner_tools location`；只说仍有效的两位小坐标、观察时间和过期时间。过期或撤权后如实说没有当前位置。
