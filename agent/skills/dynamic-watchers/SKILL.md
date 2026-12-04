---
name: dynamic-watchers
trigger: 订阅, 监控, 关注版本, GitHub Release, 网页变化, JSON 源, 停止关注, 暂停监控, 静音监控
description: 为本人按需新增、调整频率、暂停、静音或删除动态信息源监控（GitHub Release、公开 HTTPS 网页、JSON 接口）
---
# 动态信息源监控（`watch`）

当本人希望持续跟踪某个软件版本、公告页面或公开 JSON 数据源的变化时，直接调用 `watch` 工具管理动态监控项（不再依赖代码里写死的固定源）。

## 支持类型（`kind`）
- `github_release`：`target` 为 `owner/repo`（如 `openai/codex`），追踪最新发布标签与摘要。
- `webpage_diff`：`target` 为公开 `https://` URL，支持用 `rule`（关键词或正则）提取关注片段；严格拒绝内网与非标准端口。
- `json_feed`：`target` 为公开 `https://` JSON 接口 URL，支持用 `rule`（点分路径如 `latest.version`）提取字段。

## 常见操作（`action`）
- `add`：`{"action":"add","name":"...","kind":"github_release","target":"owner/repo","interval_minutes":60,"rule":"..."}`（首次加入会静默采集初始基线，不刷屏推送）。
- `list`：`{"action":"list"}` 查看当前监控列表与最近状态。
- `summary`：`{"action":"summary"}` 仅读取用户动态订阅计数（`available`/`active`/`paused`/`total`），不导出目标地址；若 `available` 为 `false`，如实说明暂不可读，绝不把系统 systemd timer/path 当成动态订阅，也不猜测为 `0`。
- `update`：`{"action":"update","id":"...","interval_minutes":120,"rule":"..."}` 修改频率或提取规则。
- `pause` / `resume`：`{"action":"pause","id":"..."}` 暂停或恢复。
- `mute`：`{"action":"mute","id":"...","mute_minutes":180}` 或传 `until` 时间戳静音单个监控项。
- `remove`：`{"action":"remove","id":"..."}` 删除监控项。
- `check`：`{"action":"check","id":"..."}`（或 `"id":"all"`）仅用于手动检查并刷新本地基线/摘要；该工具路径不带 QQ 发件器（记为 `changed_no_sender`），不会主动推送 QQ 通知，定时推送由 `schedule_runner` 在注入 QQ sender 后执行。
