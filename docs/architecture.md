# HyperBot QQ 运行与维护边界

## QQ 宿主与原生 Harness

HyperBot QQ 是 NoneBot2 宿主，Python 项目名为 `hyperbot-qq`。私聊与群聊共用 Pydantic AI 的 `Agent.run`，每次触发创建新 Agent。QQ 会话表保存历史和投递回执，Harness 提供当前轮的工具、技能和记忆。

| 组件 | 职责 |
| --- | --- |
| `QqTurnService` | 排队、历史、撤回、超时、额度提示和投递结算 |
| `ConversationOrchestrator` | 通过中性端口驱动单轮对话，复用已完成的门控判断 |
| `QqConversation` / `QqServices` | 绑定 QQ 当轮权限与投递目标，按需解析宿主账号和资源 |
| `HyperBotCore` | 平台中性请求和回复的转换 |
| `AcpRuntime` / `AcpClient` | 宿主通过 ACP 发起请求、验证平台回调并管理连接 |
| `HarnessAgent` / `HyperBotRuntime` | Harness 服务接收请求、执行模型调用并管理取消和超时 |
| `ChatEngine` / `EntryPolicy` | 选择模型、筛选工具、组装入口允许的 Harness 能力 |
| `AgentContext` / `AgentState` | 单轮身份、权限和工具输入 |
| `HyperBotSettings` | 校验宿主配置 |

详见[通讯、会话编排与 Harness](agent-boundaries.md)，其中包含独立接入示例和各层的接口约定。

### QQ 前台轮次

