# Agent 执行控制

## 调用预算

在 `env.toml` 的 `[limits]` 中配置。请求数和工具数至少为 1，尝试次数允许设为 0。

| 字段 | 默认值 | 计数范围 |
| --- | --- | --- |
| `agent_model_call_limit` | 20 | 主代理单次运行的模型请求预算 |
| `agent_model_attempt_limit` | 0 | 供应商调用尝试总上限，包含重试。0 时跟随本轮请求上限，前台私聊另加下行的预留次数 |
| `private_model_retry_reserve` | 4 | 仅在尝试上限为 0 时适用。设为 0 可关闭额外预留 |
| `agent_tool_call_limit` | 40 | 主代理单次运行的工具调用，包含子代理委托 |

例如，请求上限为 20、尝试上限为 24 时，20 个逻辑请求最多可合计额外尝试 4 次。若提前耗尽任一预算，下一次调用会在发给供应商前停止。模型瞬时错误由 Pydantic AI 统一重试，主代理单步最多尝试 3 次。辅助 Agent 单独计算尝试次数，无工具的结构化调用只允许一次逻辑请求。

网络搜索与网页读取等本地工具消耗主代理工具额度。`delegate_task`、`answer_task` 等操作各计一次调用。只读文档子代理拥有独立的 6 次模型请求和 8 次工具调用额度，`ask_parent` 计入子代理工具预算。同一轮最多同时运行 4 个子任务。服务端原生工具不占本地工具次数。

主代理、文档子代理和使用工具的辅助模型复用 Harness 的 `DetectLoops`。已登记的只读查询可以用同一组参数跟踪变化。相同查询连续三次得到相同结果时，模型会收到一次调整方法的提示。此后相同查询再次达到重复结果阈值就停止。其他工具在最近 10 次调用中重复相同参数 5 次，或相同调用连续得到相同结果 3 次，就停止。同一批里出现 5 次相同调用时，整批在执行前停止。已经完成的操作不会撤销。

主代理预算耗尽时停止继续执行，返回 `status="failed"`、`error_code="budget_exceeded"` 和明确中文提示，不重新运行整个任务。此前已完成的外部操作不会回滚。

## 原生执行控制

主代理与文档子代理共享压缩、注入防御、循环检测、剩余预算提示、工具输出限制和收尾策略。每次运行单独创建能力实例。输入窗口已知时达到 80% 触发滑动压缩，否则使用 48,000 token 阈值，保留最近 12 条消息及压缩回执。宿主在 SDK 压缩后按实际保留内容处理媒体、QQ 历史与用量估算，原生模型响应保留供应商签名和工具身份。

前台 QQ 的 `WorkLog` 在输出截断前记录完整工具结果。模型可用 `search_work_log` 和 `read_work_log` 搜索、分段读取。每轮单独使用内存存储，不跨群聊话题共用。禁用本地工具时，能力不得额外公开工具。

`agent_tool_budgets` 按工具名限制每次运行的逻辑调用。超限时 Harness 返回拒绝回执，模型仍可改用其他工具或收尾。工具内部的只读重试同时受总额度约束。最终请求禁止继续调工具。供应商若仍返回调用，宿主将其拦截。敏感写入结果不明时停止，不能交给模型自动重试。

## 私聊执行

每条触发都有独立的调用额度。单独等待准入和投递锁的时间由 `private_queue_timeout_seconds` 控制，0 表示沿用 `agent_job_timeout_seconds` 的时长。取得锁后重新计算执行期限，覆盖生成和投递。可用日志中的 `phase=queue`、`phase=execution` 或 `phase=delivery` 区分超时位置。

私聊使用 Harness 的单轮计划、滑动窗口压缩和用量限制。最后一次模型请求用于收尾。普通回复由 QQ 投递层发送。模型供应商的内容策略随路由而异，宿主没有额外的文本分类或清洗环节。敏感操作在执行前接受 `ToolCallJudge` 判断，结果不确定时阻止该操作。平台工具仍需核对真实账号和权限。

## QQ 工具与自动任务

QQ 工具按会话绑定的机器人账号查找连接。未绑定账号或账号离线时拒绝平台操作。群管权限复核与写操作使用同一个连接。本地工具先校验业务参数和填充默认值，敏感操作通过安全判断后才能执行。MCP 工具沿用服务端参数契约。新建自动任务会保存机器人账号，旧的未绑定任务必须由目标机器人重新创建后才能投递。

Clockwork 每次执行用户自动任务都按发起人、目标和机器人账号重新绑定权限。群任务、私聊任务和关闭最终投递的任务均使用同一组受限能力。仅允许联网、领域技能和媒体生成，禁止即时发送、QQ 历史检索、平台写入、聊天记忆、工作区文件工具、文档委派和 MCP。身份缺失或继承了前台的完整权限时，运行时拒绝启动自动任务。本人私聊的最终投递仍须通过账号、访问名单和凭证检查。

