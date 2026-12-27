---
name: daily-news
when_to_use: 例如“整理一份今日早报”或生成定时新闻简报。单一事件的事实核查用普通检索。
description: Use when asked to compile a daily news briefing, a roundup of recent headlines, or a scheduled or preview edition of the HyperBot news report.
---

# 每日新闻

合并同一事件，按重要性从高到低排列要闻，最重要的一条放在首位。只写证据支撑的事实。日报用简体中文，不为政治选择排名，不预测选举结果。

## 按任务模式执行

- `mode=research` 时，按 `window` 和主题使用可用的 DeepSeek 服务端搜索。核对发布日期和事件发生时间，打开重点报道。证据的 `article_id` 填原始来源 URL，`quote` 逐字取自服务端搜索摘要。网页摘要只用于辅助核对。证据不足时只保留有合格证据的条目。
- `mode=revision` 时，只使用给定的 `articles` 修订，不进行联网检索。原样使用资料中的 `article_id`，保留逐字引文，按 `validation_error` 修正错误。
- 普通聊天按请求中的时间窗口和主题用本轮可用工具查证，按北京时间理解「今天」。材料不足时减少条目并说明。用户要求订阅或定时推送时，按定时任务权限处理。

归档和预览以 `target_stories` 为条数目标，最多 5 条，全部写入 top_stories，worth_reading 返回空数组。首条标题尽量在 26 字内，其余尽量在 18 字内。摘要用 30 至 45 字补充关键事实、数字或影响，避免重复标题，不另写看点。同一来源只支持一条新闻，补充证据也计入。归档和群投递由调用方处理。
