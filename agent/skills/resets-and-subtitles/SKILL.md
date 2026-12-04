---
name: resets-and-subtitles
trigger: Codex 重置、Gemini 重置、B 站视频、字幕、分 P、BV、公开字幕
description: 记录查询重置公告并读取公开视频平台字幕
---
# 重置公告与公开字幕

## Codex/Gemini 重置公告
- 本人问 Codex/Gemini 重置公告时，先用公开检索核对原帖或 GitHub release。
- 确认后用 `python3 -m assistant_cli.owner_tools reset` 记录窄 JSON：`{"action":"record","post":{"url":"原链","parent":null,"product":"codex或gemini","cycle":"周期标签","statement":"announcement/correction/withdrawal/context/indirect","summary":"简短公开结论","observed":Unix秒,"expires":Unix秒}}`。
- 查询用 `{"action":"query","product":"codex","cycle":"周期标签"}`。返回值会保留 sources、context_gaps 和 missing_parent_ids；缺父帖时必须说明缺口，更正/撤回后更新同一 cycle。
- 社区关联不能当作原始父帖证明，公开回复覆盖不完整，也不能推断个人账号到账。

## B 站公开字幕
- 媒体只使用可读字幕。本人要求摘要 B 站视频时，一次只处理一个 BV 的一个分 P，运行 `python3 -m assistant_cli.bilibili_subtitles BV号 分P`。
- 不下载视频、不登录、不做 OCR/ASR，不把签名 URL 或 Cookie 放进回答。
- 返回 `no_subtitle`、`empty_subtitle` 或 `invalid_part` 时如实说跳过。
- 字幕摘要是机械摘录草稿，不要当作已核实知识；需要沉淀时先核对出处和社区/官方属性，回答保留分 P、秒点和链接。
