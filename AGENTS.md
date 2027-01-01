# Agent Guidelines

## Project Overview

HyperBot QQ 是基于 NoneBot2 和 Milky 适配器的 AI QQ 聊天机器人。消息经归一化、存储和回复门控后，由 Pydantic AI 的 `Agent.run` 驱动对话和工具调用。Harness 提供工作区、技能、记忆、规划与文档委派。

**技术栈**: Python 3.14+、NoneBot2/FastAPI、nonebot-adapter-milky、nonebot_plugin_alconna、Pydantic AI/Harness、SQLAlchemy/aiosqlite/SQLite FTS、APScheduler、Playwright、Pillow。

**配置入口**: Bot 加载根目录 `env.toml`，本地 Harness 接收筛选后的快照，远端加载所在机器的配置。通过 `RuntimeConfig.load()` 创建快照，应用层只接收值和协议。测试使用临时配置与独立作用域。

**部署** 见[单项目双进程部署](docs/deployment.md)。共用根目录的依赖、锁文件和模板。Agent 插件托管本地 Harness。改动协议和启动方式后运行 `scripts/check_deployments.py`。禁止共用数据库或附件目录。

**Bot 运行入口**:  `pyproject.toml` 声明 `plugins/` 为 NoneBot 插件目录；`run.sh` / `run.ps1` 最终通过 `uv run nb run` 启动。

**文档入口**见 [README](README.md)、[文档索引](docs/README.md) 和 [配置参考](docs/configuration.md)。

---

## Agent 架构原则

HyperBot 是基于 Pydantic AI Harness 的 QQ 应用。新增能力、修复问题和重构时，优先沿用官方设计，逐步移除与框架重复的实现。

