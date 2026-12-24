# HyperBot QQ 运行与维护边界

Agent 与平台解耦的目标架构、统一消息协议、端口和迁移阶段见
[Agent 与平台解耦设计](agent-platform-separation.md)。本文描述当前运行边界；解耦设计文档描述未来实施边界。

## SDK 和宿主

HyperBot QQ 是 NoneBot2 宿主，Python 项目名为 `hyperbot-qq`。它通过 [HyperBot SDK](../packages/hyperbot/README.md) 的 `Atlas` 处理私聊，通过 `GroupAgent` 管理群聊。普通群聊问答由宿主装配 Pydantic AI Harness。显式群任务复用 Atlas，并独立校验群权限。

| 宿主组件 | 职责 |
| --- | --- |
| `HyperBotCore` | 平台中性请求和回复的转换 |
| `HyperBotRuntime` | 调用入口、运行结果和超时控制 |
| `ChatEngine` | 装配模型、工具与 Harness |
| `AgentContext` / `AgentState` | 单轮身份、权限和工具输入 |
| `HyperBotSettings` | 校验宿主配置 |

### QQ 前台轮次

1. [事件入口](../plugins/agent/handlers.py) 在下载媒体前调用回复网关。群聊由 `GroupChannel` 将点名、引用和群策略交给 GroupAgent。只有主动参与候选才调用网关提供的判断函数。
2. 排队后，`ConversationOrchestrator` 通过 `QqHistoryStore` 加载本轮历史。[QqConversation](../plugins/agent/qq_conversation.py) 同时负责执行与投递，先核对机器人、会话、发言人和工作区，再由 `PrivateConversation` 或 `GroupConversation` 处理命令和模型请求。
3. 调用模型时，宿主绑定本轮权限和笔记存储。群聊通过已校验的群身份挂载笔记，缺少挂载时跳过 Memory。工作区键只含群号，不能用来选择群笔记。具体路径见[会话与长期记忆](agent-sessions.md#会话与长期记忆)。
4. 发送前由场景策略复核投递条件。确认送达后才处理回执，退出时释放本轮资源。失败与部分投递的结算见[消息投递边界](message_flow.md)。

## 插件组件归属

插件拥有自己的事件处理、专属业务组件和静态资源。供多个入口使用的执行、存储、媒体、
渲染和投递能力继续放在 `utils`。

| 目录 | 组件 |
|------|------|
| `plugins/agent` | `handlers.py` 编排 QQ 事件；`message_normalizer.py` 展开消息段和转发；`reply_context.py` 处理引用；`chat_context.py` 分配上下文媒体预算；`gateway.py` 判断是否回复；`attachments.py` 暂存入站文件；`adapters/` 提供 QQ 平台适配器 |
| `plugins/clockwork` | 定时任务实现、任务命令和执行历史；`daily_news` 只注册任务，处理器指向 `plugins.news.scheduler` |
| `plugins/dashboard` | FastAPI Dashboard API（auth/status/tasks/messages/settings）与 `/dashboard` 静态前端 |
| `plugins/news` | 主 Agent 日报的证据校验、`news.db` 归档、`templates/daily_news.*` 渲染和逐目标投递 |
| `plugins/playground` | `/paint`、`/video` 命令和戳一戳响应，直接调用共享图片/视频服务 |
| `plugins/toolbox` | `settings.py` 管理模型展示和群唤醒词；`update.py` 管理更新、重启与启动通知；`menu.py` 缓存 VE 参数菜单的 A2UI 截图。配置与任务指令通过 `utils/command_cards.py` 发送列表和详情 |
| `plugins/wolfx` | Wolfx CENC 地震预警 WebSocket 客户端、事件去重、渲染与推送 |
| `utils` | Agent 执行引擎、DB、模型路由、媒体服务、消息提取、渲染和发送 |

`agent`、`toolbox` 和 `news` 的包入口只在 NoneBot 插件加载上下文中注册命令和生命周期钩子。
普通导入 `plugins.agent.chat_context` 等组件不会注册 QQ 事件；NoneBot 应通过插件加载器加载
包入口，测试事件逻辑时则显式引用对应 handler/command 模块。

插件资源路径相对于模块文件解析，切换进程工作目录后仍可读取。
部署配置、数据库和运行缓存沿用现有位置；数据库结构及任务处理函数的持久化路径保持不变。

## 请求生命周期

QQ、用户定时任务和日报使用 `HyperBotRuntime.run(AgentRuntimeRequest)`。
`ChatEngine.chat_agent()` 保留为兼容入口，执行同样的生命周期管理。

1. 入口构造请求、可信用户/群身份及投递目标。
2. `plugins/agent/chat_context.py` 分配当前消息、引用和历史的媒体预算。
3. `utils/agents/execution.py` 从构建模型开始管理整轮执行，应用总超时和 workspace 锁。
4. `cognitive.py` 准备本轮模型、消息和权限。`pydantic_runtime.py` 通过 `Agent.run` 执行，按需启用技能、文件系统、记忆、规划、MCP 和只读文档子代理。
5. 入口使用 `utils/delivery.py` 的投递结果决定是否记录已发送回复。

## 群聊并发与共享资源

[GroupChannel](../plugins/agent/group_channel.py) 使用 GroupAgent 已选定的话题编号。继续任务或回答补充问题时，先从群状态查找原任务所属的话题。前台与后台均先取得话题锁，再进入按机器人和群号划分的并发队列。没有具体话题的群管理命令独占该队列。

| 资源 | 并发边界 |
| --- | --- |
| 工作区 | 已绑定身份的 QQ 群轮次使用只读文件工具，可并行读取。同一工作区的定时任务和未绑定群身份的调用独占执行。写入者排到队首后，后来的读者必须等待。 |
| 群长期笔记 | 按笔记目录串行读取、检索、更新、删除及解散清理。写入时将版本校验、内容替换和操作回执放在同一临界区。版本过期时存储层拒绝写入，Harness 会重读最新内容并重新应用变更。连续冲突时交给模型重试。 |
| 群话题和公开记忆 | SQLite 事务更新群状态。进程内首次并发建连时，单独串行设置 WAL，避免多个连接同时切换日志模式。 |
| 群回复 | 模型执行结束后再取投递锁，将权限复核、工件、正文与群话题回执一起处理。QQ 持久轮次按触发消息单独结算。 |

[运行时队列](../utils/agents/runtime.py) 按事件循环和资源键管理等待者。正常返回、异常、超时和取消都会释放名额，最后一位使用者退出后移除队列。私聊仍在投递锁内取得独占工作区。

## 结果和错误

`AgentResult` 保留兼容的 `response`、`uni_messages`、`should_reply` 和 `total_time` 字段，
包含 `status`、`run_id`、`usage`，失败时附加 `error` / `error_code`。调用预算、统计范围与工具异常规则见 [Agent 执行控制](agent-execution-controls.md)。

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

托管调用通过 FastMCP 的会话接口接收表单和任务句柄。Atlas 在当前任务的租约内保存续接状态，通过 Harness 原生提问、审批和 Pydantic AI 的延后工具结果恢复模型流程。远端任务用 `ToolTask` 查询和取消，在 `input_required` 时核对原问题再提交 `tasks/update`。详见 [MCP 补答与远端任务](atlas.md#mcp-补答与远端任务)。

发现日志包含服务名、工具数量或错误类型／HTTP 状态，不输出远端异常中的 URL 和凭据。
MCP 接入统一为 Streamable HTTP：每项必须提供 HTTP(S) `url`，`transport` 默认 `http`，
也接受 `streamable_http`；不再接受旧的 stdio/SSE 接入或 `command`、`args`、`env` 字段。
`startup_timeout_seconds` 可为单个服务设置 5–300 秒发现超时；字符串 `headers` 用于认证头。
`mcp.json` 配置修改仍需重启。

ChatEngine 构造函数不再构建模型或子代理。首次执行才初始化；EnvConfig 成功 reload 后
递增 REVISION，使下次执行重建依赖模型配置的组件。
本轮先判断浏览器操作意图，再按权限选择工具和模型能力，构造独立的 Pydantic AI Agent。
已构建的模型不会在运行中替换；工具在后续调用时读取的配置可以更新。
现存 EnvConfig import 读取行为保留为旧模块的兼容桥；新组件应从运行入口初始化资源，
不可添加模块级网络访问或客户端连接。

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
