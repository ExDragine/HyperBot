# Agent 执行控制

## 调用预算

在 `env.toml` 的 `[limits]` 中配置。请求数和工具数至少为 1，尝试次数允许设为 0。

| 字段 | 默认值 | 计数范围 |
| --- | --- | --- |
| [`group_topic_concurrency`](group-agent.md#话题并发) | 4 | 单个机器人在同一群并行处理的话题数，前后台共用，范围 1–16 |
| `agent_model_call_limit` | 20 | 主代理单次运行的模型请求预算 |
| `agent_model_attempt_limit` | 0 | 供应商调用尝试总上限，包含重试。0 时跟随本轮请求上限，前台私聊另加下行的预留次数 |
| `private_model_retry_reserve` | 4 | 仅在尝试上限为 0 时适用。设为 0 可关闭额外预留 |
| `agent_tool_call_limit` | 40 | 主代理单次运行的工具调用，包含子代理委托 |

例如，请求上限为 20、尝试上限为 24 时，20 个逻辑请求最多可合计额外尝试 4 次。若提前耗尽任一预算，下一次调用会在发给供应商前停止。模型瞬时错误由 Pydantic AI 统一重试，主代理单步最多尝试 3 次。辅助 Agent 单独计算尝试次数，无工具的结构化调用只允许一次逻辑请求。子代理以各自的请求额度限制尝试次数。Atlas 仍单独维护持久任务额度，进程内的尝试计数不会再扣一次持久额度。

Exa 和 Tavily 搜索与网页读取消耗主代理工具预算。主代理的 `delegate_task`、`answer_task` 等操作各计一次工具调用。文档子代理每次委派最多请求模型 6 次、使用工具 8 次。分析和复核子代理各自最多请求模型 4 次、使用工具 2 次。子代理的 `ask_parent` 计入自身工具预算。MDS 恢复同一子任务时沿用剩余的模型和工具额度，等待用户补答或重启服务都不会重置额度。同一轮最多同时运行 4 个子任务。模型请求重试会记入用量。服务端原生工具不占本地工具次数。单次模型请求和整轮任务分别受超时配置约束。

主代理、文档子代理和使用工具的辅助模型复用 Harness 的 `DetectLoops`。已登记的只读查询可以用同一组参数跟踪变化。相同查询连续三次得到相同结果时，模型会收到一次调整方法的提示。此后相同查询再次达到重复结果阈值就停止。其他工具在最近 10 次调用中重复相同参数 5 次，或相同调用连续得到相同结果 3 次，就停止。同一批里出现 5 次相同调用时，整批在执行前停止。已经完成的操作不会撤销。

主代理预算耗尽时停止继续执行，返回 `status="failed"`、`error_code="budget_exceeded"` 和明确中文提示，不重新运行整个任务。此前已完成的外部操作不会回滚。

## 私聊长任务

默认前台私聊最多发起 20 个逻辑请求，合计最多尝试 24 次。补答、重启和自动重试沿用 Atlas 本轮剩余的模型请求和工具调用额度。本人在私聊直接发送 [`/atlas 继续 编号`](atlas.md#手动继续与调用额度) 可为受阻或暂停的普通任务开启新一轮额度。任务累计用量和已登记的写操作始终保留。显式设置的正数尝试上限优先。到达最后一次逻辑请求或最后一次尝试时，主模型只接收收尾要求和已有材料，不再获得本地或服务端工具。若模型仍要求调用工具，本轮以 `budget_exceeded` 停止。未完成的计划和未通过的核验仍会阻止投递。

本轮上下文达到模型输入窗口的 80% 时，Harness 以 70% 为压缩目标。窗口未知时分别用 48000 和 42000 token。先合并相同版本的重复文件读取，再清理可重复查询的旧结果，按需要从保留最近 4 对调用和回执收紧到 1 对，最后使用带回执的滑动窗口。

供应商提前报告上下文超限时，优先清理旧读取。如果只有一条可压缩的成功读取，且返回文本超过 4096 个字符，模型只看到带省略标记的首尾各 1024 个字符。SDK 对压缩后的同一步请求重试一次。没有可压缩内容或再次超限时返回 `ContextOverflowError`。压缩不改写 QQ 历史、任务记录或核验材料。

独立核验为提示、结构定义和输出预留 2048 token，Decision 模型目录输入窗口小于 4096 时预留一半。完整核验包默认最多使用 32768 token，未知模型默认使用 8192 token。可用 `private_review_input_tokens` 设置输入上限，已知窗口仍受预留空间约束。实际网关窗口可能小于目录值。核验使用原始任务目标、已收集的证据摘要、引用和完整候选，不会截短正文来获取许可。任务目标仍限 32768 个字符，包含目标地址摘要、正文、引用及附件说明的候选序列化后仍限 65536 字节。

[私聊自动补查](atlas.md#私聊自动补查)共用同一条消息的模型尝试上限、请求和工具额度以及执行期限。日志中的“私聊自动继续”记录触发原因。若再次中断，“私聊投递暂停”中的 `correction` 记录第一次的原因，`code` 和 `reason` 记录最终阶段和异常类别。

按 `run_id` 或 `task_id` 查找本轮错误。主模型成功后仍有独立核验和投递阶段。

| 日志或错误码 | 含义和处理 |
| --- | --- |
| `phase=queue` | 私聊在准入队列或投递锁前超时，尚未执行 |
| `phase=execution`、`phase=delivery` | 执行或投递超过期限。投递已经开始时不再补发提示 |
| `ModelTimeoutError`、`ContextOverflowError` | 主模型请求超时、当前上下文仍然过长 |
| `OBJECTIVE_LIMIT`、`CANDIDATE_LIMIT` | 拆分单次任务，或把长正文改成文件 |
| `INPUT_LIMIT`、`REVIEW_CONTEXT_LIMIT` | 核验包超过本地预算，或核验模型拒绝该长度。缩小范围并核对模型窗口 |
| `REVIEW_TIMEOUT`、`REVIEW_UNAVAILABLE` | 核验阶段超时，或核验服务不可用。检查 Decision 服务延迟和可用性 |

## QQ 工具与自动任务

QQ 工具按会话绑定的机器人账号查找连接。未绑定账号或账号离线时拒绝平台操作。群管权限复核与写操作使用同一个连接。本地工具先校验业务参数、填充默认值，再以相同的参数进行审批、登记和执行。MCP 工具沿用服务端参数契约。新建自动任务会保存机器人账号，旧的未绑定任务必须由目标机器人重新创建后才能投递。

## 用量统计

排查一次 Atlas 任务时，查看 `Atlas.trace()` 的 `harness_usage`。补答和恢复沿用任务编号，按运行累加以下数据。

| 字段 | 口径 |
| --- | --- |
| `model_totals` | 模型调用尝试、输入输出和缓存用量。中断、未返回用量、无法定价分别计入 `interrupted`、`unmeasured`、`unpriced` |
| `model_roles` | 主代理、受管成员、顾问、工作流、路由和工具评审各自的用量。合计已包含在 `model_totals` 中 |
| `known_usd` | 可定价部分的美元小计。优先取返回的费用，否则使用本地价格表估算并累计 `estimated` 次数。存在未定价或中断调用时不能据此推算完整账单 |
| `tool_slots` | 按直接调用、沙盒执行、沙盒读工具和自动重试拆分已消耗的工具额度 |

这些统计沿用主代理和成员各自的限额。一次模型调用指适配层的一次请求，供应商内部的网络重试无法单独统计。用量在运行结束或等待补答时保存，进程意外退出可能丢失尚未保存的部分。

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

QQ 对话在没有原生工具检索的路由上，首轮直接公开媒体、提醒与自动任务、文件和账号工具。群管理和专业技能仍按需加载，权限继续在执行时校验。原生工具检索和定时任务继续使用各自的绑定策略。复杂排版由模型按需读取 rich-markdown 或 qq-a2ui，显式固定技能仍可用。

### 上下文与文件处理

主代理用 `load_capability(id="qq-group")` 加载技能，也可读取对应的 `SKILL.md`。目录里的 `when_to_use` 提供选用和排除示例。扫描和解析 `include_tools` 使用同一份清单，技能只在当前轮次解锁已获授权的工具。禁用本地工具的日报任务可以固定加载 `daily-news`，不会因此获得工作区写权限。

主代理和只读文档代理可以用 `search_files(pattern="(?i)hyperbot", path=".")` 忽略大小写查找文本，再用 `read_file` 的 `limit` 参数分段读取。大型文档分析和多文件对比可交给 `document-agent`，它使用独立调用预算，不继承主代理的业务工具。

QQ 的跨轮历史由会话存储按预算选取。当前轮保留原生模型响应、工具调用与结果的对应关系。工具返回的媒体在模型请求前按能力和预算处理，下一轮不会继承本轮授权。

主代理和文档子代理会收到已读文件的变更提示。每轮最多跟踪 24 个文件，每次最多检查 2 MiB、报告 6 个变更。私聊写入或编辑文件后记录最后版本，生成答案、验收和发送前均复核文件内容。版本不符时需重新读取，无法核实时阻止沿用旧交付许可。这项检查只验证文件版本，不判断文件内容是否正确。

本轮 `usage.harness_events` 最多保留最近 128 条上下文水位、压缩原因、缓存异常及技能跳过记录。启用 Logfire 时，可在运行链路查看同类事件。工具定义的估计开销记录在 `hyperbot.estimated_tool_tokens`。请求摘要中缓存读写量显示 `-` 表示该追踪记录没有对应字段。

## 工具错误

| 失败类型 | 处理方式 |
| --- | --- |
| 已登记的只读查询遇到超时、连接中断、HTTP 408 或 5xx | 仅重试工具调用，默认等待 0.5 秒、1 秒，各重试一次。每次尝试占用一次工具预算，并为同批尚未执行的调用保留预算。 |
| HTTP 429 | 仅在服务端给出有效的 `Retry-After` 时重试。等待时间取退避时间与服务端要求的较大值，超过 5 秒或值无效就停止。DeepSeek 搜索遇到 402 或 429 直接停止。 |
| 本地业务工具参数未通过 Pydantic 校验 | 用 `ModelRetry` 让模型最多修正两次。校验失败时不执行函数，提示中只指出已声明的字段。 |
| 明确的业务拒绝、权限错误、配置错误 | 标记失败，向模型提供安全提示。私聊核验不会为已失败的联网工具再次发起补查。 |
| 写操作或未分类工具抛出异常，执行结果不明 | 结束本轮并返回 `tool_execution_uncertain`，提示核实操作是否生效。禁止自动重放。 |

业务工具用 `ToolFailure("安全提示")` 声明确认失败，捕获的异常通过 `cause` 交给统一策略分类。
带附件的工具把标记放在返回元组的第一项。空结果和普通文本仍视为成功，避免按“失败”等关键词误判。
只读异常由 Harness 的 `ReportToolErrors` 生成脱敏回执，明确拒绝使用 `ToolFailed`。
工作日志只保留每次逻辑调用的最终结果，失败回执不作为研究证据。取消、中断、审批和预算异常继续向上传播。

重试范围由现有只读工具注册表、已知的搜索 MCP 工具和私聊 `fetch_page` 决定。
收到 MCP 任务句柄后，后续请求只查询原任务或向它提交补答。等待输入或执行中的回执不能作为成功证据。失联时保留未确认的写入记录，避免恢复时重复写入。详见 [MCP 补答与远端任务](atlas.md#mcp-补答与远端任务)。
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