- **先核对版本和语义。** 以 `uv.lock` 锁定的版本为准，查阅 [Pydantic AI](https://pydantic.dev/docs/ai/)、[Harness](https://pydantic.dev/docs/ai/harness/) 和对应版本的源码、示例或迁移说明。确认接口、执行顺序、失败与恢复语义。新版文档中的功能须先核实可用性，依赖升级单独评估。
- **优先组合原生能力。** 模型请求、消息、工具执行、重试和事件沿用 Pydantic AI 的类型与生命周期。规划、工作区、记忆、委派、上下文管理与执行控制优先通过 `capabilities` 组合。先用官方配置和扩展点，再考虑最小适配。确需自研时，说明官方实现未覆盖的业务约束，并用测试固定该边界。避免维护第二套执行循环、消息历史或中间件框架。
- **由 HyperBot 维护平台语义。** 保留 QQ 身份与权限复核、群聊话题并发、共享记忆及工作区隔离、媒体处理、渲染、回执与投递结算。区分已送达的对话历史、运行中的工具记录和长期记忆。模型生成成功不能代替平台送达确认。工具或投递结果不明时，禁止自动重放可能产生副作用的操作。
- **按行为迁移。** 先用现有测试和针对性回放明确行为，再逐项替换并移除冗余路径。共用执行机制，按入口显式授予能力，保持群聊只读工作区、受限任务权限和子代理隔离。按影响范围验证私聊、群聊、定时任务、日报、取消与恢复，核对模型实际输入、工具执行次数和投递结果。同步更新文档及相关注释。

---

## Request Lifecycle

一条普通 QQ 消息由 `plugins/agent/handlers.py` 接入，平台服务和轮次职责见[通讯、会话编排与 Harness](docs/agent-boundaries.md)。

```
Milky MessageEvent → NoneBot on_message(priority=10)
  │
  ├─ Phase 1: 快速提取文本和结构化消息段
  │    message_extract → normalize_segments → reply_context
  │    只收集 lazy 媒体下载器和文件信息，不下载图片/视频
  │
  ├─ Phase 2: 消息存储 + 回复网关
  │    MessageDatabase.insert / replace_derived_messages
  │    GroupChannel 跟踪触发和撤回，只有群聊主动回复判断按需读取最多 4 条历史
  │    message_gateway 判断黑白名单、to_me、唤醒词、Decision LLM 辅助回复
  │    网关不通过 → common.finish()
  │
  ├─ Phase 3: 媒体下载和附件索引
  │    download_media 并行解析 lazy 媒体
  │    insert_media 将图片/语音/视频写入 cache/sandbox/memory/{workspace}/...
  │
  └─ Agent 执行
       等待同一成员的前序请求，群聊按机器人和群号排队，私聊独占 delivery
       QqRequest → QqTurnService.queue → process 开始 QQ 会话轮次并准备历史 → run
       → ConversationOrchestrator → QqConversation（私聊或群聊策略）→ HyperBotCore
       → AcpRuntime.prompt → ACP v2（stdio 或 WSS） → HarnessAgent（独立服务）
       → HyperBotRuntime.prompt → ChatEngine.chat_agent → EntryPolicy
       managed_agent_turn 在 workspace 锁内管理初始化、超时、取消和结果
       run_pydantic → Agent.run → 工具调用 → extract_artifacts → send_artifacts/send_messages
```

关键边界：
- 网关在媒体下载前执行，避免未触发回复的图片/视频下载成本。
- 群聊主动回复判断按需调用 `prepare_message(..., before_time=msg_time)`。执行时由 qq_sessions 按轮次重建历史，缺少持久化触发 ID 时才回退到普通历史。
- 群聊由 GroupChannel 按机器人和群号串行执行，释放 workspace 后再取 delivery 锁发送。私聊按 delivery → workspace 的顺序取得锁。禁止在 workspace 内反向获取投递锁。
- 平台消息按机器人和会话去重；当前消息、引用和历史共用媒体预算，当前输入优先。
- QQ 最终文本确认发送成功后才写入 assistant 历史；队列与投递失败规则见 `docs/message_flow.md`。
- QQ 私聊和群聊只投递最终回复、媒体工件、必要的失败提示和周额度提醒，不发送思考、工具调用、子代理或过程发言等状态消息，也不为群聊状态分类调用 Decision。周额度提醒仅在私聊和点名群聊中发送。低额度提醒在回复确认送达后按 QQ 号和周次去重，不写入助手历史。未点名的群聊主动回复遇到 `weekly_quota_exceeded` 时静默结算。中性编排与运行时提供可选的 `progress_reporter`，QQ 入口省略该参数。

---

## Module Map

### `plugins/` — NoneBot 事件入口

| 模块 | 职责 |
|------|------|
| `plugins/agent` | 核心对话入口：消息提取、引用上下文、文件暂存、DB 写入、回复门控、Agent 调度、回复发送 |
| `plugins/events` | 四类 Milky 申请事件：独立持久化收件箱、规则/受限决策、执行校验与恢复；默认只记录，`/events` 仅超级用户私聊管理，详见 `docs/platform-events.md` |
| `plugins/clockwork` | APScheduler 定时任务系统：内置任务、用户自动任务、任务命令、执行历史；只负责注册 `daily_news` 任务，处理器位于 `core.adapters.news.scheduler` |
| `plugins/news` | 通过主 Agent 调用 `daily-news` 技能，负责证据校验、归档、渲染与逐目标投递；`/news` 仅超级用户可用 |
| `plugins/playground` | `/paint`、`/video` 命令和戳一戳响应；直接调用共享图片/视频服务 |
| `plugins/toolbox` | 工具箱命令：`/update`、`/restart`、`/model`、`/quota`、`/set wake`、`/vehelp`，以及技能沙箱初始化；`/update`、`/restart` 仅超级用户可用，`/model` 查看模型配置，`/quota` 无需模型即可查询本人聊天周额度 |
| `plugins/wolfx` | Wolfx CENC 地震预警：`cenc_client.py` 维护 WebSocket 长连接与重连，`cenc_handler.py` 去重、渲染并推送 |

`plugins/agent` 的 `handlers.py` 接入 NoneBot 事件并装配平台回调。消息组件位于 `core/adapters/milky/`，会话组件位于 `core/application/qq/`。`message_normalizer.py`、`reply_context.py`、
`gateway.py`、`attachments.py` 分别负责归一化、引用、回复门控和附件暂存。`session_admission.py` 管理准入和取消，
`qq_request.py` 分离原文与模型输入，`qq_orchestration.py` 通过中性端口执行单轮编排，`qq_conversation.py` 绑定 QQ 权限和一次性投递。
模型请求的媒体预算由 `core/runtime/media_inputs.py` 执行。
Milky `light_app` / `xml` 卡片通过 `core/card_message.py` 本地解析常见展示字段，提取来源、标题、摘要和 HTTP(S) 链接并标记为未核实用户数据；当前消息、引用、转发和平台历史工具共用此解析，不自动下载封面或链接正文，失败保留未解析提示。
`core/adapters/milky/bindings/` 提供 QQ 适配器；`adapters/__init__.py` 只加载纯 facade，不注册 matcher。
`plugins/toolbox` 分为 `settings.py`、`update.py`、`menu.py`，模型和设置列表、VE 参数菜单与 `/task` 查询共用 `core/adapters/milky/command_cards.py` 的 A2UI 卡片和纯文本回退，简短操作回执直接发文本。
`plugins/news` 的日报模板位于 `core/adapters/news/templates/`（`daily_news.html` / `daily_news.css`），研究与编辑提示词是 `editor.py` 中的常量。
`plugins/news` 由 Clockwork 的 `daily_news` 任务驱动：任务不存在时注册，已存在时只把处理器迁移到
`core.adapters.news.scheduler:daily_news`，保留原有时间、启停状态和目标群。
插件包入口只在 NoneBot 加载时注册事件；引用纯组件不应触发注册。

### `core/` — 应用、运行时与基础设施

应用层和契约层只通过类型化接口接收外部能力和配置值。避免直接或经辅助模块导入 SQLModel、SQLAlchemy、NoneBot、Pydantic AI、Harness、具体适配器或 `RuntimeConfig`。数据校验可使用 Pydantic。新增接口时同步维护 [依赖检查](test/utils/agent_platform_boundary_test.py) 和 [独立进程回放](test/integration/application_boundary_test.py)。

| 文件 | 职责 |
|------|------|
| `bridge/` | 宿主 ACP 客户端、独立服务入口、版本化消息、按轮授权的 QQ 工具回调和投递确认。中性请求转换在 `application/neutral_core.py`。 |
| `runtime/` | Harness 服务内的主代理装配、运行时入口、执行与超时、用量统计、监控、工具错误、进度流、浏览器意图、Prompt、workspace 与 Subagent。 |
| `providers/` | Provider 协议与实现：`base.py` 定义 `Route`、`ChatAdapter`（按 `type` 声明协议）和 `Vendor`（官方端点的请求语义）；`openai/`、`anthropic/`、`google/` 和 `deepseek/` 各自实现；详见 `docs/providers.md` |
| `contracts/` | 平台无关契约：`models.py` 值对象（消息段、参与者、会话、请求/响应、投递回执）、`ports.py` 的 `AgentCore`/`ReplyPolicy`/`HistoryStore`/`DeliveryPort`/`PlatformToolProvider`、`identity.py` 的 workspace key 归一化 |
| `application/orchestration.py` | `ConversationOrchestrator`：历史 → 门控 → Agent → 投递的平台中性单轮生命周期；QQ 生产入口已接入 |
| `contracts/tasks.py` | 任务领取、分发、发送前复核和执行结算。任务表位于 `infrastructure/database/tasks.py`，应用层只接收不可变的领取快照。 |
| `contracts/quota.py` / `contracts/recovery.py` | QQ 周额度和群聊恢复来源。预算存储由 `infrastructure/weekly_budget.py` 管理，检查点读写由 `runtime/qq_tasks.py` 管理。 |
| `application/news/ports.py` | 日报证据、编辑和归档接口。具体来源、配置加载和归档由 `adapters/news/` 提供。 |
| `contracts/qq.py` / `application/qq/qq_services.py` | QQ 平台服务协议与宿主绑定。生产实现为 `core/adapters/milky/bindings/milky_services.py` |
| `runtime/entry_policy.py` | 按当轮身份选择工具、工作区、规划、记忆、预算和续答能力，复核群聊工具参数 |
| `decision/` | 平台无关 Decision provider：`llm.py`（LLM 决策）、`reply_gate.py`（回复门控打分）、`models.py`（决策契约） |
| `infrastructure/database/` | SQLite/SQLAlchemy 包：`engine`（连接、线程调度）、`models`（表模型）、`schema`（索引与结构校验）、`fts`（FTS5）、`rows`/`store`（历史构造与 `MessageDatabase`）、`attachments`、`search`、`settings`、`events`、`maintenance`；公开 API 由 `__init__.py` 再导出 |
| `runtime/execution.py` / `runtime/runtime_gateway.py` | 内置 Agent 的统一请求/结果、运行 ID、超时和取消边界 |
| `delivery.py` | 不可变投递结果 |
| `infrastructure/database/qq_sessions.py` / `runtime/session_context.py` | QQ 持久轮次、投递结算及跨轮历史预算 |
| `adapters/milky/message.py` | 共享消息段提取、媒体下载、Markdown/图片回复渲染和投递 |
| `infrastructure/configs.py` | `RuntimeConfig`：从 `env.toml` 读取模型、端点、密钥、功能开关和运行配置 |
| `providers/llm_factory.py` | 解析供应商 profile 与协议为 `Route`，经 `providers/` 注册表分发模型构造和能力判断；自身不含供应商分支 |
| `decision/decision_llm.py` | 轻量结构化决策，供门控和浏览器捕获意图等判断使用 |
| `infrastructure/rendering/markdown_render.py` | Markdown → 图片，使用本地 Mermaid/ECharts/KaTeX/Prism 渲染增强内容，适配 QQ 文本/图片发送 |
| `infrastructure/browser_capture.py` | Playwright 截图/录屏/页面数据提取，带浏览器重启和超时处理 |
| `infrastructure/media/paint_service.py` / `infrastructure/media/video_service.py` | 共享图片和视频生成服务，供命令和 Agent 工具复用 |
| `infrastructure/media/speech_recognition.py` / `infrastructure/media/speech_synthesis.py` | DeepSeek 与 OpenAI 托管语音识别与合成的限额、超时和错误码封装；`get_speech` 工件自动发送 |
| `infrastructure/media/speech_decode.py` | 隔离子进程中的 SILK 解码，供托管识别前转换 QQ 语音 |
| `capabilities/agent_files.py` | 工具文件路径与虚拟挂载解析，手动 OCR 外发前复核 SDK 工作区 |
| `application/qq/milky_tools.py` | Milky API 参数解析、路径/URL/base64 输入处理、结果格式化和文件解析兼容导出 |
| `infrastructure/http_client.py` | 命名 httpx2 AsyncClient 注册表，统一关闭生命周期 |
| `capabilities/tool_helpers.py` | 读取工具的可信上下文、用户和群身份以及图片与视频输入 |
| `contracts/ens_gate.py` | ENS 气象工具上下文门控 |

### `models/` — 模型目录

`models/catalog.py` 读取 `models/data/catalog.json`、`models/data/providers/*.json` 和 OpenRouter / LobeHub 本地名称快照，
提供供应商和模型的规范化查询与显示名。`core/providers/llm_factory.py` 解析路由，`core/providers/pydantic_models.py` 构造 Pydantic AI 模型。模型目录提供上下文窗口、输出上限和能力元数据。目录外模型按未知模型降级。

### `tools/` — Agent 可调用工具

`tools/__init__.py` 从 `tools/*.py` 发现普通和受控工具，从 `skills/<name>/tools/` 发现领域工具，并合并 Provider 注册的工具。

| 分组 | 代表模块 | 说明 |
|------|----------|------|
| `main` | `adapter`、`milky_*`、`memory`、`deepseek_search`、`paint`、`video`、`speech`、`reminder`、`scheduled_task` 及 Provider 工具 | QQ 平台、聊天历史、通用联网、媒体生成、提醒、余额查询和 OCR |
| `skills` | `comet`、`space_weather`、`satellite`、`earthquake`、`radar`、`typhoon`、`ens_*`、`iching`、`tarot`、`NRC*` | 读取或固定加载相应技能后才向主模型公开的领域工具 |
| `restricted` | `webpage_screenshot`、`webpage_recording` | Decision LLM 判断用户明确请求截图或录屏后才公开 |
| `external` | MCP tools | `agent_tools.native_toolsets()` 按 `mcp.json` 加载 Pydantic AI 工具集，并检查重名 |

- 纯文本查询可用 `LocalQuery`，需要 QQ 身份时用 `LocalQuery.with_context` 声明带 `RunContext[AgentContext]` 的入口。只读授权按注册对象、技能、模块与名称核对，不授予整模块权限。领域工具放在 `skills/<name>/tools/`，工具名在同一技能 `SKILL.md` 的 `metadata.include_tools` 中以空格分隔列出。仅供内部使用的模块名以 `_` 开头。
- Provider 可在自己的 `tools/` 包中注册直连工具。DeepSeek 服务余额仅限已绑定的超级用户 QQ 私聊查询，手动 OCR 只在前台私聊和点名群聊中可用，公开和执行时都要核对身份。
- `core/runtime/harness_skills.py` 通过 `Skills` 扫描内置目录，带工具的技能绑定同名 `Capability`。显式加载和成功读取清单共用 SDK 的加载状态，下一次模型请求才能使用对应工具。固定技能首轮生效，QQ 续答重新授权。
- 带工件、写操作或需要额外运行状态的工具沿用 `core.capabilities.tool_registry.tool`。业务参数由 Pydantic AI 校验。`context`、`state`、`workspace`、`tool_call_id` 由运行时按需注入，不向模型公开。带工件的工具声明返回类型 `ToolResult`，返回 `ToolResult(content, artifact)`。媒体和表情只通过可信回执提取后投递，任务列表快照供本轮卡片渲染。

---

## Agent Construction

QQ 私聊与[基础群聊](docs/message_flow.md#群聊) 共用 `QqConversation`，按当轮身份绑定 `PrivateChatRun` 或 `GroupRun`。历史由 QQ 会话表提供，使用 Pydantic AI 原生 `Conversation` 和 Harness。群聊只读访问工作区，按机器人和群号挂载群笔记。

`ChatEngine.chat_agent()` 的关键行为：
- 构造函数不创建模型或连接 MCP。首轮初始化组件，`config.REVISION` 变化后在下一轮重建。
- Clockwork 的 `scheduled-task` 必须绑定受限的 QQ 身份，群聊、私聊及静默模式仅允许联网、领域技能和媒体生成，由调度器投递。
- QQ、定时任务和日报共用 `AcpRuntime`。NoneBot 插件和宿主适配器禁止加载 `core.runtime` 和 Harness。只有 Harness 服务调用 `HyperBotRuntime` 与 `chat_agent()`。宿主按会话复核平台工具，撤销回调后禁止重放。门控、辅助模型、事件建议和额度操作也通过 ACP 扩展执行。详见 [ACP 进程边界](docs/agent-boundaries.md#acp-进程边界)。
- 使用 `config.ADVAN_MODEL` 创建主对话模型；`assistant_agent()` 默认使用 `config.BASIC_MODEL`，决策判断使用 `config.DECISION_MODEL`。
- 在 `[models]` 中用 `advanced_reasoning_effort` 和 `basic_reasoning_effort` 分别设置主模型和辅助模型的思考强度。两项均支持 `responses` 和 `chat_completions`。辅助 Agent、文档子代理和逆地理编码共用辅助模型设置。
- Responses 主模型的思考强度留空时沿用 `[agent].reasoning_effort`（默认 `medium`）。其他留空情况使用供应商默认值。主 Agent 在 Responses 路由下还会传入 `verbosity = "low"`。
- 根据模型自身的 `capabilities` 判断是否保留视觉输入；不支持 vision 时会移除图片并追加“图片已省略”提示。
- 主代理接收当前消息和按预算裁剪的历史，直接使用聊天检索和基础消息工具。领域、群操作与媒体工具根据本轮技能和权限开放。
- `core/runtime/subagents/` 声明只读的 `document-agent`。Harness 的 `SubAgents` 为它提供本轮工作区，不继承主代理业务工具。文档分析在本轮返回，已完成的结果随主代理的跨轮任务保存。只有主代理可以通过 AskUser 追问。
- `AgentContext` 通过 `deps` 提供不可变身份、群权限、工作区挂载和路径限制。模型消息使用 Pydantic AI 原生类型，业务回执使用 `TurnMessage`，其 `role` 为 `user`、`assistant`、`system` 或 `tool`。可变轮次状态只用于消息、媒体和控制标记。
- `HarnessWorkspace` 负责路径映射与访问控制。
  - 默认根目录为 `cache/sandbox/workspaces/{workspace_key}`
  - `/skills/`: 仓库内置 `skills/`，Agent 只读
  - `/memory/{workspace_key}/`: `cache/sandbox/memory/{workspace_key}`
- 工作区准备阶段会补齐空的 `SOUL.md`。群聊附件目录中的同名文件仅作兼容占位，不能作为群笔记的回退来源。
- `pydantic_runtime.py` 使用 `UsageLimits` 控制请求和工具预算，使用 `DetectLoops` 防止重复调用。按轮启用 `Skills`、`FileSystem`、`Planning`、`Memory`、`SubAgents` 和 `ToolSearch`。
- 官方 OpenAI Responses 主 Agent 按模型目录的独立能力标记挂载原生工具。工具检索可用 `native_tool_search = false` 关闭，兼容 Responses 网关须显式设置 `true`。原生绘图与 `get_paint` 共享权限与限流，代码解释器默认开启，文件检索按 workspace 配置向量库。Chat Completions 使用普通工具绑定。详见 `docs/openai-platform.md`。
- 在 `before_model_request` 接收本步工具回执，在 `prepare_model_request` 复核每次尝试。用 `get_wrapper_model` 绑定 SDK 选中的模型，只在实际调用时扣减尝试额度。收尾时先检查 `wrapped_up_by`，避免重复添加 `WrapUpAtLimits` 的提示。
- `RetryOnModelErrors` 处理瞬时模型错误。前台私聊主模型同一步对同一模型的重试与退避共用 SDK 的 `request_timeout`。托管联网失败时优先按供应商策略在当前请求降级。只读工具异常返回脱敏提示，写操作和未分类工具异常终止当前轮次，禁止整轮重试。
- 每次请求在 SDK 压缩后使用 `post_compaction_window` 选取原生消息。媒体预算直接作用于原生提示和工具返回，超限时只替换受影响的部分。按完整轮次裁剪 QQ 历史。禁止从投递回执或用量估算数据重建模型历史。
- 前台 QQ 每轮创建独立的内存 WorkLog。经 QQ 身份校验的前台私聊和点名群聊可使用 `qq_tasks.py` 的 AskUser 续答和 StepPersistence 恢复。群聊按机器人、群号和发言者隔离，校验成员边界、撤回和取消记录。续答凭当轮用户原文和编号消费，不接受引用代答。恢复只能总结已完成步骤，结果不明的调用不得重放。
- 主代理的逻辑请求、实际调用尝试和工具预算分别由 `[limits].agent_model_call_limit`、`agent_model_attempt_limit` 和 `agent_tool_call_limit` 控制。尝试上限为 0 时，前台私聊和群聊在请求上限之上分别增加 `private_model_retry_reserve` 和 `group_model_retry_reserve`，其他入口沿用请求上限。前台私聊和群聊都启用单轮计划和只读文档委派。文档子代理有独立调用预算，模型费用计入发言者的 `qq_weekly_usd_limit`，按 QQ 号跨私聊和群聊共享，北京时间周一零点重置，默认 1 美元，0 关闭。
- 前台私聊分别计算排队和执行期限。最后一次主模型请求仅允许收尾。敏感工具调用前检查权限，发送前检查本轮文件版本。详见 `docs/agent-execution-controls.md`。
- QQ 按机器人、群号和用户号保存个人轮次及两次触发之间的本人补充。所有群默认按引用或近期送达时间跨成员续接本群同一机器人的公开问答。每轮创建独立 Agent，确认送达的正文、回执索引和轮次原子落库。详见 `docs/agent-sessions.md`。
- `managed_agent_turn` 收集模型请求和工具用量，成功/失败返回 `usage`，取消也保留进程内统计，保留最近 100 轮无正文记录。详见 `docs/agent-execution-controls.md`。
- `HarnessWorkspace` 禁止写入内置 skills 路径。

Prompt 加载链：
- `ChatEngine.load_system_prompt()` 组合 `prompts/AGENTS.md` 的全局规范与入口专属说明。QQ 使用 `[bot].system_prompt` 基础人设、`prompts/qq.md` 和当前会话风格，`{name}` 按唤醒词注入。定时任务和日报归档使用各自的任务说明。
- Harness 的 `Memory` 按当轮权限挂载。群聊使用 `HarnessWorkspace.group_memory_store`，离线群任务和日报归档不注入 SOUL。
- QQ 按需读取 rich-markdown 和 qq-a2ui，显式 pinned_skills 仍有效。无原生工具检索时，Harness 按当轮能力筛选工具，再由 split_qq_tools 拆分，按 qq-group、qq-files、qq-account、qq-media、qq-tasks 的 include_tools 在当轮公开。
- 从 Harness 本轮扫描的技能文件读取 `metadata.include_tools`。只缓存静态声明，每轮按实际注册的工具重新取交集。
- 固定技能由 `TurnMessage` 标记 `context_source=pinned_skill`，属于当轮操作说明。持久会话保存本人输入和确认送达的回复正文。
- `/skills/rich-markdown/SKILL.md` 定义内容关系与基本 Markdown 组件语法；正文直接写 Markdown，按需插入 `::card`、分区、分栏、步骤或媒体，整条卡片或比较回复优先按 `/skills/qq-a2ui/SKILL.md` 编写 A2UI Express。该技能由官方 SDK 从静态组件目录生成。详细字段、数据与媒体契约位于其 `references/`；旧 ui JSON 契约位于 `references/legacy-ui.md`。短聊天与需要复制的回复保持文字，500 字转图规则只控制发送方式。
- `core/adapters/milky/prompts/reply_check.md` 用于群聊是否应主动回复的 Decision LLM 判断。
- 每日新闻技能位于 `/skills/daily-news/SKILL.md`。主 Agent 可按聊天请求加载，定时和预览入口固定加载同一技能。`core/application/news/editor.py` 根据主模型返回的搜索摘要校验 `NewsPayload` 引证。模板位于 `core/adapters/news/templates/`。
- ENS 工作流位于 `/skills/ens-weather/SKILL.md`。QQ 的 `vep` 请求会固定加载该技能，专业工具仍由原始消息前缀门控。

---

## Data & Persistence

Bot 与 Harness 默认分别使用 state/bot 和 state/harness，见[存储说明](docs/storage.md)。以下路径使用历史布局。未设置时默认使用 `sqlite:///hyperbot.db`。只有旧库 `frontier.db` 时继续使用它。`core/infrastructure/database/` 包会：
- 开启 SQLite WAL、busy timeout、cache/mmap、FTS5 支持和面向查询形状的索引。
- 纯 SQL 仓储使用异步连接，含文件操作的事务在线程中完成，内存库复用原连接。
- 存储普通消息、合并转发 derived messages、图片/附件索引、群级 key-value 设置。
- `Message.id` 是独立主键，`time` 仅表示时间；附件、转发和 FTS 使用 ID 关联。`insert()` 返回 `MessageInsertResult(message_id, time, inserted)`。
- 启动时检查已有消息表的必要列和主键，通过 Alembic 升级受支持的库并维护索引/FTS，不修补不兼容的历史表；结构要求见 `docs/database-identity-migration.md`。
- 通过 `prepare_message()` 将历史消息格式化为 JSON metadata + content，并把可用历史图片重新注入为 `image_url`。

附件和 Agent 文件路径：
- 消息图片和上传文件保存在 `cache/sandbox/memory/{workspace_key}/...`。
- 私聊主笔记位于 `cache/sandbox/memory/dm-{user_id}/SOUL.md`。群笔记位于 `cache/hyperbot/groups/notebooks/{scope}/SOUL.md`，按机器人和群号隔离，文件工具不可见。
- Agent 默认工作区在 `cache/sandbox/workspaces/{workspace_key}`。
- 工具和回复里暴露给 Agent 的虚拟路径通常是 `/memory/{workspace_key}/...` 或 `/skills/...`。

---

## Config Notes

消息媒体默认兼容 Clash TUN 的 Fake-IP DNS：仅域名解析结果全部位于 `198.18.0.0/15` 或 `2001:2::/48` 时，通过固定公网引导的 DoH 查询真实公网 IP，再校验并固定连接。`[agent].message_media_fake_ip_fallback` 可关闭；不能直接放行 Fake-IP 或真实内网地址。详见 [消息媒体网络](docs/message-media-network.md)。

`env.toml.example` 是快速启动模板，按需覆盖的字段见 `docs/configuration.md` 和 `core/infrastructure/configs.py`。仅接受显式 `config_version = 2`，旧配置分区、provider 别名、`use_responses_api` 和绘图尺寸迁移已移除。代码中不要硬编码模型名、provider、base URL 或 API key，使用 `RuntimeConfig`。

`[speech_recognition]` 与 `[speech_synthesis]` 默认关闭，`backend` 可选 DeepSeek 或 OpenAI，`credentials_profile` 指向供应商 profile。
识别结果作为用户语音转写进入 Agent，原始音频保留为附件。OpenAI 默认通过 Realtime 合成语音，QQ 投递时显示 AI 合成标签。
配置与调用入口见 `docs/openai-platform.md` 和 `docs/deepseek-media.md`。

模型路由规则：
- 显式 `*_model_provider` 优先。
- 所有 `*_model_provider`（包括 paint/video）均指向 `[providers.<name>]`；供应商 profile 用 `type` 选择协议适配器、用 `api_mode` 管理协议，并统一保存 base URL 和 API key。Decision 的结构化策略由可选 `structured_output_method` 指定，默认 `auto`。
- 绘图 provider 使用 `type = "openai"`。官方端点统一走 Images API 的生成和编辑接口，独立于聊天协议。兼容网关在 `chat_completions` 下使用 Images API，在 `responses` 下使用依赖网关重写顶层模型的 `image_generation` 路径。Images API 返回的 URL 经 PublicFetcher 校验公网地址后下载，请求不携带 provider 凭据。
- 视频仅通过支持 Videos API 的兼容网关提供。配置 `video_model` 和 `video_model_provider`，将对应的 `type = "openai"` profile 指向网关。下载上限为 20 MB，结果链接经 PublicFetcher 校验公网地址后下载。
- 主模型为官方 DeepSeek Flash 时，Chat Completions、Responses 和 Anthropic Messages 路由默认启用 `deepseek_web_search` 和 `deepseek_read_url`。归档日报可通过这三种协议收集可校验证据。详见 `docs/deepseek-web-search.md`。
- 没有显式 provider 时，`llm_factory.py` 会根据模型名前缀推断：`deepseek*`、`gemini-*`、`claude-*`，其余走 OpenAI-compatible。

配置修改后重启对应服务。`RuntimeConfig.updated()` 返回新快照，现有轮次继续使用原配置。

---

## Key Patterns & Conventions

### 延迟 import 避免循环依赖

`core/runtime/cognitive.py` 会 import `tools.agent_tools`，而部分工具需要调用 `assistant_agent()`。这类回引必须放在函数体内：

```python
from core.runtime import assistant_agent  # 放在函数内，避免循环依赖
```

不要在 `core/runtime/cognitive.py` 顶层 import 具体 tool 模块。

### 工件与平台边界

本地工具通过 `ToolReturn.metadata` 传递 `LocalResult` 回执。核心提取可信工件和模型原生媒体并转换为 `AgentArtifact`，MCP 返回的普通字典不进入 QQ 发送器。平台消息对象由投递端构造。

### Agent 返回值约定

`chat_agent()` 返回：

```python
{
    "response": {"messages": [TurnMessage(...)]},
    "total_time": float,
    "artifacts": list[AgentArtifact],
    "should_reply": bool,
    "status": "success" | "silent" | "failed" | "timeout",
    "run_id": str,
    "error": str | None,  # 仅错误路径
}
```

`QqTurnService` 负责排队、准备会话和结算，`_run_qq_neutral()` 装配中性端口。QQ 复用下载前的 `GateDecision`。普通文本沿用模型供应商的内容策略，本地不做独立分类或改写。媒体工件和最终文本/图片回复由 `QqDelivery` 经中立投递端口发送。确认送达的正文与轮次结算在同一个事务提交。发送函数返回 `DeliveryResult`，生成成功和送达成功分别判断。

### 输出发送规则

- 短文本优先走 QQ 文本。
- 普通文字达到 `[agent].message_image_text_threshold`（默认 500 字符）、Markdown 表格、LaTeX、Mermaid，以及 `chart`/`stats`/`timeline`/`ui` 增强块与有效 Markdown 组件走 Markdown → 图片。短标题、列表和代码块本身不强制转图。
- Markdown 组件由 `core/infrastructure/rendering/markdown_components.py` 作为 MarkdownIt block rule 解析，字面量属性与正文转换为同一受控组件树；代码块中的语法示例不执行，无效组件保留正文。正文保持原生 Markdown，步骤支持格式化正文和代码；旧 `ui` JSON 继续兼容。组件树组合正文、无边框分区、彩色卡片、列表、属性、引文、来源、状态、数据和媒体组件。地图/图片/iframe 经 `core/infrastructure/rendering/markdown_media.py` 预加载；外部页面在无会话的隔离 context 中截图，最终 iframe 仅装载离线快照。所有远程资源逐次校验公网地址并固定连接 IP，禁止写请求、内网、文件和 WebSocket；原始消息页面仍阻止远程请求。整条回复由 `core/infrastructure/rendering/message_surface.py` 编译为 A2UI 1.0 界面。查询自己的自动任务时，渲染器从本轮工具快照绑定模板行，纯文本和截图共用同一份数据。纯文本按组件顺序提取，截图由 `renderer/src/message-surface.tsx` 通过官方 MessageProcessor 和 A2uiSurface 渲染。组件视图位于 `renderer/src/message-ui.tsx`，使用 React + TypeScript、Tailwind CSS 与定制的 shadcn/ui 源码组件；主题位于 `renderer/src/theme.css`，Markdown 排版位于 `templates/markdown_render.css`。Python 校验模型通过 `scripts/generate_renderer_types.py` 生成 TypeScript 类型与 A2UI 目录，CI 检查同步；Vite 输出本地 IIFE，生产不需要 Node.js。契约与容量限制位于 `core/infrastructure/rendering/markdown_rich.py` 和 `/skills/rich-markdown/references/`。`prose`（含步骤正文）的 HTML 仅由服务端关闭 HTML/图片的 Markdown 解析器生成，不接受模型提供的 `rendered` 字段。不允许原始 HTML、任意样式或交互控件。保留 QQ 可点开和放大的完整长图。
- 文本发送失败时会尝试图片回退。
- 多段媒体工件会拆分并串行发送，避免 QQ 消息顺序混乱。

### 权限与高影响操作

QQ 工具通过 `require_qq_bot(context)` 获取会话绑定的 Milky 账号。账号缺失或离线时拒绝平台调用。平台服务由宿主注入 `AgentContext.qq_services`，历史和附件工具通过该接口访问共享消息库。中性执行层、通用工具和技能不要导入 NoneBot 或插件。独立入口显式传入非 QQ 的 `ConversationRef`，只加载通用工具。媒体由工具返回 `AgentArtifact`，只在平台投递端构造消息段。

调整会话置顶、修改机器人头像、昵称和签名，以及读取 Cookie 或 CSRF 令牌时，工具执行前必须通过 `require_bot_owner(context)` 校验超级用户身份。

Milky 群管理工具通过 `require_admin_group` 校验 `AgentContext.group_id` 和 `group_member_role`，再向平台实时复核请求者的群权限。新增群管或平台写操作时复用现有权限检查，禁止从模型参数或可变轮次状态获取授权身份。

---

## Gotchas

1. `core/infrastructure/database/` 仍包含索引、FTS、附件文件、derived messages 和线程调度；历史迁移已移除，启动时检查当前表结构。修改前先读相关测试，避免破坏历史注入和搜索性能。

2. 配置模块导入时不读取配置文件。测试通过 `config_scope` 绑定快照，禁止写入全局配置。

3. `message_gateway()` 在媒体下载前运行。不要在网关前引入必须下载媒体的逻辑。

4. Browser capture 工具不是普通兜底工具。`webpage_screenshot` / `webpage_recording` 只有在 Decision LLM 判断用户明确要求网页外观/录屏时才暴露。

5. 提示词分层：`prompts/AGENTS.md` 全局规范适用所有主 Agent 入口。QQ 基本人设来自 `env.toml`，消息信封和聊天工具说明在 `prompts/qq.md`。授权挂载的 `SOUL.md` 由 Memory 中间件注入，QQ 富文本决策技能按需读取，详细工作流与组件契约按需读取。

6. 测试依赖 monkeypatch 和第三方 stub。插件测试通常先 patch `nonebot.require`，再延迟 import `plugins.agent.handlers`。

7. 本地可能存在真实 `env.toml`、`.env`、`hyperbot.db`、`frontier.db`、`cache/`。做文档或代码变更时不要读取或泄露其中的密钥和私聊数据，除非用户明确要求。

---

## Testing

优先使用项目自己的 uv 环境：

```bash
uv sync --locked --group dev
uv run --locked pytest test/ -x -v
uv run --locked pytest test/utils/agents_test.py -x
uv run --locked pytest --collect-only -q
uv run --locked ruff check .
uv run --locked ty check core plugins tools models skills
```

测试规模以 `--collect-only` 输出为准，覆盖：
- Agent 消息主流程和图片/文件记忆
- `ChatEngine`、LLM 路由、进度事件
- 消息提取、网关、权限与投递、Markdown 渲染
- SQLite schema、索引、FTS、附件清理、历史检索
- Milky 平台工具、媒体工具、ENS/天气/天文/占卜工具
- clockwork 定时任务和日报工作流
- 独立进程中的 Pydantic AI Harness、供应商协议、MCP 契约、取消与超时、配置拒绝、消息身份和投递失败

写测试时的惯例：
- 使用 `nonebug` 的 `App.test_matcher()` 模拟 NoneBot 事件。
- 使用 `monkeypatch` 替换模块级对象，如 `chat_engine`、`core.adapters.milky.storage.messages_db`、`run_serialized`。
- 测试收集阶段和每项测试均使用临时目录与 v2 `env.toml`，不要依赖仓库根目录的真实配置。

---

## Engineering Practice

- 改动用户行为、配置或运行边界时，同步检查 README、对应设计文档和相关代码注释。注释优先解释权限、时序和回退条件。
- 先读周围代码和相关测试，再改。
- 变更范围限定在请求行为内，避免无关重构和格式化 churn。
- 新增工具优先复用 `core/application/qq/milky_tools.py`、`core/capabilities/tool_helpers.py`、`core/infrastructure/http_client.py` 的既有模式。
- 行为变更要补针对性测试；共享工具、消息主流程、DB schema、权限逻辑尤其需要测试。
- 完成前运行最窄有效测试或 lint；没跑的命令要说明。
- 保留用户或同事已有的工作区修改，不要未经要求 revert。
