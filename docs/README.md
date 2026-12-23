# 文档索引

本页收录 HyperBot QQ 和 HyperBot SDK 的项目文档。项目入口和快速开始见 [README](../README.md)。`env.toml.example` 用于快速启动，完整字段由 [配置参考](configuration.md) 和 `utils/configs.py` 说明。新增 `docs/*.md` 时请同时在此登记。

## 入门

| 文档 | 说明 |
| --- | --- |
| [README](../README.md) | 项目入口：简介、能力概览、架构流程图、技术栈、快速开始、配置概览与文档导航。 |
| [AGENTS.md](../AGENTS.md) | 面向 Agent 与贡献者的项目全景：请求生命周期、模块地图、关键约定、配置要点与测试方式。 |
| [配置参考](configuration.md) | `.env`、`env.toml` 和 `mcp.json` 的职责，供应商 profile、模型路由、访问策略及 Dashboard 重载。 |
| [CONTRIBUTING](../CONTRIBUTING.md) | 本地开发、提交前检查清单和提交/PR 描述约定。 |
| [SECURITY](../SECURITY.md) | 漏洞私密报告流程，以及分享日志前必须移除的敏感数据。 |
| [CHANGELOG](../CHANGELOG.md) | 未发布变更和按主题记录的历史实现说明。 |

## 架构与运行时

| 文档 | 说明 |
| --- | --- |
| [运行与维护边界](architecture.md) | 当前运行边界：插件组件归属、请求生命周期、结果与错误、初始化、持久化和验证入口。 |
| [Agent 与平台解耦设计](agent-platform-separation.md) | 目标架构、统一领域模型、应用层端口、Conversation Orchestrator、迁移阶段与飞书方案。 |
| [消息、上下文与投递边界](message_flow.md) | 消息归一化、存储、门控与媒体下载顺序，当前请求/历史边界、两级队列锁和投递结果。 |
| [Agent 执行控制](agent-execution-controls.md) | 主代理模型与工具调用预算、用量统计口径、工具错误分类和 Decision 结构化输出策略。 |
| [HyperBot 自研能力消融分析](hyperbot-ablation.md) | SDK 与私聊的七阶段收敛结果、历史对照及复现方法。 |
| [HyperBot 第二轮消融分析](hyperbot-ablation-round2.md) | 六阶段收敛结果，包括工具失败、计划保存与审批、只读记忆、敏感扫描和跨轮防重对照。 |
| [HyperBot 第三轮消融分析](hyperbot-ablation-round3.md) | SDK 纯文本方法的按需加载、私聊证据路径修复，以及保留跨轮预算、审查队列和投递许可的原因。 |
| [HyperBot 第四轮消融分析](hyperbot-ablation-round4.md) | 长期目标的事件、调度、工具审批、策略学习和技能迁移对照，含派发时重复核验的改动。 |
| [QQ 私聊 Atlas](atlas.md) | 日常对话、任务规划、后台执行、审批、学习与证据审查。 |
| [HyperBot SDK](../packages/hyperbot/README.md) | 在 Python 项目中独立接入 Atlas、GroupAgent、自学习与监管模块。 |
| [QQ 群聊 GroupAgent](group-agent.md) | 群档案、公开记忆、参与策略、多人话题、前台与后台任务及审批。 |
| [QQ 持久会话](agent-sessions.md) | 群内个人会话、轮次合并、投递结算、重启恢复和观测指标。 |
| [DeepSeek 网页搜索](deepseek-web-search.md) | 主模型服务端搜索与网页读取的配置、证据字段和验收测试。 |
| [Provider 协议](providers.md) | `ChatAdapter` / `Vendor` 两个角色、`Route`、协议方法和新增供应商的步骤。 |
| [OpenAI 媒体和平台接口](openai-platform.md) | QQ 转写、语音合成、图像格式与 OpenAI 平台运维命令。 |
| [DeepSeek 媒体能力](deepseek-media.md) | 托管 OCR、语音识别与语音合成的配置、限制和 QQ 媒体适配。 |
| [消息媒体网络](message-media-network.md) | 媒体加载的公开地址校验，以及 Clash TUN / Fake-IP 环境下的 DNS 回退规则。 |
| [模型目录](../models/README.md) | `models/` 模型元数据：模型卡字段、能力与生命周期、LobeHub 名称同步、更新流程。 |
| [渲染器开发说明](../renderer/README.md) | Markdown 渲染器的 React/TypeScript 组件、构建、类型生成与截图验证。 |
| [富文本排版技能](../skills/rich-markdown/SKILL.md) | QQ 回复的 Markdown 与轻量组件语法；详细字段契约位于其 `references/` 目录。 |
| 按需加载工具的技能 | [气象观测与地震](../skills/weather-hazards/SKILL.md)、[天文观测与发射](../skills/astronomy/SKILL.md)、[空间天气](../skills/space-weather/SKILL.md)、[ENS](../skills/ens-weather/SKILL.md)、[易经与塔罗](../skills/divination/SKILL.md)、[洛克王国](../skills/nrc-game/SKILL.md) |
| 其他内置技能 | [eli5](../skills/eli5/SKILL.md)（分层通俗解释）、[qq-operation-safety](../skills/qq-operation-safety/SKILL.md)（QQ 平台写操作前检查）。 |

领域技能的工具实现与 `SKILL.md` 位于同一技能目录下。模型读取或预加载技能后，该技能的工具会在当轮公开。

## 平台与集成

| 文档 | 说明 |
| --- | --- |
| [Milky 1.3 适配](milky-1.3.md) | Milky 1.3 协议变更对应的 HyperBot 行为与兼容性边界。 |
| [Milky 申请事件](platform-events.md) | 四类申请事件的 `ignore/record/rule/shadow/decision` 模式、`/events` 管理和执行恢复。 |
| [新闻插件运维](news-plugin.md) | 新闻管线的配置、投递语义、恢复与保留策略、运维命令和回滚方式（英文）。 |
| [Dashboard 前端资源](../plugins/dashboard/web/vendor/README.md) | Dashboard 第三方脚本的本地 pinned 副本与 CDN 回退说明。 |
| [周易 64 卦数据](../data/iching/README.md) | 易经占卜静态数据的目录结构、字段格式和使用方式。 |

## 存储与运维

| 文档 | 说明 |
| --- | --- |
| [SQLite 消息搜索维护](database-search.md) | FTS5 external-content 索引的搜索接口、一致性检查与维护脚本用法。 |
| [消息身份与历史迁移退役](database-identity-migration.md) | `Message.id` 与时间的语义、当前数据库结构要求、旧备份恢复和验证命令。 |
| [数据库维护脚本](../scripts/database_maintenance.py) | `diagnose` 检查 FTS/schema，`maintain` 执行 optimize、重建与可选 WAL checkpoint。 |
| [代码健康审计](reports/code-health-audit-2026-10-18.md) | 2026-10-18 的代码健康盘点：可清理的死代码、可维护性热点、兼容层判定、测试缺口与建议处理顺序（一次性快照）。 |

## 历史归档

| 文档 | 说明 |
| --- | --- |
| [归档目录说明](archive/README.md) | 归档用途、维护约定，以及哪些文档不再按当前代码维护。 |
| [Checkpointer 实施计划](archive/checkpointer-plan.md) | 旧进程内会话缓存的历史实施计划。当前行为见 [QQ 持久会话](agent-sessions.md)。 |
| [新闻模块、Exa MCP 与日志检查](archive/news-mcp-review.md) | 2026-09-20 的历史审查记录，保留问题复现证据和修复范围；当前运维语义见 [新闻插件运维](news-plugin.md)。 |

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