调度器负责按投递模式发送工件和最终正文，并保留原有的防重复投递记录。日报使用独立的 `daily-news` 入口。

## 用量统计

`AgentResult.usage` 包含：

- `model_calls` 统计进入模型适配器的尝试总数，等于 `model_requests`（首次尝试）与 `model_retries`（同一步骤的后续尝试）之和。`model_errors` 记录失败次数。
- `input_tokens`、`output_tokens`、`total_tokens`。
- `cache_read_tokens`、`reasoning_tokens`：分别是输入和输出 token 的明细，不应再次加到总 token。
- `usage_reported_calls` 和 `usage_missing_calls` 分别统计有、无供应商用量回报的尝试。原生 `RequestUsage.unmeasured_requests` 标记的缺报与明确上报 0 token 分开统计。
- `tool_calls`、`tool_errors`：包含执行钩子记录的子代理调用，与主代理工具预算分别计数。
- `models`：按模型及组件（如 `main`、`document`、`assistant`、`decision`）分项统计。

统计作用域是 `managed_agent_turn`，跨并发会话隔离，覆盖该轮内的模型子调用、请求重试和文档代理调用。成功、失败、超时均返回已有用量；取消继续传播 `CancelledError`，同时保留截至取消时的统计。

统计范围排除进入该轮之前的独立网关判断和独立图片/视频 SDK 费用。SDK 内部的 HTTP 重试不单独计为一次模型调用。供应商未返回的 token 不估算为已知用量，也不据此估算账单金额。

Dashboard 总览显示累计数据，认证后的 `GET /api/dashboard/status/usage` 返回累计值和最近 100 轮明细。统计保存在当前进程内，重启清零；日志亦按 `run_id` 记录每轮用量。明细不存聊天正文、工具参数、QQ 身份或异常原始响应。

### 上下文分项

总览中的“最近一次任务的上下文用量”按调用开始顺序展示，数据来自 `agent_usage.last_calls`。最近 100 轮明细在每轮的 `usage.calls` 中提供同样的记录。每次调用的 `estimated` 包含系统提示（含技能目录与 SOUL）、工具声明、QQ 持久历史、技能正文、当前输入、工具结果及当轮助手消息。工具声明的估算仅覆盖当前请求中可见的部分。输入与缓存取供应商回报，缺失值显示横线，分项不会加进账单统计。

QQ 工具按当轮权限筛选，技能只在本轮加载。群聊不开放管理写操作、账号敏感操作或 MCP 工具。复杂排版按需读取 rich-markdown 和 qq-a2ui。

### 上下文与文件处理

主代理用 `load_capability(id="qq-group")` 加载技能，也可读取对应的 `SKILL.md`。目录里的 `when_to_use` 提供选用和排除示例。扫描和解析 `include_tools` 使用同一份清单，技能只在当前轮次解锁已获授权的工具。禁用本地工具的日报任务可以固定加载 `daily-news`，不会因此获得工作区写权限。

主代理和只读文档代理可以用 `search_files(pattern="(?i)hyperbot", path=".")` 忽略大小写查找文本，再用 `read_file` 的 `limit` 参数分段读取。大型文档分析和多文件对比可交给 `document-agent`，它使用独立调用预算，不继承主代理的业务工具。

QQ 的跨轮历史由会话存储按预算选取。当前轮保留原生模型响应、工具调用与结果的对应关系。工具返回的媒体在模型请求前按能力和预算处理，下一轮不会继承本轮授权。

主代理和文档子代理可收到已读文件的变更提示。每轮最多跟踪 24 个文件，每次最多检查 2 MiB、报告 6 个变更。私聊写入或编辑文件后记录最后版本，生成答案和发送前复核文件。版本变化或文件不可读会阻止发送过时结果。

本轮 `usage.harness_events` 最多保留最近 128 条上下文水位、压缩原因、缓存异常及技能跳过记录。启用 Logfire 时，可在运行链路查看同类事件。工具定义的估计开销记录在 `hyperbot.estimated_tool_tokens`。请求摘要中缓存读写量显示 `-` 表示该追踪记录没有对应字段。

## 工具错误

| 失败类型 | 处理方式 |
| --- | --- |
| 已登记的只读查询遇到超时、连接中断、HTTP 408 或 5xx | 仅重试工具调用，默认等待 0.5 秒、1 秒，各重试一次。每次尝试占用一次工具预算，并为同批尚未执行的调用保留预算。 |
| HTTP 429 | 仅在服务端给出有效的 `Retry-After` 时重试。等待时间取退避时间与服务端要求的较大值，超过 5 秒或值无效就停止。DeepSeek 搜索遇到 402 或 429 直接停止。 |
| 本地业务工具参数未通过 Pydantic 校验 | 用 `ModelRetry` 让模型最多修正两次。校验失败时不执行函数，提示中只指出已声明的字段。 |
| 明确的业务拒绝、权限错误、配置错误 | 标记失败，向模型提供安全提示。 |
| 写操作或未分类工具抛出异常，执行结果不明 | 结束本轮并返回 `tool_execution_uncertain`，提示核实操作是否生效。禁止自动重放。 |

