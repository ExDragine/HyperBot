# Agent 执行控制

[入口策略](../core/runtime/entry_policy.py)按已核验的当轮身份选择工具、只读范围、工作区、记忆、预算及续答能力。执行层仍由 Pydantic AI 负责模型请求、重试和工具分派。QQ 账号、群权限复核及确认送达后的处理见[通讯与会话编排](agent-boundaries.md)。

## 调用预算

在 `env.toml` 的 `[limits]` 中配置。请求数和工具数至少为 1，尝试次数允许设为 0。

| 字段 | 默认值 | 计数范围 |
| --- | --- | --- |
| `agent_model_call_limit` | 20 | 主代理单次运行的模型请求预算 |
| `agent_model_attempt_limit` | 0 | 供应商调用尝试总上限，包含重试。0 时沿用本轮请求上限，前台 QQ 另加对应的重试预留 |
| `private_model_retry_reserve` | 4 | 前台私聊额外尝试次数，显式设置尝试上限时忽略 |
| `group_model_retry_reserve` | 4 | 前台群聊额外尝试次数，显式设置尝试上限时忽略 |
| `qq_weekly_usd_limit` | 1.00 | 每个 QQ 号跨私聊和群聊共享的每周模型费用（美元），0 关闭 |
| `agent_tool_call_limit` | 40 | 主代理单次运行的工具调用，包含子代理委托 |

