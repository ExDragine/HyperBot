# Agent 执行控制

## 调用预算

在 `env.toml` 的 `[limits]` 中配置，均为大于等于 1 的整数：

| 字段 | 默认值 | 计数范围 |
| --- | --- | --- |
| `agent_model_call_limit` | 20 | 主代理单次运行的模型请求预算 |
| `agent_tool_call_limit` | 40 | 主代理单次运行的工具调用，包含子代理委托 |

Exa 和 Tavily 搜索与网页读取消耗主代理工具预算。文档子代理每次委托有独立的 6 轮模型和 8 次工具预算。模型请求重试会记入用量。服务端原生工具不占本地工具次数。单次模型请求和整轮任务分别受超时配置约束。

Pydantic AI 主代理、文档子代理和使用工具的辅助模型复用 Harness 的 `DetectLoops`。在最近 10 次调用中，工具名和参数都相同的调用达到 5 次，检测器会阻止下一次模型请求。如果同一批就出现 5 次相同调用，整批会在工具执行前停止。仅返回内容相同或工具名相同、参数不同不会触发此限制。主代理返回 `repeated_tool_calls`，已经完成的操作不会撤销。

主代理预算耗尽时停止继续执行，返回 `status="failed"`、`error_code="budget_exceeded"` 和明确中文提示，不重新运行整个任务。此前已完成的外部操作不会回滚。

## 用量统计

`AgentResult.usage` 包含：

- `model_calls`、`model_errors`：两个运行时的模型调用及失败次数。
- `input_tokens`、`output_tokens`、`total_tokens`。
- `cache_read_tokens`、`reasoning_tokens`：分别是输入和输出 token 的明细，不应再次加到总 token。
- `usage_reported_calls`、`usage_missing_calls`：有/无供应商用量回报的调用数。
- `tool_calls`、`tool_errors`：包含工具执行钩子或回调记录的子代理调用，与主代理工具预算分别计数。
- `models`：按模型及组件（如 `main`、`document`、`assistant`、`decision`）分项统计。

统计作用域是 `managed_agent_turn`，跨并发会话隔离，覆盖该轮内的模型子调用、请求钩子或中间件触发的重试，以及摘要调用。成功、失败、超时均返回已有用量；取消继续传播 `CancelledError`，同时保留截至取消时的统计。

统计范围排除进入该轮之前的独立网关判断和独立图片/视频 SDK 费用。SDK 内部的 HTTP 重试不单独计为一次模型调用。供应商未返回的 token 不估算为已知用量，也不据此估算账单金额。

Dashboard 总览显示累计数据，认证后的 `GET /api/dashboard/status/usage` 返回累计值和最近 100 轮明细。统计保存在当前进程内，重启清零；日志亦按 `run_id` 记录每轮用量。明细不存聊天正文、工具参数、QQ 身份或异常原始响应。

### 上下文分项

总览中的“最近一次任务的上下文用量”按调用开始顺序展示，数据来自 `agent_usage.last_calls`。最近 100 轮明细在每轮的 `usage.calls` 中提供同样的记录。每次调用的 `estimated` 包含系统提示（含技能目录与 SOUL）、工具声明、QQ 持久历史、技能正文、当前输入、工具结果及当轮助手消息。部分适配器不会在回调中提供工具声明，分项只能估算可见部分。输入与缓存取供应商回报，缺失值显示横线，分项不会加进账单统计。

QQ 在没有原生工具检索的路由上，先公开消息、聊天检索和通用工具。读取对应技能后才公开群操作、文件管理、账号、媒体生成或任务工具，权限仍在执行时校验。原生工具检索和定时任务继续使用各自的绑定策略。复杂排版由模型按需读取 rich-markdown 或 qq-a2ui，显式固定技能仍可用。

### 上下文与文件处理

普通会话将标准技能路径合并为一条读取规则，保留每个技能的描述、工具限制和非标准路径。固定某个技能仍可读取其他技能。只有禁用本地工具且仅固定 `daily-news` 的日报任务，才从 `/skills/daily-news` 单独加载目录。目录筛选不替代文件权限校验。

主代理和文档代理在不确定大小写时可用 `grep(ignore_case=true)`。长文件建议从命中位置附近读取 120 行，再按需分页。简单查询由主代理处理，大型文档分段分析或多文件对比才建议委派。这些是模型指引，工具参数和委派次数仍受原有权限与预算约束。

QQ 群聊每轮创建单独的内存存储。工具返回的内联媒体由 Deep Agents 卸载到 `/.qq-turn/blobs/`，模型调用前按需恢复。下一轮使用新的存储，无法通过同一路径读取上轮媒体。该机制不负责删除原始消息、附件或持久化记录，也不保证降低进程内存占用。

自动摘要沿用 Deep Agents 的默认策略。模型和请求约束允许时，摘要调用沿用原提示词前缀，超出预算或复用失败时可回退到独立摘要。缓存是否命中以供应商返回的用量为准。

## 工具错误

- 已确认只读工具：异常转换为脱敏的错误结果，模型可依据已有证据继续；限流时明确停止重复查询和切换搜索后端。
- 写操作或未分类工具：异常结束当前轮次，返回 `tool_execution_uncertain`，提示核实此前操作是否生效；不自动重试或邀请模型重复执行。
- 取消、中断和预算异常保持控制流语义，不转换成普通查询失败。
- Pydantic AI 通过 Pydantic 校验本地工具的业务参数，DeepAgents 沿用 LangChain 的工具校验。工具主动返回的业务提示保持原样。

Milky API 返回 `ActionFailed` 时，工具失败和最终文本/图片/工件发送失败日志会附带
`milky_status`、`milky_retcode` 和 `milky_message`。只提取这些已知字段，不记录原始响应、
`data` 或工具参数；错误信息会移除回显的请求正文、常见凭据、URL、文件路径、邮箱和长数字身份，
压成单行并限制为 512 个字符。原始错误信息不进入模型上下文或用户提示；写工具仍保持停止、不重试的规则。

同一图异常被 v3 的 `subagents`、`tool_calls` 和 `messages` 投影重复抛出时，
进度收集器只记录一条告警，并列出受影响的 `projections`。独立异常分别记录，
收集器日志只保留异常类型，不复制异常正文；收集失败仍不会掩盖主图错误或中断其他投影，取消继续传播。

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