业务工具用 `ToolFailure("安全提示")` 声明确认失败，捕获的异常通过 `cause` 交给统一策略分类。
带附件的工具把标记放在返回元组的第一项。空结果和普通文本仍视为成功，避免按“失败”等关键词误判。
只读异常由 Harness 的 `ReportToolErrors` 生成脱敏回执，明确拒绝使用 `ToolFailed`。
取消、中断和预算异常向上传播。只读工具注册表和已知的搜索 MCP 工具决定重试范围。MCP 远端表单请求直接拒绝，不向 QQ 索取补答或授权。
托管的 DeepSeek 搜索使用统一重试，独立调用保留原有一次重试，避免两层叠加。
工具次数按函数调用统计，底层 HTTP 客户端内部的连接尝试不另计。

Milky API 返回 `ActionFailed` 时，工具失败和最终文本/图片/工件发送失败日志会附带
`milky_status`、`milky_retcode` 和 `milky_message`。只提取这些已知字段，不记录原始响应、
`data` 或工具参数；错误信息会移除回显的请求正文、常见凭据、URL、文件路径、邮箱和长数字身份，
压成单行并限制为 512 个字符。原始错误信息不进入模型上下文或用户提示；写工具仍保持停止、不重试的规则。

运行时钩子直接上报思考、工具调用和子代理进度。进度上报失败仅记录异常类型，不记录异常正文，也不会掩盖任务结果。外部取消继续向上传播。

## Decision 结构化输出

每个 `[providers.<name>]` 可设置 `structured_output_method`：

| 值 | 行为 |
| --- | --- |
| `auto` | Google 使用 JSON Schema；声明支持原生结构化输出的官方 OpenAI/Anthropic 路由使用 JSON Schema；DeepSeek 路由（`type = "deepseek"` 或官方 Responses/Anthropic 端点）改用 `text_json`，因为思考模式默认开启、只接受 `tool_choice: auto`，且官方模型别名可能没有能力卡片；Anthropic 或声明支持工具调用的其他模型使用 function calling；其余 OpenAI-compatible 路由回退 JSON 模式 |
| `json_schema` | 显式使用供应商 schema 能力，OpenAI 适配器同时设置 `strict=True` |
| `function_calling` | 使用工具参数 schema |
| `json_mode` | 提示词附完整 JSON Schema，并请求供应商的 JSON 模式；返回值由 Pydantic 校验 |
| `text_json` | 提示词附完整 JSON Schema，不注册工具、也不设置 `response_format`，按普通文本解析后由 Pydantic 校验；用于思考模式等拒绝强制 `tool_choice` 的路由 |

调用方显式指定 `method` 的优先级高于 provider 配置。兼容代理不会仅因模型名就自动启用原生 schema；可按实际协议支持显式指定。DeepSeek 自动选择不设置 strict，不切换到 beta endpoint；DeepSeek 路由在 `auto` 下只把 schema 放进提示词，不再强制工具调用，需要强制工具 schema 时显式设置 `structured_output_method = "function_calling"`（思考模式关闭后可用）。

每个 `[providers.<name>]` 还可设置 `decision_extra_body`（默认空表）：其中的键合并进 decision 请求的 `extra_body`，用于传递供应商侧的推理开关等参数，例如 DeepSeek 的 `{"thinking": {"type": "disabled"}}`（思考模式默认开启，effort 默认 `high`）。它只作用于 decision 轻量调用，不进入主 Agent；调用点显式传入的 `extra_body` 覆盖同名键。该字段经 OpenAI-compatible 与 DeepSeek 适配器透传，Messages 路由不接收此参数；关闭思考后如需回到强制工具 schema，可再显式设置 `structured_output_method = "function_calling"`。旧配置中的 `signal_extra_body` 仍可被读取，但新配置应使用 `decision_extra_body`。

在 `pydantic_ai` 运行时，`json_schema`、`function_calling`、`json_mode` 和 `text_json` 分别对应 `NativeOutput`、`ToolOutput`、`PromptedOutput` 和带校验函数的 `TextOutput`。普通辅助任务的 `response_format` 也按供应商配置选择输出方式。显式启用的 OpenAI Decisions 专用接口保持独立。

Decision 对最终结果执行 Pydantic 校验，并核对问题 ID 和答案范围。无工具的判断只允许一次模型请求，解析失败或遭到拒绝后不会换协议重发。