例如，请求上限为 20、尝试上限为 24 时，20 个逻辑请求最多可合计额外尝试 4 次。若提前耗尽任一预算，下一次调用会在发给供应商前停止。常见的模型瞬时错误由 [RetryOnModelErrors](https://pydantic.dev/docs/ai/capabilities/retry-on-model-errors/) 处理，主代理在同一模型上每步最多尝试 3 次。辅助 Agent 单独计算尝试次数，无工具的结构化调用只允许一次逻辑请求。

`UsageLimits` 管理逻辑请求和工具次数。宿主在实际调用模型时另计尝试次数。发送前切换模型不会消耗原模型的尝试额度。失败后重新发送会再占一次额度。一次流式调用的多个片段合计为一次尝试。供应商报告的 Token 用量单独统计。

网络搜索、网页读取和文档委派等本地工具消耗主代理工具额度。每次调用 `delegate_task` 计一次，主代理等待只读文档子代理返回。每次委派独立限制为 6 次模型请求和 8 次文件工具调用。需要用户补充材料时，由主代理按[跨轮任务规则](agent-sessions.md)追问。服务端原生工具不占本地工具次数。

主代理、文档子代理和使用工具的辅助模型复用 Harness 的 `DetectLoops`。已登记的只读查询可以用同一组参数跟踪变化。相同查询连续三次得到相同结果时，模型会收到一次调整方法的提示。此后相同查询再次达到重复结果阈值就停止。其他工具在最近 10 次调用中重复相同参数 5 次，或相同调用连续得到相同结果 3 次，就停止。同一批里出现 5 次相同调用时，整批在执行前停止。已经完成的操作不会撤销。

主代理预算耗尽时停止继续执行，返回 `status="failed"`、`error_code="budget_exceeded"` 和明确中文提示，不重新运行整个任务。此前已完成的外部操作不会回滚。

## QQ 用户周额度

`[limits].qq_weekly_usd_limit` 默认每周 1 美元，0 关闭。以当轮通过身份校验的发言者为准，同一数据库下的全部群聊、私聊和机器人账号共用。同群不同成员独立计量。引用他人的消息不会把用量转给被引用者。未点名但经门控触发的主动回复也计入触发者。

- 北京时间每周一 00:00 切换计数。按模型响应记账时所在的周累计，跨周长任务可以落入两周。重启和修改上限不会清零。设为 0 时不读写周额度，重新开启后仍使用本周已有记录。
- [Harness SpendLimits](https://pydantic.dev/docs/ai/harness/spend/) 累计前台主代理与本地文档子代理的模型费用，保留供应商总 Token 统计，包括实际回报用量的重试。历史上下文重新发给模型会产生新的输入用量。独立 Decision 调用、媒体服务、自动任务和日报不计入。供应商漏报的部分无法补计。
- 在消费私聊待答编号前预查余额，之后每次模型请求都由 Harness 检查。耗尽时返回 `weekly_quota_exceeded`，本地重看问题和取消仍可用。正在执行的请求会完成，最后一次响应或多个并发请求可能超额。已生成的内容按实际用量记账，QQ 投递失败不退还。
- `Budget(window="total")` 的分区包含本周一日期和发言者标识的摘要。[SQLite 存储](../core/infrastructure/spend.py) 复用应用数据库，将计数与响应去重标记在同一事务中写入 `qq_spend`、`qq_spend_receipt`。无聊天正文。最后写入 8 天后过期，由后续写入清理。

### 费用估算

优先采用 SDK 识别的供应商费用，再查 `[limits].model_rates` 的域名与模型名组合、DeepSeek 官方分时价格和框架价格库。按响应模型名匹配，第三方网关建议显式配置。下例单价仅用于演示，单位为美元/百万 Token。

```toml
[limits]
qq_weekly_usd_limit = 1.00

[limits.model_rates."gateway.example.com/my-model"]
input = 0.30
cache_read = 0.006
output = 1.20
```

普通输入从标准化输入扣除缓存读取与写入。可选 `cache_write` 默认按普通输入定价，`cache_write_1h` 默认沿用写入单价。推理已包含在输出。自定义价格适用于文本，额外服务费以供应商账单为准。开启美元上限时，未回报完整用量或缺少价格会停止当轮并记录异常，管理员应核对模型映射和回报字段。

[DeepSeek 官方价](https://api-docs.deepseek.com/quick_start/pricing/)按服务端时间估算，缺失时按请求或响应时间。北京时间工作日周一至周五 09:00–12:00、14:00–18:00 为高峰，周末与中国公共假期全天半价。单价和节假日表随代码与依赖更新。升级沿用本周已累计的美元金额，不回算历史缓存折扣。用量统计记录进程内已计价调用及遗漏次数，统计范围包括后台任务，不能作为某个 QQ 号的周账单。

### 余量提醒

私聊和明确点名机器人的群聊（如 @ 机器人或使用群唤醒词）才发送额度提醒。未点名的群聊主动回复不发低额度提醒，遇到 `weekly_quota_exceeded` 时按静默轮次结算，不发送消息，也不写入助手历史。

正常回复送达后，若本周余量大于 0 且不超过 10%，机器人会单独提醒一次，例如「这周还剩 8% 的聊天额度，周一零点恢复。」直接耗尽时跳过低额度提醒，下次私聊或点名请求因额度耗尽被拒绝时提示「这周的聊天额度用完啦，周一零点恢复。」

Harness 通过 `Budget(warn_at=0.9)` 和 `SpendRecordedEvent` 标记已用至少 90% 的轮次。送达后重新核对本周余量，利用 `qq_spend_receipt` 的唯一键按 QQ 号与周次去重。私聊、群聊和多个机器人共享标记，重启后仍有效，北京时间周一 00:00 随额度切换到新分区。平台明确拒收时允许后续符合条件的轮次再次提醒，投递结果不明时保留标记。提醒独立于对话正文，不写入助手历史。

### 查询本人余量

在私聊或群聊发送 `/额度`、`/周额度` 或 `/quota`。命令通过 [QuotaAccount](../core/contracts/quota.py) 查询发言者的本周余额，不调用模型，额度耗尽后仍可使用。群聊中的结果对群成员可见。[周额度实现](../core/infrastructure/weekly_budget.py)与模型调用共用 [SpendLimits](https://pydantic.dev/docs/ai/harness/spend/) 的账本。

```text
本周聊天额度剩余 75%
■■■■■■■■□□
私聊和群聊共享，每周一北京时间 00:00 重置。
```

进度条共 10 格，每格约占 10%。实心格表示剩余，空心格表示已用。超额按 0% 显示，关闭限额时只提示不限额，不读取计量记录。

也可以在私聊或点名群聊中问「我本周还剩多少额度？」。只读工具 `get_weekly_quota` 无需参数，使用当前 QQ 会话的发言者身份。返回的是查询时的余量，经过模型的对话仍按实际用量计费。

## 原生执行控制

主代理与文档子代理共享压缩、注入防御、循环检测、剩余预算提示、工具输出限制和收尾策略。每次运行单独创建能力实例。输入窗口已知时达到 80% 触发滑动压缩，否则使用 48,000 token 阈值，保留最近 12 条消息及压缩回执。宿主在 SDK 压缩后按实际保留内容处理媒体、QQ 历史与用量估算，原生模型响应保留供应商签名和工具身份。

QQ、自动任务和日报把已有的执行期限传给主代理。进入 `Agent.run` 前按最早的有效截止时间计算剩余秒数，计入工作区排队及初始化耗时。文档子代理继承父运行的期限。`WrapUpAtLimits` 结合已观测的最长步骤和最慢响应，预计时间只够收尾时，当前请求只能生成最终答复。首次慢请求和突发阻塞仍可能触发硬超时。投递共用原有外层时限，收尾不会延长它。

前台 QQ 的 `WorkLog` 在输出截断前记录完整工具结果。模型可用 `search_work_log` 和 `read_work_log` 搜索、分段读取。每轮单独使用内存存储，不跨群聊话题共用。`ToolOutputLimits` 只启用 `Truncate`，没有溢出文件句柄，因此按原生工具类型隐藏 `read_tool_result` 和 `grep_tool_result`。禁用本地工具时，能力不得额外公开工具。组件取舍及回放方式见[选型与离线评测](harness-components.md)。

`agent_tool_budgets` 按工具名限制每次运行的逻辑调用。超限时 Harness 返回拒绝回执，模型仍可改用其他工具或收尾。工具内部的只读重试同时受总额度约束。最终请求禁止继续调工具。供应商若仍返回调用，宿主将其拦截。敏感写入结果不明时停止，不能交给模型自动重试。

[WrapUpAtLimits](https://pydantic.dev/docs/ai/harness/wrap-up-at-limits/) 在逻辑请求或时间预算即将耗尽时提供中文收尾提示。宿主通过 `wrapped_up_by` 检查本次请求的标记。若实际尝试次数先到上限，或任务只能恢复总结，宿主在缺少标记时补充同一条提示。收尾请求会先移除本地和托管工具。供应商仍返回工具调用时，SDK 先记录已报告的用量，随后在投影消息和执行工具前终止。周额度由 `SpendLimits` 统一结算，宿主不会另外扣一遍。

前台私聊和群聊都使用 `Planning`，可以委派只读文档分析。两者均按上海时区提供当前日期和小时，保留消息原始时间。群聊的主代理及文档子代理均为只读文件访问。计划不写入群笔记，只有[经过校验的追问续答](agent-sessions.md#qq-续答与恢复)会继承原任务计划。自动任务和仅总结的恢复没有计划工具。文档子代理无法调用主代理的平台、媒体、联网或记忆工具。

## 私聊执行

每条触发都有独立的调用额度。单独等待准入和投递锁的时间由 `private_queue_timeout_seconds` 控制，0 表示沿用 `agent_job_timeout_seconds` 的时长。取得锁后重新计算执行期限，覆盖生成和投递。可用日志中的 `phase=queue`、`phase=execution` 或 `phase=delivery` 区分超时位置。

前台私聊主模型在同一步内向同一模型发起请求时，共用 `agent_llm_timeout_seconds` 指定的期限（默认 900 秒）。SDK 的 `request_timeout` 包括重试退避和暂停后的续传。模型已设置更短期限时采用较短值。到期后取消请求，仍向上层返回 `ModelTimeoutError`。整轮执行期限始终有效。

私聊使用 Harness 的计划、分级压缩和用量限制。最后一次模型请求用于收尾。普通回复由 QQ 投递层发送。模型供应商的内容策略随路由而异，宿主没有额外的文本分类或清洗环节。敏感操作在执行前接受 `ToolCallJudge` 判断，结果不确定时阻止该操作。平台工具仍需核对真实账号和权限。

## QQ 工具与自动任务

QQ 工具按会话绑定的机器人账号查找连接。未绑定账号或账号离线时拒绝平台操作。群管权限复核与写操作使用同一个连接。本地工具先校验业务参数和填充默认值，敏感操作通过安全判断后才能执行。MCP 工具沿用服务端参数契约。新建自动任务会保存机器人账号，旧的未绑定任务必须由目标机器人重新创建后才能投递。

Clockwork 每次执行用户自动任务都按发起人、目标和机器人账号重新绑定权限。群任务、私聊任务和关闭最终投递的任务均使用同一组受限能力。仅允许联网、领域技能和媒体生成，禁止即时发送、QQ 历史检索、平台写入、聊天记忆、工作区文件工具、文档委派和 MCP。身份缺失或继承了前台的完整权限时，运行时拒绝启动自动任务。本人私聊的最终投递仍须通过账号、访问名单和凭证检查。

调度器负责按投递模式发送工件和最终正文，并保留原有的防重复投递记录。日报使用独立的 `daily-news` 入口。

## 用量统计

`AgentResult.usage` 包含：

- `model_calls` 统计进入模型适配器的尝试总数，等于 `model_requests`（首次尝试）与 `model_retries`（同一步骤的后续尝试）之和。`model_errors` 记录失败次数。
- `input_tokens`、`output_tokens`、`total_tokens`。
- `uncached_input_tokens`、`cache_read_tokens`、`cache_write_tokens` 分别为普通输入、缓存读取和写入，三者已包含在输入中。`reasoning_tokens` 已计入输出。
- `estimated_usd_nano` 为已计价费用，除以 10 亿得到美元。每次调用展示值四舍五入至十亿分之一美元，额度账本独立使用十进制金额。`unpriced_calls` 表示回报用量但无法确定价格的次数。
- `usage_reported_calls` 和 `usage_missing_calls` 分别统计有、无供应商用量回报的尝试。原生 `RequestUsage.unmeasured_requests` 标记的缺报与明确上报 0 token 分开统计。
- `tool_calls`、`tool_errors`：包含执行钩子记录的子代理调用，与主代理工具预算分别计数。
- `models`：按模型及组件（如 `main`、`document`、`assistant`、`decision`）分项统计。
- `harness_events` 记录上下文、压缩和缓存等事件。原生收尾产生结果时，`wrap_up` 只记录触发原因，如 `timeout`、`request_limit` 或 `tool_calls_limit`。该事件不代表 QQ 已送达。

统计作用域是 `managed_agent_turn`，跨并发会话隔离，覆盖该轮内的模型子调用、请求重试和文档代理调用。成功、失败、超时均返回已有用量；取消继续传播 `CancelledError`，同时保留截至取消时的统计。

统计范围排除进入该轮之前的独立网关判断和独立图片/视频 SDK 费用。SDK 内部的 HTTP 重试不单独计为一次模型调用。供应商未返回的 token 不估算为已知用量，也不据此估算账单金额。

Harness 服务保留累计值和最近 100 轮明细，服务重启时清零。持久化的 QQ 周额度记录不受影响。日志按 `run_id` 记录每轮用量。明细不存聊天正文、工具参数、QQ 身份或异常原始响应。

### 上下文分项

总览中的“最近一次任务的上下文用量”按调用开始顺序展示，数据来自 `agent_usage.last_calls`。最近 100 轮明细在每轮的 `usage.calls` 中提供同样的记录。每次调用的 `estimated` 包含系统提示（含技能目录与 SOUL）、工具声明、QQ 持久历史、技能正文、当前输入、工具结果及当轮助手消息。工具声明的估算仅覆盖当前请求中可见的部分。输入与缓存取供应商回报，缺失值显示横线，分项不会加进账单统计。

QQ 工具按当轮权限筛选，技能只在本轮加载。群聊不开放管理写操作、账号敏感操作或 MCP 工具。复杂排版按需读取 rich-markdown 和 qq-a2ui。

### 上下文与文件处理

`ReportContextUsage` 按主模型或文档子代理的模型名选用离线分词器，词表不可用时按字符估算。该读数用于观察压缩前后变化。周额度只采用供应商实际报告的用量。

[压缩策略](../core/runtime/harness_compaction.py)保留原 80% 触发阈值，未知窗口时为 48,000 token。压缩前剥离可撤回的 QQ 前缀，让滑窗保护当轮原始请求。遇到同一份文件的重复文本页，先用 `DeduplicateFileReads` 清除旧回执正文。只有本轮成功读取的路径、文件哈希、起始行、行数、返回内容都相同且调用编号唯一时才合并。超过窗口 60% 目标时再用保留 12 条消息和压缩说明的滑窗。供应商已报告上下文溢出时直接尝试滑窗。普通工具的回执大小限制和前台内存工作日志另行生效。

`ClampOversizedMessages` 单独在发起模型请求前处理过长的普通模型文本，字符上限取 16,000 和半个窗口数值中的较大值，未知窗口按 30,000 字符。保留头尾各 2,000 字符，跳过有原生引用、签名、原始供应商内容或 QQ 历史标记的回复。用户输入、工具实参和已生成的 QQ 投递正文不受此限制。

Harness 的 [Skills](https://pydantic.dev/docs/ai/harness/skills/) 扫描只读的 `/skills` 目录。HyperBot 从同一份清单读取 `metadata.include_tools`，只给技能绑定当前会话获准且尚未直接开放的工具。带工具的技能使用同名的[按需能力](https://pydantic.dev/docs/ai/capabilities/on-demand/)，由 Pydantic AI 管理工具的加载、卸载和压缩后的恢复。

- 主代理可以调用 `load_capability(id="qq-group")`，也可以通过 `read_file` 读取 `/skills/qq-group/SKILL.md`。只有 Harness 发出的成功读取事件才会触发加载。相对路径按工作区解析，读取失败或读取其他目录下的同名文件都不会开放工具。
- 工具从下一次模型请求起可用。同一批调用里提前猜测工具名不会执行。QQ 私聊和群聊续答时通过 `RunContext.unload_capability` 撤销上轮的按需加载。SDK 保留历史声明，应用在[QQ 续答与恢复](agent-sessions.md#qq-续答与恢复)时还会过滤旧的能力指令与工具可用性变更，避免旧版技能指令或工具定义在新一轮重复出现。
- 入口显式固定的技能在首个请求中生效。禁用本地工具的日报任务可以固定加载 `daily-news` 的说明，不会因此获得本地工具或工作区写权限。

主代理和只读文档代理可以用 `search_files(pattern="(?i)hyperbot", path=".")` 忽略大小写查找文本，再用 `read_file` 的 `limit` 参数分段读取。大型文档分析和多文件对比可交给 `document-agent`，它使用独立调用预算，不继承主代理的业务工具。

QQ 的跨轮历史由会话存储按预算选取。当前输入和固定技能在 SDK 对消息做来源标注和特殊标记转义前进入请求。发送时保留供应商支持的行内系统消息、工具定义增量和原生回执。完整文件回执已有技能正文时只发送一份，分段读取或压缩移除回执后保留所需说明。工具返回的媒体按模型能力和预算处理。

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
取消、中断和预算异常向上传播。本地查询按注册对象确认重试资格。MCP 默认只提交一次，只有[显式授权的服务与只读工具](configuration.md#只读-mcp)可以在复核通过后重试。MCP 远端表单请求直接拒绝，不向 QQ 索取补答或授权。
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
