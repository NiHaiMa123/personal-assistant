---
name: project-goal-and-ops
trigger: 开发 Goal、后台项目、项目进度、暂停后台、继续后台、宿主机、内存、磁盘、运行状态、动态策略、早报时间、静音、故障
description: 读取宿主机健康状态、控制已注册后台任务、读写动态运行策略和只读位置状态
---
# 项目 Goal 与动态运维

## 宿主机实时健康（`host`）
- 本人问 VPS 内存、Swap、硬盘、负载或核心服务状态时，调用 `host`（MCP 工具 `host` 或 `python3 -m assistant_cli.owner_tools host`）。
- 直接依据返回的 `memory`（`mem_avail_mib` / `swap_used_mib` / `swap_total_mib`）、`disk`（`free_mib` / `used_pct`）和 `system_units` / `units` 回答。
- 严格区分三类独立数据，绝不混用或合并计数：
  1. **系统单元（`system_units` / `units`）**：VPS systemd service/timer/path 等系统单元状态，**不是**用户的动态订阅。
  2. **后台任务与工作单（`jobs` / `work_orders`）**：已登记的后台 Goal 与工单队列计数（若 `available` 为 `false`，如实说暂不可读，不猜为 `0`）。
  3. **用户动态订阅（`user_watchers`）**：`host` / `jobs` / `ops` 返回的独立只读 `watchers.sqlite` 聚合计数（或调用 `watch` `{"action":"summary"}` / `{"action":"list"}`）；若 `available` 为 `false`，如实说明暂不可读、不猜测为 `0`，且汇报总数时绝不导出订阅目标 URL。

## 后台任务统一控制（`jobs` / `project-control`）
- 优先使用 `jobs` 查看与控制所有已登记的后台 Goal 与任务：
  - 列出全部任务：`{"action":"list"}`
  - 查询指定任务：`{"action":"status","job_id":"任务ID"}`
  - 暂停 / 恢复 / 重启：`{"action":"pause","job_id":"任务ID"}`、`{"action":"resume","job_id":"任务ID"}`、`{"action":"restart","job_id":"任务ID"}`
  - 调整监控阈值：`{"action":"update_monitor_policy","job_id":"任务ID","updates":{"swap_fault_mib":256,"qq_grace_seconds":180}}`
- 需要控制旧项目终端时，可直接用自然语义调用 `project-control`（`{"action":"pause"}` / `{"action":"resume"}` / `{"action":"status"}`），无需让本人复述字面口令。

## 动态运行策略（`policy`）
- 本人自然表达修改早报时间、静音某类通知、调整快回应等待或上下文压缩策略时，调用 `policy`：
  - 读取当前策略：`{"action":"get"}`
  - 更新策略：`{"action":"set","updates":{"digest_time":"09:00","mute_until":{"watchers":1796400000}}}`

## 运维计数与手机位置
- 问队列与投递计数调用 `ops`（只输出计数，不导出私密标题或回执）。
- 问手机位置调用 `location`；过期或撤权后如实说没有当前位置。
