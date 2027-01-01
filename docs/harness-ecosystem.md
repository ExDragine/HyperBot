# Pydantic AI、Harness 与生态组件对照

> 下表是 `0666e10` 时的选型记录。源码链接指向本轮实施后的相关位置。引文、查询工具、日报输出、计划存储、媒体工件和上下文控制的后续接入见[当前组件清单](harness-components.md#本轮置换结果)。

与[主报告](harness-audit.md)和[逐模块清单](harness-module-audit.md)一起阅读。基线 `0666e10`。[锁定的 AI](../uv.lock#L2490) 为 `2.83.0`，[Harness](../uv.lock#L2468) 为 `0.83.0`。核对对象包括对应安装包的公开导出、实际调用路径和相关内部实现。在线文档可能先于或晚于该版本。下表按用途合并同类能力，列出直接适用于 HyperBot 的选择及不能直接替换的原因。

**本轮不需要增加生产依赖。** `复用` 表示继续使用当前能力，`可迁` 表示已有公开接口可以分步替换局部代码，`试点` 需要先核对行为或代价，`暂缓` 表示收益不足以覆盖额外权限、费用或运维负担。试点建议指向新的用途，本轮没有执行试点或修改生产配置。

快速查阅　[模型](#模型输入与输出) · [工具](#工具操作许可和错误) · [执行控制](#限额规划持久化和上下文) · [检索与媒体](#供应商检索媒体和执行环境) · [生态库](#生态库与运维) · [第三方扩展](#第三方扩展值不值得加)

## 模型、输入与输出

| 能力 | 选择 | 接入位置和判断 |
| --- | --- | --- |
| [Agent](https://pydantic.dev/docs/ai/core-concepts/agent/)、[依赖注入](https://pydantic.dev/docs/ai/core-concepts/dependencies/)、[Hooks](https://pydantic.dev/docs/ai/core-concepts/hooks/) | 复用 | [主入口](../core/runtime/pydantic_runtime.py#L514)与[辅助入口](../core/runtime/pydantic_auxiliary.py#L50)共用原生生命周期。`RunContext.deps` 适合传递冻结的 [AgentContext](../core/contracts/agent_context.py#L14)。轮次状态只记录媒体、消息和控制标记。 |
| [消息历史](https://pydantic.dev/docs/ai/core-concepts/message-history/)、[来源和权限](https://pydantic.dev/docs/ai/core-concepts/authority/) | 试点 | 锁定版 `pydantic_ai/messages.py:632–700` 的 `StructuredContent` 同时保留值与渲染文字。先试短小决策输入，对照真实协议。保留 [QQ 信封](../core/contracts/message_envelope.py#L59)的引用、发言者和附件语义。脱敏时重建安全值或退回纯 `TextContent`，只改 `content` 可能仍发送原 `value`。`metadata` 不作授权依据。 |
| [Citations](https://pydantic.dev/docs/ai/core-concepts/citations/) | 可迁 | [投影](../core/runtime/pydantic_messages.py#L147)优先读 `TextPart.citations`，再用原始注解补缺。请求引用的能力、模型返回来源、QQ 脚注和日报可核验证据分别处理。 |
| [NativeOutput、ToolOutput、PromptedOutput、TextOutput](https://pydantic.dev/docs/ai/core-concepts/output/) | 可迁 | [辅助入口](../core/runtime/pydantic_auxiliary.py#L60)已经按协议选输出。把选择函数复用于日报修订。`ToolOutput` 与普通业务工具共享模型的工具机制，要检查工具关闭、收尾及解析投影。 |
| [DecisionModel](https://pydantic.dev/docs/ai/models/decision/) | 试点 | 优先比较[官方单题判断](../core/providers/openai/decisions.py#L62)。保留分题拒答、概率阈值、有效值校验和非官方端点的 [text_json 分支](../core/decision/llm.py#L72)。不让辅助判断得到主对话工具。 |
| `ModelProfile`、`ModelSettings`、[ResolveModelId](https://pydantic.dev/docs/ai/capabilities/resolve-model-id/) | 可迁 | 通用输入能力、模型设置和规范名称可更多用 SDK 类型。[本地目录](../models/catalog.py)继续提供显示名、窗口和产品能力。[路由](../core/providers/llm_factory.py#L253)还受显式协议、端点和开关限制，缺失能力时保守处理。 |
| [SelectModel](https://pydantic.dev/docs/ai/capabilities/select-model/)、[ModelRouter](https://pydantic.dev/docs/ai/harness/model-router/)、`ModelFromCredentials` | 暂缓 | 当前已分主模型、辅助模型、决策、生成和语音路由。逐步选择会影响历史兼容性，路由模型还要外发内容和消耗额度。不要按环境变量存在与否改变显式配置。 |
| [ModelFallback](https://pydantic.dev/docs/ai/capabilities/model-fallback/)、`FallbackModel` | 暂缓 | [托管联网降级](../core/providers/web_search.py)要求保留本轮状态和端点限制。切模型无法替代删除被拒绝的扩展。跨供应商切换还改变数据去向、计价和签名兼容性。 |
| [Thinking](https://pydantic.dev/docs/ai/capabilities/thinking/)、[AdaptiveReasoning](https://pydantic.dev/docs/ai/harness/adaptive-reasoning/) | 试点 | 先比较统一思考设置与现有供应商请求体。保留主辅模型独立配置、留空语义和网关兼容。动态强度会影响成本和结果，先保持显式值。 |
| [ModelInstructions](https://pydantic.dev/docs/ai/capabilities/model-instructions/)、[SystemReminders](https://pydantic.dev/docs/ai/harness/system-reminders/)、[ReinjectSystemPrompt](https://pydantic.dev/docs/ai/capabilities/reinject-system-prompt/) | 试点 | 仅将稳定的模型专属差异移到 `ModelInstructions`。[平台提示](../prompts/qq.md)、当轮授权和技能增量保留。续答时不恢复上轮已过时的时钟、说明或工具。 |
| [Caching](https://pydantic.dev/docs/ai/capabilities/caching/)、[WarnOnCacheBusts](https://pydantic.dev/docs/ai/harness/warn-on-cache-busts/) | 复用监测 | [现有监测](../core/runtime/harness_controls.py#L88)已收集缓存失效事件且不发聊天提醒。可在固定前缀上比较统一缓存设置，保留 [workspace 缓存键](../core/runtime/cognitive.py#L132)、端点差异和账号隔离。 |
| [RaiseContentFilterError](https://pydantic.dev/docs/ai/capabilities/raise-content-filter-error/) | 暂缓 | 已有拒答、静默和错误映射。改变异常类型前先区分正常拒答与部分输出，不自动切路线重试。 |
| [ProcessEventStream](https://pydantic.dev/docs/ai/capabilities/process-event-stream/)、`on_event` | 可迁 | 可把[观测通知](../core/runtime/progress.py)逐项改为监听器。保留失败隔离。QQ 不下发思考、工具进度或子代理发言。当前[流式适配](../core/runtime/pydantic_runtime.py#L418)存在缓冲回放，不能据此承诺首字实时可用。 |

### 哪些自定义生命周期值得继续缩小

- [CombinedCapability](https://pydantic.dev/docs/ai/capabilities/) 可以合并可重复使用的控制项。例如把主代理和只读子代理重复的监测、异常分类与预算按同一工厂生成。没有延迟加载时它主要做分组。不将身份、当轮工具、`_Turn` 对象或可变日志做成跨轮单例，保持 `CapabilityOrdering` 对重试与托管降级的现有顺序。
- [DynamicCapability](https://pydantic.dev/docs/ai/capabilities/on-demand/) 默认每轮解析一次。`per_run_step=True` 仅用于可按需加载的能力，不能拿它在任意一步替换全部安全控制。目前每轮已新建 Agent，若只为分组而加动态工厂，优先保留原来的列表工厂。
- [CapabilityState](https://pydantic.dev/docs/ai/capabilities/custom/) 可试装只在能力内部使用的当轮标记，如重复查询已经提醒过的指纹。锁定版 `pydantic_ai/_capability_state.py:38–78` 作用域为 `run` 或 `activation`，不承担持久会话。工具副本并发写回存在冲突。身份、已送达回执、取消标记和周限额不能移入该状态。现有每轮创建的短闭包无需强行改写。
- `RestateChangedInstructions` 可重述更新过的指令，不能清掉旧授权。续答仍需清洗指令基线和工具变化。`AnnounceCurrentTime` 已承担前台时钟提示。`AnnounceWorkingDirectory`、`RepoContext` 等会引入路径或额外文件内容，QQ 只公开当前已授权的虚拟路径。

## 工具、操作许可和错误

| 能力 | 选择 | 接入位置和判断 |
| --- | --- | --- |
| [Tool、RunContext](https://pydantic.dev/docs/ai/tools-toolsets/tools/)、[参数校验](https://pydantic.dev/docs/ai/tools-toolsets/tools-advanced/) | 可迁 | 先替换无副作用工具的签名注入，逐个迁移 `Tool.args_validator`，避免工具参数泄露身份字段。现有 [ToolSpec 包装](../core/runtime/pydantic_tools.py#L161)还负责重试、可信工件和错误分类。 |
| [FunctionToolset、过滤与包装](https://pydantic.dev/docs/ai/tools-toolsets/toolsets/)、[PrepareTools](https://pydantic.dev/docs/ai/capabilities/prepare-tools/)、`PrepareOutputTools` | 可迁 | 将同一授权快照用于声明和执行。`prepare_tools` 当前会把工具标记为串行并隐藏无数据的读取工具。保留[执行瞬间的可见性和当前群校验](../core/runtime/pydantic_runtime.py#L373)。输出工具须单独核对。 |
| [SetToolMetadata](https://pydantic.dev/docs/ai/capabilities/set-tool-metadata/)、`PrefixTools`、[IncludeToolReturnSchemas](https://pydantic.dev/docs/ai/capabilities/include-tool-return-schemas/) | 试点 | 宿主可以为已验证对象标注分组。改名会影响技能清单、预算、循环检测和旧回执。仅向模型暴露稳定且精简的返回结构，禁止把内部工件、路径授权或原始平台响应并入返回 schema。 |
| `ToolReturn`、`ToolFailed`、`ModelRetry`、[ReportToolErrors](https://pydantic.dev/docs/ai/harness/report-tool-errors/) | 复用 | [现有适配](../core/runtime/pydantic_tools.py#L150)只将指定只读失败转为安全提示。参数可纠正才让模型重选。结果未知的写操作必须终止，不能用捕获所有异常的统一包装。 |
| [UseThreadExecutor](https://pydantic.dev/docs/ai/capabilities/thread-executor/) | 暂缓 | 当前[异步包装内](../core/runtime/pydantic_tools.py#L174)显式调 `anyio.to_thread.run_sync`，SDK 看见的是异步函数。只有真正迁成同步 `Tool` 后自定义执行器才接管该部分。数据库事务仍用自己的线程调度。 |
| [ToolSearch](https://pydantic.dev/docs/ai/capabilities/tool-search/)、[按需能力](https://pydantic.dev/docs/ai/capabilities/on-demand/) | 复用 | [主模型](../core/runtime/pydantic_runtime.py#L573)只在路由允许时显式选择延迟工具。`skip_reply` 单独保留。独立工具可试 `keywords` 和中文别名。属于按需能力的工具仍用 `load_capability`，要先授权再索引。 |
| [Skills](https://pydantic.dev/docs/ai/harness/skills/) 和 `Capability` | 复用 | [技能适配](../core/runtime/harness_skills.py#L97)复用原生发现和加载，用宿主 `include_tools` 绑定已注册对象。`read_files=True` 将新增读取能力，定时任务默认继续关闭。先处理 [旧任务状态提示](../skills/qq-tasks/SKILL.md#L3)。 |
| [MCPToolset](https://pydantic.dev/docs/ai/mcp/overview/)、[MCP](https://pydantic.dev/docs/ai/capabilities/mcp/) | 复用 | [BridgeClient](../core/capabilities/mcp.py#L53)已复用 FastMCP 客户端和 SDK 结果映射。保留配置过滤、冲突检查、拒绝远端追问、禁用服务指令及任务支持判定。纠正普通入口只按名字判断重试资格的问题。 |
| [Guardrails](https://pydantic.dev/docs/ai/harness/guardrails/) | 试点 | `ToolGuardrail` 可集中校验纯参数和结果形状。`InputGuardrail` 发生在进入 Agent 后，无法承担[媒体下载前的门控](../core/adapters/milky/gateway.py#L146)。`OutputGuardrail` 和 `StreamGuardrail` 不能确认 QQ 送达。保留现有内容策略。 |
| [Permissions](https://pydantic.dev/docs/ai/harness/permissions/)、[ToolCallJudge](https://pydantic.dev/docs/ai/harness/tool-call-judge/) | 复用 | [私聊](../core/runtime/harness_controls.py#L222)禁用 Shell，对指定调用额外审查，`conversation_window=1800`、`timeout=12`、不确定时阻止。不可用时受审工具继续拒绝。群聊沿用独立工具范围和 Milky 实时权限复核。 |
| [ApprovalReviewer](https://pydantic.dev/docs/ai/harness/approval-reviewer/)、[DenyUnanswered](https://pydantic.dev/docs/ai/harness/deny-unanswered/) | 暂缓 | 模型同意不能代替真实所有者或管理员授权。无人任务只装配允许的能力，遇未决操作关闭该路径。前台 `AskUser` 必须能跨消息等待本人回答。 |
| [PromptInjectionDefender](https://pydantic.dev/docs/ai/harness/prompt-injection-defender/)、[ArtifactScanner](https://pydantic.dev/docs/ai/harness/artifact-scanning/) | 复用 | [工具结果控制](../core/runtime/harness_controls.py#L213)已阻止高风险结果，[技能和记忆](../core/runtime/entry_policy.py#L169)按场景配置扫描。群笔记另有凭据规则。扫描通过不改变数据来源和权限。 |
| [RepairToolArguments](https://pydantic.dev/docs/ai/harness/repair-tool-arguments/)、[RequireVerification](https://pydantic.dev/docs/ai/harness/require-verification/) | 暂缓 | 不自动猜测修复群号、收件人和写入参数。后者针对代码编辑后的验证命令，不能替代本地文件版本检查、平台回执和撤回核对。 |

## 限额、规划、持久化和上下文

| 能力 | 选择 | 接入位置和判断 |
| --- | --- | --- |
| `UsageLimits`、[RetryOnModelErrors](https://pydantic.dev/docs/ai/capabilities/retry-on-model-errors/)、[超时](https://pydantic.dev/docs/ai/core-concepts/timeouts/) | 复用 | [主入口](../core/runtime/pydantic_runtime.py#L476)模型瞬时错误最多尝试三次，仍服从总体实际尝试上限。保留 [ModelAttempts](../core/runtime/usage.py#L34)、单次私聊模型期限、[队列和执行剩余时间](../core/concurrency.py#L22)。不重试整轮或平台投递。 |
| [ToolBudgets](https://pydantic.dev/docs/ai/harness/tool-budgets/)、[DetectLoops](https://pydantic.dev/docs/ai/harness/detect-loops/) | 复用 | [公共工厂](../core/runtime/harness_profiles.py#L7)通过回调区分重复查询、重复结果与同批重复。维持每个工具和总量的双重限制，工具拒绝也要按约定计数，不把未知远端名当安全读取。 |
| [SpendLimits](https://pydantic.dev/docs/ai/harness/spend/)、`Budget`、`BatchSpendStore` | 复用 | [本地账本](../core/infrastructure/spend.py#L66)承担同库事务、请求去重及低额提醒锁。自然周由 [scope](../core/runtime/harness_controls.py#L129) 分区。原生窗口没有周，默认内存存储无法跨进程重启保留累计值。 |
| [ReportRemainingBudget](https://pydantic.dev/docs/ai/harness/report-remaining-budget/)、[WrapUpAtLimits](https://pydantic.dev/docs/ai/harness/wrap-up-at-limits/)、`WarnNearLimits` | 复用前两项 | 模型端余量提示和收尾与 QQ 用户端十格进度条、低额提示分离。先修复最后一次请求的计量时机。避免为同一阈值再加第二份模型提醒。 |
| [Planning](https://pydantic.dev/docs/ai/harness/planning/)、`SqlitePlanStore` | 试点 | 核对[定时任务的装配条件](../core/runtime/entry_policy.py#L204)。前台普通轮沿用内存计划。仅明确续答可考虑按任务持久化，不能按整个群或发言者共享计划。 |
| [PlanMode](https://pydantic.dev/docs/ai/harness/plan-mode/)、`PlanModeGuard` | 暂缓 | 适合先规划、审批后退出的流程。只过滤内建写入工具无法表达全部平台业务写操作。群聊只读工作区不应因确认计划而变成可写。 |
| [SubAgents](https://pydantic.dev/docs/ai/harness/subagents/)、`SubAgent` | 复用 | [只读文档子代理](../core/runtime/pydantic_runtime.py#L489)不继承业务工具、不追问、不独立恢复，按次隔离状态，使用本轮工作区，结果随主任务保存。保留原生委派向周额度传递用量的机制。 |
| [Peers](https://pydantic.dev/docs/ai/harness/peers/)、[Advisor](https://pydantic.dev/docs/ai/harness/advisor/)、[DynamicWorkflow](https://pydantic.dev/docs/ai/harness/dynamic-workflow/) | 暂缓 | 当前文档角色固定。额外代理增加上下文转发、预算分配、并发和可恢复状态，群聊身份隔离与工作区限制也需要重新实现。 |
| [AskUser](https://pydantic.dev/docs/ai/harness/ask-user/)、[HandleDeferredToolCalls](https://pydantic.dev/docs/ai/capabilities/handle-deferred-tool-calls/) | 复用延迟结果 | [QQ 续答](../core/runtime/qq_tasks.py#L280)使用 `AskUser(answerer=None)` 把问题交还宿主。只有下一条核验通过的消息可以提交答案。暂不挂会在当前运行内自动处理延迟调用的处理器。 |
| [StepPersistence](https://pydantic.dev/docs/ai/harness/step-persistence/)、[ConversationStore](https://pydantic.dev/docs/ai/harness/conversation-store/)、[MediaStore](https://pydantic.dev/docs/ai/harness/media/) | 复用 | 当前已分开记录步骤、问题与大媒体。`inspect_recovery` 适合离线诊断，线上保留先判断未知副作用的最小读取路径。跨轮恢复只总结。 |
| [WorkLog](https://pydantic.dev/docs/ai/harness/work-log/)、[ToolOutputLimits](https://pydantic.dev/docs/ai/harness/tool-output-limits/) | 复用 | [前台每轮](../core/runtime/harness_controls.py#L215)独立内存日志以检索完整回执，禁用模型正文记录。`Truncate` 没有可供读取的溢出句柄，继续隐藏相应工具。改 `Spill` 需要新增存储、授权与清理。 |
| [FileSystem](https://pydantic.dev/docs/ai/harness/filesystem/)、[自定义 Workspace](https://pydantic.dev/docs/ai/core-concepts/workspace-custom/)、[ReportStaleFiles](https://pydantic.dev/docs/ai/harness/report-stale-files/) | 复用 | [HarnessWorkspace](../core/runtime/harness_workspace.py#L89)提供虚拟路径、挂载和访问边界。`LocalWorkspace` 不能原样表达全部规则。变更通知继续配合[发送前版本核对](../core/runtime/harness_controls.py#L258)。 |
| [Memory](https://pydantic.dev/docs/ai/harness/memory/)、[ConversationSearch](https://pydantic.dev/docs/ai/harness/conversation-search/) | 复用记忆，试点搜索 | 需要统一检索工具时接入 `SearchableHistorySource` 并复用按 QQ 身份过滤的原消息库。不要向模型开放原始步骤库检索、跨群搜索或群成员私聊笔记。 |
| [时间](https://pydantic.dev/docs/ai/harness/announce-current-time/)、[LabelCrossModelHistory](https://pydantic.dev/docs/ai/harness/label-cross-model-history/) | 复用 | [当前小时提示](../core/runtime/harness_controls.py#L99)不改变原消息的时间戳。模型切换提醒仅用于续答和恢复，避免复用旧授权与旧指令。 |
| [ProcessHistory](https://pydantic.dev/docs/ai/capabilities/process-history/)、[Compaction 策略](https://pydantic.dev/docs/ai/harness/compaction/) | 试点 | `ReportContextUsage` 引入本地分词对照。`DeduplicateFileReads` 先限不可变资料和相同页段，`TieredCompaction` 保留滑窗后备。不能把准备钩子当作压缩后的实际输入。 |
| [NativeCompaction](https://pydantic.dev/docs/ai/capabilities/compaction/)、`SummarizingCompaction`、`RelevanceCompaction`、`InContextCompaction` | 暂缓 | 分别核对供应商支持、额外模型调用或上下文变换、签名与媒体保留、恢复后工具配对及周额度。当前滑窗成本和行为更容易核对。 |
| [Timers](https://pydantic.dev/docs/ai/harness/timers/)、[BackgroundTools](https://pydantic.dev/docs/ai/harness/background-tools/)、`RunningCalls` | 暂缓 | 不重建独立后台文档任务。运行内计时和工具生命周期无法替代 Clockwork 的持久排期、所有权、目标重验与逐次结算。 |

### 容易混淆的几种压缩方式

- `ClampOversizedMessages` 只对超过设定大小的模型回复部件保留头尾。在 `before_model_request` 独立触发，不能作为 `TieredCompaction` 的一级。它还会更新运行历史，默认能改写历史中的工具参数。若确有单条异常长输出问题，先试 `clamp_tool_call_args=False`，并核对引用偏移、供应商原始块和快照一致性。它不会处理用户上传的长文档。见锁定版 `compaction/_clamp_oversized_messages.py:42–111,191–231`。
- `ClearToolResults` 可在保留调用配对的前提下移除旧结果，按工具白名单小范围试用。若 `placeholder` 为函数，元数据既非 `None` 也非字典的结果会跳过，项目的 `LocalResult` 即属此类。不能只看长度推算实际节省。见 `compaction/_clear_tool_results.py:44–103`。
- `FallbackCompaction` 选择第一个奏效的策略。`TieredCompaction` 会按目标继续执行下一层，适合先去重再滑窗。`PruneToolResults` 让模型选择裁掉的结果，`ResetCompaction` 依赖同一份 `WorkLog`。QQ 每轮重建日志，恢复也不开放工具，暂不采用依赖旧日志才能找回证据的方案。参见[压缩策略](https://pydantic.dev/docs/ai/harness/compaction/)。

## 供应商、检索、媒体和执行环境

| 能力 | 选择 | 接入位置和判断 |
| --- | --- | --- |
| [原生工具](https://pydantic.dev/docs/ai/tools-toolsets/native-tools/)、`NativeOrLocalTool`、[WebSearch](https://pydantic.dev/docs/ai/capabilities/web-search/)、[WebFetch](https://pydantic.dev/docs/ai/capabilities/web-fetch/) | 可迁声明 | 直接生成 SDK 工具对象，保留[按协议选择与提示](../core/runtime/cognitive.py#L244)。模型资料支持某项能力与当前网关接受这一扩展是两件事。后者仍需本轮失败降级、预算和错误映射。 |
| [DeepSeek](https://pydantic.dev/docs/ai/models/deepseek/) | 复用 | [三协议路由](../core/providers/deepseek/chat.py#L59)保留官方端点与模型条件。Chat 和 Responses 已使用对应模型，Messages 的带签名搜索块和配对保留单独适配。独立查询、余额和 OCR 不随模型选型移除。 |
| [ExaSearch](https://pydantic.dev/docs/ai/harness/exa-search/)、`FirecrawlSearch`、`YouSearch`、`KeenableSearch`、`XSearch` | 暂缓 | 仅在允许另一个数据源时考虑。日报需要日期、来源 ID、原始摘要和精确引文，不能把供应商搜索文本直接当作已验证证据。新增服务还需要凭据和费用策略。 |
| [Researcher](https://pydantic.dev/docs/ai/harness/researcher/) | 暂缓 | 组合联网、委派、文件溢出等能力，超出当前日报研究的授权面。保留 [NewsEditor](../core/application/news/editor.py#L135) 的窄入口与确定性来源校验。 |
| [Transcriber](https://pydantic.dev/docs/ai/guides/transcription/)、[Realtime](https://pydantic.dev/docs/ai/realtime/overview/) | 试点转写 | 先比较[非流式转写](../core/providers/openai/audio.py#L79)。QQ 语音按文件处理，实时语音会话涉及传输、打断与历史管理，不必因此替换现有单次合成。 |
| [ImageGenerator](https://pydantic.dev/docs/ai/guides/image-generation/)、[ImageGeneration](https://pydantic.dev/docs/ai/capabilities/image-generation/) | 试点 | 区分独立生成 API 与聊天内托管工具。[托管图像](../core/providers/openai/hosted_tools.py#L73)和[绘图服务](../core/infrastructure/media/paint_service.py)共享限制。先确定写请求次数，再比较图像参数和输出。视频继续沿用专门的创建、轮询、下载逻辑。 |
| `BinaryContent`、[ConvertFiles](https://pydantic.dev/docs/ai/harness/convert-files/)、[FileUnderstanding](https://pydantic.dev/docs/ai/capabilities/file-understanding/) | 可迁输入，暂缓自动转换 | 已经过滤的字节优先转原生类型。转换图像要加可选依赖，自动描述可能另发模型请求。仍保留媒体来源和模型预算、SILK 隔离解码、OCR 可信标记和原件路径。 |
| [Embedder](https://pydantic.dev/docs/ai/guides/embeddings/)、[BatchModelRequests](https://pydantic.dev/docs/ai/core-concepts/batch/) | 暂缓 | [运维脚本](../core/providers/openai/platform.py#L67)面向特定供应商文件和批次对象。批量提交适合非即时任务，聊天投递和有明确版次的日报仍有本地期限。 |
| [ToolBridge](https://pydantic.dev/docs/ai/harness/tool-bridge/)、[CodeMode](https://pydantic.dev/docs/ai/harness/code-mode/)、`IPythonCodeMode` | 暂缓 | 工具桥会改变模型可见的调用名称及参数结构，须重新审查按名预算、只读判定与权限。动态执行代码还需额外隔离。现有按需技能和 `ToolSearch` 已能缩减首轮可见集合。 |
| [PlaywrightBrowser](https://pydantic.dev/docs/ai/harness/playwright/)、[BrowserUse](https://pydantic.dev/docs/ai/harness/browser-use/)、`CDPBrowser`、`ComputerUse` | 暂缓 | 继续由 [capture](../core/runtime/capture.py#L51) 对明确请求开放截图或录屏，由[受控服务](../core/infrastructure/browser_capture.py)执行。雷达等固定页面抓取和离线模板渲染只需要浏览器进程复用。 |
| [SmartSearch](https://pydantic.dev/docs/ai/harness/smart-search/)、[RepoContext](https://pydantic.dev/docs/ai/harness/repo-context/)、`Coder`、本地与远端沙箱 | 暂缓 | 按代码行为检索、自动读取仓库说明、Shell 与远端执行会扩大文件和命令范围。不能把用户上传的目录自动当成受信任的仓库说明来源。 |
| [CapabilityCreation](https://pydantic.dev/docs/ai/harness/capability-creation/)、[DynamicOutput](https://pydantic.dev/docs/ai/harness/dynamic-output/)、[外部服务集成](https://pydantic.dev/docs/ai/harness/integrations/) | 暂缓 | 模型自行创建能力或持久化输出契约与受审核的技能清单、生成的渲染类型不匹配。当前也没有为 QQ 用户绑定第三方企业账号和授权范围的要求。 |

## 生态库与运维

版本来自 [uv.lock](../uv.lock)，没有加入新的包。下表中的上游候选按其公开文档或源码审查，未纳入项目依赖的包没有做安装兼容性验证。若将传递依赖变为直接导入，应先把依赖声明和版本边界写入项目配置。

| 组件 | 当前状态 | 建议 |
| --- | --- | --- |
| [Pydantic TypeAdapter](https://docs.pydantic.dev/latest/concepts/type_adapter/) 和 `BaseModel` | Pydantic 2.14.4 | 最适合先用于 ENS 批量入参、卫星枚举、NRC 数据归一化、地震与发射预报返回。保留单条缺失时局部可用、主备源顺序和领域格式化。 |
| [Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) | 2.16.4，传递依赖 | [配置模块](../core/infrastructure/configs.py#L29)已有类型校验。只有需要多个显式配置源时再引入 `TomlConfigSettingsSource`。保留配置版本、供应商校验、敏感值遮罩、原子替换与重载回滚。不能默认开启环境变量高优先级覆盖。 |
| [Pydantic Graph](https://pydantic.dev/docs/ai/graph/graph/) | 2.83.0，传递依赖 | 日报若增加多轮候选筛选或多阶段编辑，可只把无副作用的处理建成类型化图。当前[研究和修订](../core/application/news/service.py#L67)的分支较少。群聊排队、数据库租约和投递结算继续保留。 |
| [Durable Execution](https://pydantic.dev/docs/ai/capabilities/durable_execution/overview/) 和 [APScheduler](https://apscheduler.readthedocs.io/en/3.x/userguide.html) | 调度为 APScheduler 3.11.3 | 暂不部署额外的 Temporal、Prefect、DBOS 等服务或执行器。引擎恢复不了平台是否已经接收消息的事实。保留[执行领取](../core/application/tasks/state.py)、重试条件、取消和逐目标准入。 |
| [Pydantic Evals](https://pydantic.dev/docs/ai/evals/evals/) | 仅开发时可选 | [合成回放脚本](../scripts/eval_harness.py#L255)已有 2 个期限、4 个续答与恢复、2 个定时权限和 3 个文件证据样例。适合新增组件对比。当前 11 个样例不能证明全部权限与费用一致，本轮未运行。 |
| [Logfire](https://pydantic.dev/docs/ai/integrations/logfire/)、[Instrumentation](https://pydantic.dev/docs/ai/capabilities/instrumentation/) | Logfire 6.3.0，OpenTelemetry SDK 1.46.1 | [现有接入](../core/runtime/monitoring.py#L59)关闭正文、二进制、模型参数与消息历史采集。仅增加匿名计数、耗时与错误类别。保留本地用量汇总，不自动变更上报配置。 |
| [ManagedPrompt](https://pydantic.dev/docs/ai/harness/managed-prompt/)、[Goal](https://pydantic.dev/docs/ai/harness/goal/)、[TrajectoryJudge](https://pydantic.dev/docs/ai/harness/trajectory-judge/)、[RefineOutput](https://pydantic.dev/docs/ai/harness/refine-output/) | 暂缓 | 当前提示随仓库和配置管理。不要为普通聊天增加外部提示管理或二次评判。若用于日报，先消除与现有修订和证据检查重叠的次数。 |
| [FastMCP](https://gofastmcp.com/docs/clients/client) 与 [MCP](https://pydantic.dev/docs/ai/mcp/overview/) | fastmcp-slim 4.2.5，mcp 2.3.0 | 当前桥接已经使用原生工具集。分别保留[多服务发现](../core/capabilities/mcp_client.py#L139)和普通调用、直接调用的边界。不要为同一服务建立第二套连接池或自行解析工具协议。 |
| [Tenacity](https://tenacity.readthedocs.io/en/latest/) | 9.1.4，传递依赖 | 对独立只读 HTTP 操作可复用退避计算。模型已有 SDK 重试，[工具重试](../core/runtime/tool_errors.py#L143)还要计槽、脱敏和遵守剩余时间。禁止再套一层通用自动重试。 |
| [A2UI](https://github.com/a2ui-project/a2ui)、[AG-UI](https://pydantic.dev/docs/ai/integrations/ui/ag-ui/)、[Vercel AI](https://pydantic.dev/docs/ai/integrations/ui/vercel-ai/) | a2ui-agent-sdk 0.13.0，a2ui-core 0.8.0 | 已有[受控界面编译](../core/infrastructure/rendering/message_surface.py)和[本地渲染](../renderer/src/message-surface.tsx)。后两者是对话交互协议，可供将来独立网页聊天使用，不负责 QQ 截图、消息段、卡片降级或管理端鉴权。 |
| [Playwright](https://playwright.dev/python/docs/browsers)、SQLite、SQLModel | Playwright 1.66.0，SQLModel 0.0.50 | 保留浏览器进程复用、独立上下文、FTS 和本地 SQL 事务。优先统一镜像浏览器版本和可写数据目录。阻塞查询可按[既有调度](../core/infrastructure/database/engine.py#L45)将整段事务放到工作线程。 |

## 第三方扩展值不值得加

[官方第三方能力目录](https://pydantic.dev/docs/ai/capabilities/third-party/)列出了技能、分析和检索扩展。[第三方工具](https://pydantic.dev/docs/ai/tools-toolsets/third-party-tools/)也可以接入现成的工具实现。以下均不在当前锁定的生产依赖中。

| 方案 | 可能带来的收益 | 采用条件与结论 |
| --- | --- | --- |
| [pydantic-ai-skills](https://github.com/DougTrajano/pydantic-ai-skills) | 复用原生技能加载，支持其他来源、资源读取与脚本执行。[工具集源码](https://raw.githubusercontent.com/DougTrajano/pydantic-ai-skills/main/pydantic_ai_skills/_toolset.py)按配置注册资源与脚本工具。 | [技能定义](https://dougtrajano.github.io/pydantic-ai-skills/creating-skills/)未提供当前 `metadata.include_tools` 与运行时工具对象取交集的授权语义。即使配置 `allowed-tools` 也不能据此授予权限。保留内置 `Skills + Capability`，不为本地清单添加远端注册表或脚本执行器。 |
| [MarkItDown](https://github.com/microsoft/markitdown) | 在没有外发需求时，可对已经落盘且有文本层的 PDF、DOCX、PPTX 做本地预提取。[上游说明](https://raw.githubusercontent.com/microsoft/markitdown/main/README.md)支持只装目标格式的依赖。 | 第一个值得单独评估的新库。先限离线、只读、无网络的受限进程，按已验证的字节流和格式转换，禁插件，限制页数、展开体积、CPU、内存和时间。保留原件与文档解析开关。用表格、页码、扫描件、中文正文比较准确率和 OCR 调用节省。只在来源位置可靠时作为文档证据。 |
| [haiku.rag](https://github.com/ggozad/haiku.rag) 与 [Docling](https://docling-project.github.io/docling/concepts/docling_document/) | 持久文档库需要按页、节和段落引用时可利用文档结构、混合检索和引用。优先关注窄范围的检索接口。 | 仅适合确有复用需求且获准建立索引的独立文档集合。[上游依赖](https://github.com/ggozad/haiku.rag/blob/main/pyproject.toml)包含完整 Pydantic AI 等依赖。先评估安装体积、模型来源、文件撤回和索引同步删除。暂不接聊天库、私人笔记或自动代码执行。 |
| [Pixeltable](https://pydantic.dev/docs/ai/harness/pixeltable/) | 若已有受控的多模态数据表，可直接复用读取接口。 | 当前消息、附件和群笔记有独立的身份及撤回规则。新建另一套表和同步任务收益不足，暂缓。 |
| [pydantic-ai-chdb](https://github.com/chdb-io/pydantic-ai-chdb) | 若将来需要分析批准的 CSV 或 Parquet 快照，可复用结构化分析工具。 | 当前[消息搜索](../core/infrastructure/database/search.py#L81)和管理统计均有确定查询。开放分析 SQL 还需隔离数据、文件和远端访问，无法代替现有可见性筛选。暂缓。 |
| [tool_from_langchain](https://pydantic.dev/docs/ai/tools-toolsets/third-party-tools/) | 迁入已有的 LangChain 社区工具时可省包装工作。 | 本项目主要是本地 Python 工具和 MCP。没有只能通过该生态取得的目标工具。引入新工具栈仍需接入身份、预算和回执，暂缓。 |

### 可直接执行的选型决定

- **继续用当前依赖** 进行引用读取、工具参数校验、工具包装整合、日报结构化修订、浏览器复用与只读任务范围统一。
- **先确认是否需要改变产品行为** 再决定跨轮计划、自动文档理解、第二个搜索服务、长期文档索引和额外模型审查。
- **保持宿主控制** 的部分包括真实 QQ 身份与角色、权限复核、撤回、跨成员公开历史、送达结算、群笔记、任务所有权、用量提醒和数据库事务。任何候选组件都必须保留这些行为。