1. [事件入口](../plugins/agent/handlers.py) 在下载媒体前调用回复网关。群聊通过 `GroupChannel` 判断点名，按配置对主动参与候选调用 Decision。
2. [QqTurnService](../core/application/qq/qq_orchestration.py) 使用脱离原生事件的请求排队并准备会话。`ConversationOrchestrator` 通过 `QqHistoryStore` 加载本轮历史，复用门控结果。[QqConversation](../core/application/qq/qq_conversation.py) 核对机器人、会话、发言者和工作区，绑定私聊或群聊权限。
3. 调用模型时，宿主绑定本轮权限和笔记存储。群聊通过已校验的群身份挂载笔记，缺少挂载时跳过 Memory。工作区键只含群号，不能用来选择群笔记。具体路径见[会话与长期记忆](agent-sessions.md#会话与长期记忆)。
4. 发送前由场景策略复核投递条件。确认送达后才处理回执，退出时释放本轮资源。失败与部分投递的结算见[消息投递边界](message_flow.md)。

## 插件组件归属

NoneBot 只在加载插件时注册事件。一个进程中复用同一套任务服务，业务代码不导入插件包。

| 目录 | 职责 |
| --- | --- |
| [contracts](../core/contracts/) | 平台消息、交付回执、运行请求和结果。独立于 NoneBot、数据库及 Agent SDK。 |
| [application](../core/application/) | 会话编排、QQ 授权与续答、定时执行、新闻证据和归档工作流。 |
| [bridge](../core/bridge/) | ACP 客户端、Harness 服务入口、消息格式与受限的反向调用。 |
| [runtime](../core/runtime/) | 将已授权的输入转换为原生工具集、能力和模型消息，驱动 Agent.run。 |
| [adapters](../core/adapters/) | Milky 消息与附件、Clockwork 调度适配、日报渲染与投递。 |
| [bootstrap](../core/bootstrap/) | 绑定宿主及任务服务。未绑定时拒绝平台操作。 |
| [infrastructure](../core/infrastructure/) | 配置、SQLite、网络、浏览器、媒体和渲染。 |
| [capabilities](../core/capabilities/) 和 [providers](../core/providers/) | 工具授权和发现、MCP、模型路由和供应商集成。 |

QQ 通过 AgentCore 和 DeliveryPort 执行并结算。定时任务和日报使用同一个 [PromptRuntime](../core/contracts/runtime.py)。
日报只在研究时请求执行记录，修订阶段只接收结构化草稿和终止原因。定时任务在取得投递凭据后由宿主发送。
恢复调度前，Clockwork 把旧日报处理器更新为 `core.adapters.news.scheduler:daily_news`，保留目标群、时间和启停状态。自动任务原有处理器路径保持有效。

### 模块间如何通信

| 调用方 | 接口 | 约束 |
| --- | --- | --- |
| QQ 宿主 → 会话编排 | [ConversationStore、SessionStore、LifecycleStore](../core/contracts/sessions.py) | 以持久化触发 ID 开始并结算一轮，撤回和成员变化会使旧授权失效。 |
| 会话编排 → 模型与投递 | [AgentCore、DeliveryPort](../core/contracts/ports.py) | 模型完成和 QQ 确认送达分别判断。发送结果未知时禁止自动重发。 |
| 模型工具 → QQ 宿主 | [QqServices、ScheduledTasks](../core/contracts/qq.py) | 宿主按当轮身份提供账号、历史、附件和任务能力。缺少绑定时拒绝操作。 |
| 定时任务、日报 → 运行时 | [PromptRuntime](../core/contracts/runtime.py) | 入口授予能力。定时任务取得投递权后才发送，日报仅研究阶段需要工具证据。 |
| 任务执行 → 存储和分发 | [TaskExecutionStore、TaskDispatcher、DeliveryLease](../core/contracts/tasks.py) | 领取返回不可变的 `TaskClaim` 和任务快照，发送前重新核对执行凭据、启停状态与目标，最后按凭据结算。 |
| QQ 额度查询和提醒 → 账户 | [QuotaFactory、QuotaAccount](../core/contracts/quota.py) | 以 QQ 号绑定账户。提醒预留只带余额、上限和释放回调。 |
| 群聊续答 → 检查点 | [CheckpointProvenance](../core/contracts/recovery.py) | 应用层复核历史触发和消息序号，运行时负责读写检查点。 |
| 日报 → 研究和归档 | [Editor、ResearchEvidence、ReportArchive](../core/application/news/ports.py) | 适配器解析供应商的搜索结果，应用层按日期和原文校验引证。 |
| 申请事件 → 收件箱和执行器 | [EventInbox、EventExecutor](../core/application/event_orchestration.py) | 申请入库、决策和执行分开，执行前重新校验。 |

[事件入口](../plugins/agent/handlers.py)托管本地 Harness 子进程或连接远端。两端使用 [ACP v2 Preview，支持 stdio 和 WSS](deployment.md)。平台工具在宿主按当轮身份复核，回调只能引用当前会话。辅助模型、门控、事件建议、周额度和群笔记清理也通过 ACP 扩展执行。断线后禁止重试整轮。Milky 负责 QQ 通信，MCP 接入外部工具。详见 [ACP 进程边界](agent-boundaries.md#acp-进程边界)。

### 应用层隔离

应用层使用 Python `typing.Protocol` 声明所需操作，通过参数接收实现和配置值。跨模块传递数据对象，Pydantic 用于数据校验。应用层不读取配置文件或上下文配置，不加载 NoneBot、SQLAlchemy、Pydantic AI、Harness 或具体供应商。模型消息历史仍由 Pydantic AI 管理。

例如，[宿主装配](../core/bootstrap/services.py)把存储、分发器和超时设置交给 [TaskExecutor](../core/application/tasks/task_execution.py)。[任务表](../core/infrastructure/database/tasks.py)留在数据库层。处理器由[调度适配器](../core/adapters/scheduler/dispatch.py)解析，执行器只处理任务快照和 `TaskRunResult`。同样，[QQ 额度适配器](../core/adapters/milky/quota.py)注入[周额度实现](../core/infrastructure/weekly_budget.py)，上层不接触 SDK 预算对象和 SQLite 连接。

[静态依赖检查](../test/utils/agent_platform_boundary_test.py)覆盖函数内、相对路径和类型注解中的导入。[独立进程回放](../test/integration/application_boundary_test.py)在空目录中禁止加载框架及具体实现，导入全部应用与契约模块，再用替身验证定时任务、投递结果不明和额度提醒。

## 请求生命周期

QQ、用户定时任务和日报通过 `AcpRuntime.prompt(AgentRuntimeRequest)` 发起调用。
Harness 服务按轮创建 `ChatEngine`，由 `HyperBotRuntime.prompt` 执行。宿主只消费 `AgentRuntimeResult`，内部执行记录默认不离开运行时。

1. 入口构造请求、可信用户/群身份及投递目标。
2. QQ 入口通过 `QqMessageAdapter` 归一化当前消息、引用和附件，`HyperBotCore` 将它们转换为模型输入。
3. `core/runtime/execution.py` 从构建模型开始管理整轮执行，应用总超时和 workspace 锁。
4. `cognitive.py` 准备本轮模型、消息和权限。[MediaInputs](../core/runtime/media_inputs.py) 按模型能力和剩余预算处理内联媒体。`pydantic_runtime.py` 通过 `Agent.run` 执行，按需启用技能、文件系统、记忆、规划、MCP 和只读文档子代理。
5. 入口使用 `core/contracts/delivery.py` 的投递结果决定是否记录已发送回复。

每个新轮次只把当前 QQ 输入转换一次，恢复任务沿用 SDK 保存的会话。Pydantic AI 负责工具调用、执行历史、压缩和模型重试。HyperBot 使用 [Pydantic AI 的请求钩子](https://pydantic.dev/docs/ai/capabilities/custom/) 分开处理每个步骤和每次尝试。

- `before_model_request` 在一个模型步骤开始时接收新增的工具回执，并设置前台私聊的请求期限。同一步重试时，QQ 只记录一次回执。
- `prepare_model_request` 在每次尝试前重新核对工具权限、托管工具和收尾提示。锁定版 2.83.0 在这个钩子之后执行[历史压缩](https://pydantic.dev/docs/ai/capabilities/compaction/)。
- `get_wrapper_model` 为 SDK 选定的模型挂载[请求适配器](../core/runtime/pydantic_runtime.py)。发送前按 `post_compaction_window` 核算媒体和 QQ 历史预算。主代理、文档子代理和辅助模型共用[调用计量](../core/runtime/usage.py)，按实际调用的模型记账。

每次发给模型的消息都保留 SDK 原有的请求边界、工具调用与结果配对、推理签名和压缩标记。需要脱敏或限制输入时，只在本次请求中替换相关部分。用量估算只读这次输入，QQ 回执只供业务层使用。两者都不会补回压缩前的消息。可用[供应商请求回放](../test/integration/context_features_test.py)检查历史裁剪和重试时的实际 HTTP 请求体。

技能加载使用 Harness 本轮扫描的只读清单。进程最多缓存 128 份 YAML 头部对应的工具名集合。声明变更后，下一轮使用新内容。每轮重新与已授权的工具取交集，技能的可见状态只在当前轮生效。

## 群聊并发与共享资源

[GroupChannel](../core/adapters/milky/group_channel.py) 按机器人和群号串行执行已通过网关的请求。等待过程中收到撤回、退群或解散通知会取消关联请求。机器人离群或群解散时，宿主在撤销进行中的请求后通知运行时清理笔记。笔记目录和存储键由[入口策略](../core/runtime/entry_policy.py)根据机器人和群号确定。

| 资源 | 并发边界 |
| --- | --- |
| 工作区 | 同一工作区的运行互斥。群聊文件工具只读，群笔记通过独立的记忆存储访问。 |
| 群长期笔记 | 按笔记目录串行读取、检索、更新、删除及解散清理。写入时将版本校验、内容替换和操作回执放在同一临界区。版本过期时存储层拒绝写入，Harness 会重读最新内容并重新应用变更。连续冲突时交给模型重试。 |
| 群回复 | 模型执行完成后取得投递锁，连续发送工件和正文。QQ 持久轮次按触发消息单独结算。 |

[run_serialized](../core/concurrency.py) 为每个事件循环和资源键维护一把 FIFO 锁，超时覆盖等待和执行。正常返回、异常或取消都会释放锁，最后一位使用者退出后移除记录。私聊取得投递锁后重新计算执行期限，再取得工作区锁。

## 结果和错误

`ChatEngine` 内部的 `AgentResult` 包含 `response`、`artifacts`、`should_reply` 和 `total_time` 字段，
以及 `status`、`run_id`、`usage`，失败时附加 `error` / `error_code`。调用预算、统计范围与工具异常规则见 [Agent 执行控制](agent-execution-controls.md)。

媒体由[工件适配器](../core/runtime/artifacts.py)从已认证的本地回执和原生媒体块提取。运行时、核心与投递端共用不可变的 `AgentArtifact`，保留顺序、文件名和合成语音标签。本地工具使用 [media_artifact](../core/media.py) 构造媒体，交给 `ToolResult`。运行时只从 `artifacts` 接收类型化工件，忽略 `uni_messages`、平台消息段和普通字典。MCP 的普通返回值没有投递权限。

- `success`：生成完成；是否送达另由投递结果确定。
- `silent`：主动选择不回复。
- `failed`：初始化、调用或输出整理失败。
- `timeout`：模型调用超时或超过整轮时间预算。
- 外部取消传播 `CancelledError`，不转换成成功回复；任务执行器记录 `cancelled`。

每轮 UUID 同时进入日志和模型运行 metadata。用户只收到分类后的提示，供应商原始异常留在日志。
主代理通过 `RetryOnModelErrors` 重试瞬时模型错误。DeepSeek 托管联网不可用时，先在当前请求中撤下该能力，再使用仍获授权的工具继续。已完成的工具调用保留在上下文中，避免整轮重跑导致重复写入。
失败后的进度通知最多再等待 1 秒；外部取消直接传播，不等待进度发送。

`agent_job_timeout_seconds` 约束整轮内置 Agent。用户自动任务执行器还覆盖结果投递阶段。
它不改变内置商人轮询等有独立时段规则的长期任务。

## 初始化和配置

导入 MCP 加载模块不会读取 `mcp.json` 或连接服务器。`native_mcp_toolsets()` 按需发现工具，缓存工具清单，每轮建立独立的 Pydantic AI `MCPToolset`。各服务独立超时，发现失败后至少间隔 60 秒再按需重试。配置移除或变更的服务停止提供旧工具，新增配置在重启后生效。

MCP 远端表单请求一律拒绝。只读通道在调用前检查本地授权、参数和服务端工具声明，详见[配置说明](configuration.md#只读-mcp)。

发现日志包含服务名、工具数量或错误类型／HTTP 状态，不输出远端异常中的 URL 和凭据。
MCP 接入统一为 Streamable HTTP：每项必须提供 HTTP(S) `url`，`transport` 默认 `http`，
也接受 `streamable_http`；不再接受旧的 stdio/SSE 接入或 `command`、`args`、`env` 字段。
`startup_timeout_seconds` 可为单个服务设置 5–300 秒发现超时；字符串 `headers` 用于认证头。
`mcp.json` 配置修改仍需重启。

## 配置生命周期

Bot 在 NoneBot driver 上持有 `BotServices`，Harness 在 `serve(config=...)` 绑定独立快照。本地子进程校验宿主提供的配置子集，远程服务自行加载配置。配置、凭据和数据库连接不经 ACP 传递。调度器派发任务时使用注册执行器时捕获的快照，`ChatEngine(config=...)` 在运行期间固定模型、预算和工具配置。更换快照后，下一轮重新构建依赖配置版本的组件。

应用服务只接收需要的值和协议实现。SDK 回调和工具通过 `config_scope` 继承当前执行上下文，退出、取消或抛错时恢复上层绑定。后台 ACP 收包循环在空白上下文中仅绑定配置，避免继承首次调用者的 QQ 身份。单独调用 Python 工具时，未显式绑定的上下文会在首次使用时加载本地配置。并发运行多套配置时，应分别传入快照或显式建立作用域。

## Clockwork 调度

| 层 | 职责 |
| --- | --- |
| [契约](../core/contracts/tasks.py) | 任务、执行权、目标与历史都是独立数据对象。仓储实现 `TaskRepository`，计时器实现 `Schedule`。 |
| [应用服务](../core/application/tasks/manager.py) | 注册、更新、恢复和执行，注入时钟、目标群校验、仓储和计时器。 |
| [状态规则](../core/application/tasks/state.py) | 校验领取、投递、过期、归档与结算。只处理输入状态、令牌和时间。 |
| [SQLite 仓储](../core/infrastructure/database/task_repository.py) | 一个写事务内读取并提交任务、群映射、账号、执行权和新增历史。事务外不保留 ORM 对象。 |
| [APScheduler 适配器](../core/adapters/scheduler/apscheduler.py) | 安装或移除触发器、读取下次运行时间、接收错过触发事件。 |
| [处理器分派](../core/adapters/scheduler/dispatch.py) | 将执行权中的账号、目标和参数交给插件。内置群发任务按领取时的群列表执行。 |

数据库保存任务定义。启动时先准备表结构和迁移日报处理器，再按持久状态恢复触发器。单个无效触发器会被记录并跳过。调度器拒绝修改时回滚仓储，仓储提交失败时尝试恢复原触发器。两个系统无法共同提交事务，若补偿也失败，需检查错误日志并在排除故障后重启 Bot。

手动运行和定时运行走同一执行入口。领取和发送前分别复核状态，发送后单独结算。读取下次触发时间失败时仍记录投递结果。一次性任务在发送中发生超时或取消时记为 `unknown` 并停用，禁止自动重放。

## 持久化

QQ 的 `QqSessionStore` 按机器人、群号和用户号持久化每个用户的会话轮次。每一轮独立执行，近期历史按上下文预算裁剪。触发与确认送达的回复通过数据库主键关联。当前发言人、权限和动态工具每轮重新绑定，群工作区和投递队列继续由群号确定。配置和恢复规则见 [QQ 持久会话](agent-sessions.md)。

进度由运行时钩子发出。取消时退出本轮执行并释放工作区锁，跨轮恢复使用 QQ 已结算的历史记录。

消息身份、时间和平台去重键是不同概念。查询可以按时间排序，但附件、转发关联和 FTS
必须使用独立消息 ID，不能再把毫秒时间戳当作唯一标识。
历史迁移已退役；当前结构要求与旧备份恢复说明见 [数据库说明](database-identity-migration.md)。启动只检查已有表结构、初始化新表并维护索引/FTS。

## 验证与依赖

提交前执行：

```bash
uv sync --locked --group dev
uv run --locked ruff check .
uv run --locked pytest test/ -q
```

CI 对运行边界执行 ty 检查。独立 Python 进程覆盖 Pydantic AI Harness、供应商协议与 MCP HTTP。
`test/integration/native_only_test.py` 阻止旧框架导入，验证插件加载、工具调用、重复调用保护、Decision 和辅助模型。也可在仅安装生产依赖的环境中执行 `uv run --locked python test/integration/native_only_test.py`。
一般单元测试在应用边界注入替身，动态导入和 monkeypatch 必须在测试结束后恢复。

依赖升级单独提交 pyproject.toml / uv.lock，并运行同一套契约测试；不要把自动升级放进机器人重启循环。
旧 API 在调用者完成迁移、测试覆盖真实行为后再删除，不能只为了缩短文件而移除兼容代码。
