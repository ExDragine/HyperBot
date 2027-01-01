# 文档索引

本页收录 HyperBot QQ 的项目文档。项目入口和快速开始见 [README](../README.md)。`env.toml.example` 用于快速启动，完整字段由 [配置参考](configuration.md) 和 `core/infrastructure/configs.py` 说明。新增 `docs/*.md` 时请同时在此登记。

## 入门

| 文档 | 说明 |
| --- | --- |
| [README](../README.md) | 项目入口：简介、能力概览、架构流程图、技术栈、快速开始、配置概览与文档导航。 |
| [AGENTS.md](../AGENTS.md) | 面向 Agent 与贡献者的项目全景：请求生命周期、模块地图、关键约定、配置要点与测试方式。 |
| [本地存储](storage.md) | 目录、SQLite 升级、备份恢复、附件与投递确认。 |
| [部署与迁移](deployment.md) | 本地托管、远程 WSS、双向 TLS、容器和旧数据迁移。 |
| [配置参考](configuration.md) | `.env`、`env.toml` 和 `mcp.json` 的职责，供应商 profile、模型路由、访问策略。 |
| [CONTRIBUTING](../CONTRIBUTING.md) | 本地开发、提交前检查清单和提交/PR 描述约定。 |
| [SECURITY](../SECURITY.md) | 漏洞私密报告流程，以及分享日志前必须移除的敏感数据。 |
| [CHANGELOG](../CHANGELOG.md) | 未发布变更和按主题记录的历史实现说明。 |

## 架构与运行时

| 文档 | 说明 |
| --- | --- |
| [运行与维护边界](architecture.md) | 当前运行边界：插件组件归属、请求生命周期、结果与错误、初始化、持久化和验证入口。 |
| [通讯、会话编排与 Harness](agent-boundaries.md) | QQ 入口、可信平台服务、工具授权、投递结算和其他宿主的独立调用示例。 |
| [消息流程](message_flow.md) | 消息归一化、回复门控、历史和媒体、排队与投递回执。 |
| [群聊](message_flow.md#群聊) | 点名、主动参与、跨成员追问、工具权限和撤回处理。 |
| [Agent 执行控制](agent-execution-controls.md) | 主代理模型与工具调用预算、用量统计口径、工具错误分类和 Decision 结构化输出策略。 |
| [Harness 组件选型与离线评测](harness-components.md) | 已接入的原生组件、候选方案的权限与数据边界，以及 Pydantic Evals 离线对比。 |
| [Pydantic AI 工具迁移审查](harness-tool-audit.md) | 126 个工具逐项清单、已迁移的 19 个查询、服务权限与工件投递边界。 |
| [Pydantic AI 与 Harness 置换审查](harness-audit.md) | 改造前的风险、权限差异和验收建议。实施情况见[本轮置换结果](harness-components.md#本轮置换结果)。 |
| [逐模块审查清单](harness-module-audit.md) | 基线 `0666e10` 的 241 个非测试 Python 文件，另列技能、提示词、前端与部署。 |
| [Harness 与生态组件对照](harness-ecosystem.md) | 改造前按用途核对的原生能力、项目已有依赖和第三方扩展的适用条件。 |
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
| [周易 64 卦数据](../data/iching/README.md) | 易经占卜静态数据的目录结构、字段格式和使用方式。 |

## 存储与运维

| 文档 | 说明 |
| --- | --- |
| [SQLite 消息搜索维护](database-search.md) | FTS5 external-content 索引的搜索接口、一致性检查与维护脚本用法。 |
| [消息身份与历史迁移退役](database-identity-migration.md) | `Message.id` 与时间的语义、当前数据库结构要求、旧备份恢复和验证命令。 |
| [数据库维护脚本](../scripts/database_maintenance.py) | `diagnose` 检查 FTS/schema，`maintain` 执行 optimize、重建与可选 WAL checkpoint。 |

## 历史设计与报告

旧会话方案、平台适配设计和评审记录统一见[历史归档](archive/README.md)。

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
