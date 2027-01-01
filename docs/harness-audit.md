# HyperBot 与 Pydantic AI Harness 置换审查

> 本文的风险描述来自改动前的基线。源码链接指向本轮实施后的相关位置。要查看原始实现，可用 `git show 0666e10:core/runtime/pydantic_runtime.py` 这样的命令。已完成的置换及保留的边界见[当前组件清单](harness-components.md#本轮置换结果)。本文的验收建议不代表测试结果。

审查基线为 `0666e10`，对应十格周额度进度条版本。按 [pyproject.toml](../pyproject.toml) 的启用项和 [uv.lock](../uv.lock) 核对本地 `pydantic-ai-slim 2.83.0`、`pydantic-ai-harness 0.83.0` 及相关依赖的源码。在线 [Pydantic AI 文档](https://pydantic.dev/docs/ai/) 和 [Harness 文档](https://pydantic.dev/docs/ai/harness/) 用于核对设计，版本差异以锁定版为准。

**建议先修计量与不确定结果处理，然后依次迁移引文、只读工具和日报修订。** 这些改动都能沿用当前依赖和授权范围。跨轮计划、文档理解、新搜索服务会改变保存的数据、外发内容或用户可见行为，单独决定是否启用。现有 `Agent.run`、`Conversation`、`capabilities` 已经承担执行循环，继续复用。

- [逐模块清单](harness-module-audit.md)覆盖 16 组、241 个非测试 Python 文件。8 个文件标为先修，其中两个属于版本兼容风险。38 个可合并简化，27 个适合小范围试点，44 个沿用已有实现，124 个保留本地职责。文件数不等于可删除的模块数。
- [组件与生态对照](harness-ecosystem.md)列出候选能力、当前接入点、替换条件、依赖和权限代价。[既有选型和离线评测说明](harness-components.md)记录此前已经采用的方案。
- 本轮按代码、依赖源码、清单、文档和相关测试定义静态核对。没有执行测试、离线评测、构建或线上请求，也没有读取生产配置、聊天库和缓存。下文的验收项供后续实施使用，风险不代表已发生的线上事故。

快速查阅　[计量与重试](#先处理计量重试和投递状态) · [可替换实现](#优先替换的部分) · [权限对照](#先统一各入口的计划权限) · [跨轮计划](#计划可以跟随已授权的续答) · [上下文与媒体](#历史裁剪媒体和文档) · [部署](#两个容器差异) · [验收建议](#后续实施时怎样判断能删旧逻辑)

## 建议的实施顺序

| 顺序 | 独立变更 | 收益和停止条件 |
| --- | --- | --- |
| 1 | 核对收尾计量、MCP 与媒体重试、日报投递、ENS 输入及定时任务权限 | 分开提交。要求已知消耗只入账一次、未知副作用不重放，错误不吞掉同批有效地点。兼容性检查在升级前完成。 |
| 2 | 先读 `TextPart.citations`，保留原始注解回退 | 能保住正文、链接、脚注、代码解释器文件和日报证据后再删特定协议的重复解析。 |
| 3 | 统一工具包装，依次试雷达地区列表、本人周额度和彗星查询 | 按角色对照模型实际看到的定义、调用次数和回执。出现越权可见、隐式重试或元数据丢失就退回原注册路径。 |
| 4 | 日报先迁移修订阶段的 `NewsPayload` 输出，逐条替换供应商适配 | 保持证据校验和总尝试数。决策、转写各自独立，不能为迁移新开远端路由。 |
| 5 | 按需求试点任务级 `SqlitePlanStore`、上下文计量和文件去重 | 计划需能随任务失效，去重需能区分文件版本和页段。暂不扩展历史可见性、后台任务或工具权限。 |
| 部署前 | 对齐 Playwright 版本、数据目录、配置只读模式 | 容器和 Python 逻辑分别检查。宿主机环境可运行无法证明镜像内资源齐全。 |

## 先处理计量、重试和投递状态

### 1. 收尾拒绝可能丢失已返回的用量

[主模型适配器](../core/runtime/pydantic_runtime.py#L403) 在每次真实请求前判断是否收尾。第 474 行先调用 `finish(response.usage)`，[本地统计](../core/runtime/usage.py#L91) 已移除这次 pending 并累加 token。如果此时仍有工具调用，第 476 行会在返回响应之前抛出 `UsageLimitExceeded`。这条路径对常规纯文本收尾没有影响。

锁定版 `pydantic_ai/_agent_graph.py` 的 3479–3494 行在 `await model.request` 返回后才报告响应片段，5091–5119 行先 `state.record`，再运行 `after_model_request`。`pydantic_ai_harness/spend_limits/_capability.py` 的 342–379 行在 `finally` 读取 SDK 记录的响应与带用量的失败尝试。当前异常没有携带这次响应。因此，当额度已开启且供应商忽略收尾禁用工具的约束时，本地统计可以有这一笔，周账本却可能没有。两边统计范围本来就不同，应按同一请求对照。

**建议** 保留发出请求前的双上限和工具剥离。按每次实际请求保存它的收尾判定，让 SDK 先接收用量，再在 [`_TurnPolicy.after_model_request`](../core/runtime/pydantic_runtime.py#L348) 的投影、记录和工具执行之前拒绝违规响应。不要在 `attempts.start()` 之后重新计算上一次的 `last`，也不要另写一次扣款。缓冲流、上下文溢出后的再次调度和子代理需单独核实钩子顺序。依据见 [Hooks](https://pydantic.dev/docs/ai/core-concepts/hooks/) 和 [Spend](https://pydantic.dev/docs/ai/harness/spend/)。

**验收** 用带已知用量的合成响应分别返回正文、工具调用和无用量错误。核对每个有报告的请求只入账一次，拒绝时工具副作用为零、不发布违规消息、不重复恢复。主代理与文档委派都要覆盖。

### 2. MCP 的只读认定有两套标准

[沙箱读取](../core/capabilities/mcp.py#L32) 核查运营配置、只读与破坏性标注、任务模式，并在调用前复核配置和工具定义。[普通入口](../core/capabilities/mcp.py#L104) 给 `invoke_tool` 的 `read_only` 仅取决于工具名是否在 [搜索工具集合](../core/runtime/tool_errors.py)。当可重试的异常原样到达该层，重试预算允许时，[读操作重试循环](../core/runtime/tool_errors.py#L143) 会再次调用。不能从名字推出远端操作无副作用，也不能从这段代码推断每个 MCP 错误都会重试。

**建议** 保留 `MCPToolset(process_tool_call=..., tool_error_behavior="error", include_instructions=False)`。让显式授权绑定服务和工具定义，结合只读标注、任务模式与每次调用状态决定能否重试。沙箱文件读取授权和普通重试资格应分开，未确认幂等的远端调用默认只发一次。同步检查 [按名称选择的只读集合](../core/runtime/cognitive.py#L292) 和 [日报直调](../core/capabilities/mcp_client.py#L212)，避免一个入口修复后另一个仍按名字授信。保留拒绝 elicitation、配置变更失效和同名冲突过滤。参见 [MCP 能力](https://pydantic.dev/docs/ai/capabilities/mcp/)。

**验收** 同名不同服务、配置撤销、定义变化、延迟任务、超时和工具明确失败分别记录实际外呼次数。未知结果不得自动重放。显式允许的读取仍服从调用预算和总期限。

### 3. 付费媒体操作要核对 SDK 内层重试

[绘图](../core/providers/openai/images.py#L241) 和 [视频客户端](../core/providers/openai/videos.py#L139) 构造 `AsyncOpenAI` 时未传 `max_retries`。锁定的 `openai/_constants.py:8` 为 2，`openai/_client.py:850` 采用此默认值，`openai/_base_client.py:2233` 按最多 1 + 2 次尝试处理符合条件的错误。即使 Agent 只调用一次工具，服务端已接收且客户端没拿到结果时仍有重复提交的可能。未观察到真实重复扣费，也无依据假设每个网关都支持请求去重。

**建议** 对图片生成、编辑、视频创建和编辑显式关闭不确定结果下的自动重试，沿用 [官方客户端](../core/providers/openai/client.py#L28) 的零重试原则。视频已获得任务 ID 后，可以在剩余期限内单独重试只读查询。明确不支持编辑端点才切协议，保留原有 URL 校验、大小限制与凭据隔离。切换到 `ImageGenerator` 也要检查它使用的底层客户端。

**验收** 记录创建 POST、状态查询和下载各自次数。模拟服务已接收后断开、429、明确端点不支持和轮询失败。禁止把重试查询变成再次创建。

### 4. 日报超时与明确失败共用状态

[日报投递](../core/adapters/news/delivery.py#L37) 已把外部取消标成 `unknown`。发送超时退出 `asyncio.timeout` 时抛出的 `TimeoutError` 会进入通用异常分支并记为 `failed`。[仓储](../core/adapters/news/repository.py#L203) 只重新入队 `failed`，且必须由管理员显式执行 [/news retry](../plugins/news/commands.py#L41)。[现有说明](news-plugin.md)要求补发前核实。这是可以收紧的运营策略，当前没有自动补发。

**建议** 区分构造消息失败、Milky 明确拒绝、已经发出而未确认、成功后落库失败。借用[普通文本投递](../core/adapters/milky/message.py#L309)的 `milky_action_failure` 分类，将无法确认的发送超时与中断记为 `unknown`，保留逐目标租约和成功后落库失败时禁止重放的逻辑。同步调整管理员状态说明。改动会使一部分原先可以手工重试的目标需要先人工核实、单独结算。

### 两处升级前要固定的内部接口

| 位置 | 依赖与处理 |
| --- | --- |
| [只读重试](../core/runtime/tool_errors.py#L110) | `pydantic_ai._usage_reservations.reserved_tool_calls` 读取同一批尚未进入 `RunUsage` 的在途调用。保留单点封装，核对已完成数、至少一次在途预留和额外一次重试。直接用已完成数会低估并发批次。 |
| [DeepSeek Messages](../core/providers/deepseek/pydantic_messages.py#L24) | 覆盖 Anthropic 适配器内部的 `_prepare_messages_create` 和 `_process_response`。升级时对照签名、请求中的托管工具、响应中的带签名块、HTTP 成功内的错误、截断历史中的调用与结果配对。原生路由满足这些条件后再删。 |

两处在当前版本有明确用途。建议在升级变更中单独验证，不为消除私有导入而复制 SDK 的整段实现。

## 优先替换的部分

### 一　先改已经有原生表示的引用

[文本投影](../core/runtime/pydantic_messages.py#L147) 目前只读 `provider_details` 下的 `annotations` 或 `citations`。[QQ 引文解析](../core/runtime/citations.py#L71) 再识别三种字典形状。[Pydantic AI 引文](https://pydantic.dev/docs/ai/core-concepts/citations/) 已在 `TextPart.citations` 提供统一的来源和锚点，锁定版定义位于 `pydantic_ai/messages.py:4488–4643`。这项迁移无需新增权限、联网或模型请求。

1. 在投影还保有 `TextPart` 时遍历 `Citation.sources`。网页来源保留 URL、标题和原文位置，文档来源保留其类型，不能把 provider 文件 ID 当作本地文件路径。
2. `ContentCitationAnchor` 只标识证据覆盖的正文，不能删正文。`MarkerCitationAnchor` 才能用来识别已有的脚注。无锚点时可附在段末。旧供应商原始注解只补缺，避免同一链接被编号两次。还要核对 [DeepSeek 原始内容分支](../core/runtime/pydantic_messages.py#L169)重新赋值给 `blocks` 时是否丢失新提取的引文。
3. 在[引文解析](../core/runtime/citations.py#L71)中保留协议与用户名校验，继续去重并尊重编号偏好。[QQ 发送器](../core/adapters/milky/bindings/qq.py#L639)仍须在正文成功后才发送来源。移除 `openai_include_raw_annotations` 前，必须另外验证 [代码解释器容器文件](../core/providers/openai/hosted_tools.py#L37) 和日报的证据来源。

`Citations` 能力用于请求供应商生成引用，可能影响联网工具行为。本项只更改响应读取。验收采用同一段多来源、跨段重复、中文和 emoji 偏移、只有类型化引文、只有旧注解、无效 URL 以及不要求编号的回复。

### 二　以应用参数和已授权工具为迁移单位

**先修输入。** [ENS 普通模式](../skills/ens-weather/tools/ens_normal.py#L365) 接受 `str | list | None`。JSON 解析只保证语法正确。[批量循环](../skills/ens-weather/tools/ens_normal.py#L299) 先做长度判断，随后在逐项 `try` 外调用 `q.get`。非对象元素会使整批失去原有的分项容错。建议用 [TypeAdapter](https://docs.pydantic.dev/latest/concepts/type_adapter/) 分开验证外层 1–3 项数组和每一项的 `BaseModel`，兼容原先的 JSON 字符串与数组，对单项无效保留其余地点结果。卫星接口的 [`Literal[...] | str`](../skills/weather-hazards/tools/satellite.py#L105) 也没有真正限定枚举，先核实兼容值再收紧。依赖多参数关系的约束可放到 [Tool.args_validator](https://pydantic.dev/docs/ai/tools-toolsets/tools-advanced/)，动态权限仍在执行前检查。

**再迁工具。** [发现器](../tools/__init__.py#L42) 识别 `ToolSpec` 和 `Tool`，但 [只读认定](../tools/__init__.py#L198) 要求注册对象且为 `ToolSpec`。原生 `Tool` 还会在 [native_tool](../core/runtime/pydantic_tools.py#L121) 直接返回，跳过 [bind_local_tool](../core/runtime/pydantic_tools.py#L161) 的参数注入、失败翻译、I/O 重试和 `LocalResult`。直接改装饰器会影响群聊可见性与错误计数。建议按以下顺序缩减适配层。

- 先抽出共同的执行与回执包装，注册时由宿主确定可信来源、风险类别和是否产生工件。`Tool.metadata` 用于过滤，不能由远程服务自行认领权限。[工具集](https://pydantic.dev/docs/ai/tools-toolsets/toolsets/)的 `filtered` 和 `prepared` 只处理已经授权的候选。
- 先用纯本地的[雷达地区列表](../skills/weather-hazards/tools/radar.py#L14)核对技能加载与同步执行。再用 [本人周额度](../tools/adapter.py#L46) 做无业务入参试点，从 `RunContext[AgentContext].deps` 取身份。比较私聊、点名群聊、主动群聊、定时任务和缺失账号时的工具列表及调用结果。`/quota` 保持纯命令。再选 [彗星查询](../skills/astronomy/tools/comet.py#L7) 验证只读网络错误，确认 `Retry-After`、实际外呼次数、脱敏和取消行为一致。
- 工件逐个迁到 `ToolReturn.metadata` 的可信对象。保留串行屏障、平台回执来源、失败控制流和未知写入不重放。最后才清理 `__signature__` 重写。工具可见性、参数有效、可执行、可重试是四个不同判断。

**工具声明核对。** 仓库非测试代码中共有 131 个 `@tool` 声明且名称互不重复。常规发现范围内是 130 个，含 `tools/` 的 91 个、`skills/` 的 37 个和供应商提供的 2 个。另有一个[按轮注入的 skip_reply](../core/runtime/cognitive.py#L81)，仅允许静默回复时加入。以下按当前本地声明分组，并与[策略表](../core/capabilities/tool_registry.py#L17)及[注册器](../tools/__init__.py#L80)核对。表中的 `ToolResult` 包括非媒体类快照。

| 工具来源 | 声明 | 需要注入运行时参数 | 返回 ToolResult | 迁移时的关键差异 |
| --- | ---: | ---: | ---: | --- |
| QQ 明确查询 | 23 | 23 | 1 | 查询自己的任务同时返回渲染快照。 |
| QQ 写入和发送类 | 56 | 55 | 5 | 区分立即执行和延后随回复投递。不能因返回文本就按只读处理。 |
| QQ 敏感读取 | 2 | 2 | 0 | 由宿主核验所有者权限，禁止根据模型参数授权。 |
| 本地搜索、历史和生成 | 8 | 8 | 3 | 搜索与媒体生成需要不同的重试与费用策略。 |
| 截图和录屏 | 2 | 0 | 2 | 在意图门控之后才可能出现。 |
| 供应商工具 | 2 | 1 | 0 | 区分账户信息、外发文件与简单查询。 |
| 领域技能 | 37 | 0 | 22 | 原生签名迁移优先考虑纯文本、确定性工具。 |
| 静默控制 | 1 | 1 | 0 | 保留抑制回复并终止同批剩余调用的控制流。 |
| 合计 | 131 | 90 | 33 | 逐项按源码的函数签名统计，未包含动态 MCP 和 Harness 内建工具。 |

89 个函数需要 `context`，3 个需要 `state`，其中绘图和视频两者都需要。没有内置声明直接索取 `tool_call_id`。回执构造仍依赖 `ctx.tool_call_id`，不能一并删除。一个适合首先试迁的纯同步函数是[雷达地区列表](../skills/weather-hazards/tools/radar.py#L14)，它只格式化静态地区表，无须发起请求或运行浏览器。

**需要拆开的判断。** 现有[只读分类](../tools/__init__.py#L198)排除返回工件的工具，并被[群聊可见性](../core/application/qq/group_turn.py#L120)和[异常重试](../core/runtime/pydantic_tools.py#L118)复用。直接放宽其中一个条件会同时改变另一项。建议由注册端分别声明可见入口、需要的身份、执行效果、是否允许自动重试，以及能否向外部服务传递数据，再组合原生 `Tool` 和受控工具集。

- [本人自动任务列表](../tools/scheduled_task.py#L150)在查询清单内，但返回带模板数据的 `ToolResult`，因而未被归为普通只读。单纯改成字符串会改变工具资格，还会丢掉受信任的展示数据。任务列表包含个人目标信息，保留按入口控制。
- [供应商注册](../core/providers/deepseek/tools/__init__.py#L9)把两个工具都标为只读。由[当前群聊筛选](../core/application/qq/group_turn.py#L77)可推得，即使未点名，二者也可能进入候选集合。[余额查询](../core/providers/deepseek/tools/balance.py#L31)读取配置中的服务账户，工具自身没有调用者参数。需要明确哪些用户应看到运营账户余额，并把它和个人周额度分开。建议仅在获授权的管理入口开放运营余额。此项会收紧现有权限，需要单独决定。
- [手动 OCR](../core/providers/deepseek/tools/ocr.py#L16)校验虚拟路径后读取文件，再[提交至供应商](../core/providers/deepseek/media.py#L143)。自动解析的文件数、字节数、输出长度和开关不直接约束这个独立入口。应对手动入口单独设置来源、明确请求、字节和时限边界，保留文件权限与服务费用核对。可用并不表示发生过调用。
- [塔罗抽牌](../skills/divination/tools/tarot.py#L75)与固定牌阵列表在同一只读模块。两者都不写平台，重新抽牌却会改变答案。避免把“只读”解释成“重做会得到原结果”。

**技能清单。** 16 份清单中 11 份列出共 102 个不同名称，均有声明，37 个领域工具均能在本技能匹配。常规发现范围内另有 28 个未列入清单的工具。单轮可见集合取决于权限、路由和已加载技能。

**已下线工具仍出现在技能说明中。** [qq-tasks 的 when_to_use](../skills/qq-tasks/SKILL.md#L3)仍让模型调用 `private_task_status` 查询当前进度，[循环检测](../core/runtime/harness_profiles.py#L11)也把这个名字列为只读查询。当前内置注册表和该技能的六项授权中均无此工具。建议同时清掉提示和特殊豁免，保留自动任务查询与 QQ 的「继续任务」「恢复任务」入口，不重新引入后台状态工具。检查 `include_tools` 的完整性发现不了这种正文残留。

[清单绑定](../core/runtime/harness_skills.py#L97) 必须保留 `metadata.include_tools` 与本轮注册对象的交集。锁定版 `SkillDefinition` 没有可直接取用此扩展的通用 metadata 字段。`Skills.load` 和后续纯说明技能的 `Skills.for_run` 会分别发现和解析，但 [工作区已缓存清单字节](../core/runtime/harness_workspace.py#L213)。先测解析成本，不能按重复磁盘 I/O 估算收益。不要缓存跨轮授权或直接依赖 SDK 私有 `_offer`。加载清单后下一次模型请求才开放工具，恢复时重新授权。

**中文工具检索。** [显式选择](../core/providers/llm_factory.py#L119)受路由限制。SDK [ToolSearch](https://pydantic.dev/docs/ai/capabilities/tool-search/) 已有本地 `strategy="keywords"`。锁定版 `pydantic_ai/toolsets/_tool_search.py:107–150` 对查询和工具名、描述分词后求交集，连续中文可能形成整段词元。例如「查额度」与「额度的剩余百分比和进度条」不会自然按子串匹配。延迟能力中的工具也不能靠普通 `search_tools` 直接发现。建议保留 `load_capability`，仅在已授权的独立工具上比较关键词、中文别名和命中工具后的额外请求数。不得用全量工具索引泄露隐藏名称。

### 三　逐条简化供应商适配

| 入口 | 可替换的代码 | 必须保持的差异 |
| --- | --- | --- |
| [OpenAI 语音转写](../core/providers/openai/audio.py#L79) | [Transcriber](https://pydantic.dev/docs/ai/guides/transcription/) + `OpenAITranscriptionModel` 接入已校验的 `OpenAIProvider(openai_client=...)`，只传处理好的 WAV 字节 | 保留解码隔离、上传限制、时长、空白判定、超时和稳定错误码。底层只替换少量调用，若错误映射更复杂则维持当前客户端。DeepSeek ASR、实时语音与合成标签各自保留。 |
| [原生决策](../core/providers/openai/decisions.py#L62) | [OpenAIDecisionsModel](https://pydantic.dev/docs/ai/models/decision/) 使用 `DecisionRequest`，先试只有一题、输入为字符串的[群聊门控](../core/decision/reply_gate.py#L63) | `NoulAnswer.noul` 对应命题概率，仍按严格大于阈值判定。SDK 遇任何拒答抛 `ContentFilterError`，现有协议保留逐题拒答。多题截图意图与带 JSON 对象的请求不能直接替换。 |
| [托管工具](../core/runtime/pydantic_messages.py#L87) | 当前先造字典，再还原成 SDK 原生工具。可让供应商直接提供 `WebSearchTool`、`WebFetchTool`、`FileSearchTool`、`CodeExecutionTool`、`ImageGenerationTool` | 先迁无副作用的一种。比较实际请求体、令牌估算、工具列表和降级后的提示。保持网关开关、向量库范围、绘图限流及最终收尾禁用。 |
| [DeepSeek](../core/providers/pydantic_models.py#L56) | Chat 和 Responses 已使用 [DeepSeek 原生模型](https://pydantic.dev/docs/ai/models/deepseek/)，继续复用 | [Messages](../core/providers/deepseek/pydantic_messages.py#L24) 保留带签名的原始联网块、工具 ID 配对与协议错误映射。独立搜索 API 有自己的凭据、落盘和限流。 |
| [图片](../core/providers/openai/images.py#L184) | [ImageGenerator](https://pydantic.dev/docs/ai/guides/image-generation/) 可试官方静图生成和常规编辑 | 2.83 的 OpenAI 映射要求 `b64_json`。不要删除 URL 安全下载、网关 Responses、标注图和多帧参数。有限子集若形成更多分支，推迟切换。 |
| [平台脚本](../core/providers/openai/platform.py#L89) | [Embedder](https://pydantic.dev/docs/ai/guides/embeddings/) 适合有第二个嵌入供应商或统一向量结果的需求 | 当前运维调用需要供应商原始返回。引入向量库不会自动改善按 QQ 身份、撤回与时间过滤的消息检索。 |

**决策迁移还有协议差异。** 项目拒绝超过 400 题的请求，锁定版 `pydantic_ai/models/openai_decisions.py:180–194` 声明每次最多 200 题、255 个选项、10 个分级。这是两个实现的限制对照，不对在线服务当前上限作推断。SDK 还会严格校验概率分布，采用数字等级标签，直接的 `state` 走文本表示。现有 [OpenAI 决策测试](../test/utils/openai_decisions_test.py) 需要覆盖这些差异、官方端点限定和逐题拒答，禁止因拒答自动换模型。

### 四　日报用类型化输出替换候选 JSON 扫描

实际入口是[调度器](../core/adapters/news/scheduler.py#L27)构造 `NewsService(repo, None, NewsEditor(cfg, research_agent=True), cfg)`。[编辑器](../core/application/news/editor.py#L106)使用主模型及固定加载的 `daily-news`，研究要求官方 DeepSeek 搜索与 URL 阅读。研究和修订都通过提示提供 `NewsPayload` 的 schema，再调用[候选 JSON 提取](../core/runtime/assistant.py)。仓库内该消息解析函数的业务调用都在这里。

1. **先迁修订。** 仅在 `research=False` 时让内部请求显式携带输出约束，保留原主模型、技能、时间限制、禁用本地工具和托管联网。参照[辅助模型输出选择](../core/runtime/pydantic_auxiliary.py#L60)和[结构化输出](https://pydantic.dev/docs/ai/core-concepts/output/)，`text_json` 继续用 `TextOutput` 加严格校验，`json_mode` 用 `PromptedOutput(NewsPayload)`，已确认支持 `json_schema` 时才用 `NativeOutput`。每条路径只提供一次 schema。修订阶段不为强制返回而额外开放工具。
2. **打通返回值。** [主运行时](../core/runtime/pydantic_runtime.py#L609)现在选择文本或文本加延迟请求，普通分支未接收 `agent.run` 的结果对象。[上层](../core/runtime/cognitive.py#L564)按消息投影组织输出。需要把 `result.output` 作为独立的内部结构化结果带回编辑器。保留 QQ 的文本、静默、工具回执和延迟问题分支，检查空文本时 `EndTurn` 的时机。不要把验证成功的对象再次转文本并扫描。
3. **最后迁研究。** 保留 `include_messages=True` 和[搜索调用配对](../core/runtime/pydantic_messages.py#L183)。当研究已经收集到有效来源但初稿格式错误时，仍把这些来源交给修订。若类型化输出失败会令来源一起丢失，应暂时保留研究阶段的文本解析。不能允许模型自行补齐缺失的来源 ID、日期和引文。
4. **统一次数与错误。** [生成循环](../core/application/news/service.py#L67)已把初稿计入 `max_generation_attempts`。初次没有符合日期要求的文章还会[再研究一次](../core/application/news/editor.py#L144)。不要叠加 SDK 输出重试。格式错误、证据不足、供应商失败分开处理。保留[标题、证据与窗口校验](../core/application/news/schemas.py#L127)和归档前的最少篇数检查。两阶段迁移完成再删除旧解析函数。

[日报配置](../core/application/news/config.py#L16)仍接受 `model`、`provider`、`model_extra_body`、`model_timeout` 等字段，上述默认调用链没有用这些字段选择模型和单次超时。应先写明实际生效项，再评估弃用。`ExaMcpSource` 与 `SourcePool` 属于可注入的另一条路径，[来源模块](../core/application/news/sources.py)里的日期提取仍有生产用途，不能整文件移除。

### 五　统一投递工件的形状

[ChatEngine](../core/runtime/cognitive.py#L387)提取 `AgentArtifact`，同时返回 `artifacts` 与 `uni_messages`。[运行时](../core/runtime/runtime_gateway.py#L281)将其转成 `AgentRuntimeMedia`，[中性接口](../core/application/neutral_core.py#L260)再逐字段转回 `AgentArtifact`。[定时任务](../plugins/clockwork/agent_task_handler.py#L144)也兼容两个键。建议在核心内部一直使用不可变的 `AgentArtifact`，仅在兼容入口转换旧格式，待所有调用方迁移后去掉别名。

沿用 [ToolReturn.metadata 中的 LocalResult](../core/runtime/pydantic_tools.py#L82) 和模型媒体部件的来源检查。向下游新增媒体必须来自已认可的本地工具、模型原生输出或经过验证的托管工件。不得因为远端字典具备 `path`、`url` 或 `data` 就把它当成发送指令。核对多段排序、MIME、文件名、语音标签、静默任务和正文单独成功时的回执。

## 跨轮任务和存储

### 先统一各入口的计划权限

[Clockwork](../plugins/clockwork/agent_task_handler.py#L85)将私聊定时任务绑定为 `PrivateRun(scopes=SCHEDULED_SCOPES)`，群任务使用 `GroupRun(scheduled=True)`。两者声明的[范围](../core/application/qq/private_turn.py#L11)都是技能、联网、媒体。[装配条件](../core/runtime/entry_policy.py#L204)却写成 `not isinstance(scoped, GroupRun) or scoped.permits("planning")`。当允许本地工具时，定时私聊可挂载 `Planning()`，定时群聊则跳过。这里多出的是本轮计划工具与提示，没有据此发现平台写入、文件读写或跨轮持久化权限扩大。

建议像同段的工作区一样检查 `scoped is None or scoped.permits("planning")`，保持两个前台入口的规划能力。若决定让自动任务也可规划，应在受限能力清单和[运行文档](agent-execution-controls.md#qq-工具与自动任务)中明确写出，同时核对群任务。默认按现有书面范围收紧。现有[离线评测](../scripts/eval_harness.py#L143)检查技能、文件和追问工具，尚未比较 `write_plan`、`read_plan` 等计划工具。

| 入口 | 规划与文档委派 | 追问、恢复与额度 | 关键隔离 |
| --- | --- | --- | --- |
| 前台私聊 | 本轮规划、只读文档委派 | 持久化开关控制追问和恢复。启用周限额后计入本人，允许提醒。 | 工作区按用户，敏感调用另审查。 |
| 前台点名群聊 | 本轮规划、只读文档委派 | 群持久化开关和有效检查点控制追问和恢复。与同一发言者私聊共享额度，允许提醒。 | 群文件只读，群笔记按机器人和群隔离，续答还校验发言者。 |
| 前台未点名群聊 | 也可规划和委派 | 不创建跨轮问答，计入发言者，不在群里提醒额度。 | 允许静默，禁止本人额度工具和仅点名时可见的业务工具。 |
| 私聊、群聊定时任务 | 私聊当前多挂了计划，均无文档委派 | 不启用前台追问、恢复和周额度。 | 重新绑定发起人及目标，调度器负责最终投递，静默模式仍受限。 |
| 日报归档 | 固定加载日报技能，无普通本地工具 | 不进入 QQ 跨轮任务和发言者周账本。 | 研究可用限定的托管联网，修订关闭联网，逐目标投递。 |
| 恢复总结 | 不加载计划与子代理 | 先拒绝未知结果，只总结已完成的步骤。启用限额时模型请求仍计量。 | 禁止重新挂载工具或重放调用。 |

依据见 [QQ 绑定](../core/application/qq/qq_conversation.py#L137)、[群聊规则](../core/application/qq/group_turn.py#L57)、[入口授权](../core/application/qq/qq_turn.py#L34)、[检查点筛选](../core/runtime/entry_policy.py#L124)和[运行控制](../core/runtime/pydantic_runtime.py#L476)。上表描述常规装配，具体工具仍受模型能力、当前开关、授权快照和收尾限制。

### 计划可以跟随已授权的续答

[当前装配](../core/runtime/entry_policy.py#L204)每轮使用 `Planning()`。`AskUser` 会保留执行消息，旧计划文字可能对模型可见，但新建的计划工具没有绑定旧存储。[Planning](https://pydantic.dev/docs/ai/harness/planning/) 的 `store` 和 `store_resolver` 可接入 `pydantic_ai_harness.planning.SqlitePlanStore`。锁定版 `planning/_store.py:237–265` 要求文件库，默认 `session="default"`，同一 session 的并发读改写可能相互覆盖。

**仅在需要跨轮读写同一清单时启用。** 最小方案为每个任务使用独立的文件和不透明任务 ID。沿用当前机器人、会话类型、群或私聊对象和发言者边界。通过本次回答编号、身份、撤回及过期检查后才关联旧任务。计划中可能含用户文本与路径，也要受同一清理期限约束。

- [准备与消费](../core/runtime/qq_tasks.py#L193)先清理旧 `active`，在 `begin` 中把 `pending` 改名并移除。[再次提问](../core/runtime/qq_tasks.py#L297)又把 `active` 转为 `pending`。只在目录中新增一个数据库会在续答时丢失它。可在同一锁下读取经核验的计划项，关闭旧库，在新任务库初始化后以 `set_items` 恢复。同步保留任务标识，避免把普通新对话绑定到未完成的计划。
- 保持单写者。答错编号、仅重看问题、额度已用尽时不得消费计划。再次追问、重启、撤回、取消、过期、正常完成分别处理。`恢复任务` 仍仅总结已完成步骤，不重新挂工具，不执行计划。无需创建后台文档任务。
- 若只需要模型知道先前讨论的目标，当前执行历史已能提供线索，继续用内存计划即可。

### 恢复和媒体

| 需求 | 锁定版能力 | 处理意见 |
| --- | --- | --- |
| 追问与续答 | [AskUser](https://pydantic.dev/docs/ai/harness/ask-user/)、[延迟工具](https://pydantic.dev/docs/ai/tools-toolsets/deferred-tools/)、[ConversationStore](https://pydantic.dev/docs/ai/harness/conversation-store/) | 保留 `answerer=None`、`DeferredToolRequests` 和下一轮的 `deferred_tool_results`。问题发完释放锁。由当前 QQ 原文和编号作答，不由引用、其他成员或代理代答。 |
| 恢复诊断 | [StepPersistence](https://pydantic.dev/docs/ai/harness/step-persistence/) 的 `step_persistence.recovery.inspect_recovery` | 可作维护诊断，会读取事件、两种快照及未决操作。[在线恢复](../core/runtime/qq_tasks.py#L253)先查未决操作，再只读一次最新快照，要求状态完整且最后请求含工具回执。保持该短路径。诊断只展示计数和状态。 |
| 旧身份及旧提示 | [会话持久化](https://pydantic.dev/docs/ai/core-concepts/persistence/) | [存入前](../core/runtime/qq_tasks.py#L41)移除可撤回的 QQ 历史和发送专用元数据，[续答前](../core/runtime/qq_tasks.py#L57)移除过期的指令基线、能力增量和工具声明。此轮重新授权，模型切换保留提示。 |
| 二进制存储 | [Media Externalization](https://pydantic.dev/docs/ai/harness/media/) | `SqliteStepStore` 和 `SqliteConversationStore` 默认在各自库内用 `SqliteMediaStore` 分离大媒体，默认阈值 64 KiB。对应 `step_persistence/_store.py:1443` 和 `conversation_store/_sqlite.py:94`。缩短快照历史不保证清理全部媒体，同一内容也可能分别在两个库中。避免再建第三份全局附件库。 |

`max_snapshots_per_run=2` 限制快照数。[任务清理](../core/runtime/qq_tasks.py#L193)按标记时间在同一用户下次进入时检查 24 小时期限。长期无人再进入时，磁盘文件可能仍在。若要求到点物理删除，应加一个仅处理已过期且不在使用中目录的维护步骤，和[消息附件维护](../core/infrastructure/database/maintenance.py)区分。此项与模型后台任务无关。

### QQ 历史、记忆、周额度应分别保存

**历史。** [编排器](../core/application/orchestration.py#L277)区分整体送达与正文送达，部分失败时仍可能有已确认正文。[会话事务](../core/infrastructure/database/qq_sessions.py#L174)关联轮次、正文、群回执及抵达较早的机器人自回声。`Conversation` 适合当轮模型消息和暂停续答，无法从模型完成事件推导这些事实。保留 SQLModel、SQLite FTS 和群内跨成员公开问答筛选。任务检查点、长期笔记、QQ 历史不能互作后备来源。

**搜索。** 若要让不同平台共用搜索工具，可实现[ConversationSearch](https://pydantic.dev/docs/ai/harness/conversation-search/)的 `SearchableHistorySource.search`，把查询交给[已有 FTS](../core/infrastructure/database/search.py)。在构造数据源时绑定可信会话身份，在 SQL 选取结果与邻近上下文前一起过滤机器人、群、发言者适用范围和撤回状态。接口见 `conversation_search/_source.py:112–141`，索引查询要离开事件循环。拒绝缺失的范围，禁用跨会话 `scope="all"`。`SnapshotHistorySource` 会把执行历史带入搜索，`SqliteIndexedHistorySource` 又会为步骤库建一份索引，两者都不适合直接接到 QQ 历史。

**记忆。** [群笔记](../core/application/qq/group_turn.py#L47)按机器人和群号隔离。[工作区](../core/runtime/harness_workspace.py#L111)把群笔记、私聊笔记、技能只读目录和附件分开。复用 [Memory](https://pydantic.dev/docs/ai/harness/memory/) 的读写机制，继续由宿主决定是否挂载、何时失效及清理目标，不能从群附件中的同名文件恢复群笔记。

**额度。** `spend_limits/_budget.py:30` 只有 `run`、`conversation`、`day`、`month`、`total` 五种窗口。[WeeklyQuota](../core/runtime/harness_controls.py#L109)用 `window="total"`、按已核验发言者与上海时区周一生成的 `scope`、`warn_at=0.9` 和八天保留期实现自然周。保留同一 QQ 号跨私聊和群聊共享、设为 0 关闭的规则。[SQLite 批量存储](../core/infrastructure/spend.py#L66)复用消息库，按收据去重并原子领取低额度提醒。新周换键即可重置提醒资格。并发在途请求允许越过上限，严格预留制度是单独的产品决定。

- 主代理和当前[文档委派](../core/runtime/pydantic_runtime.py#L489)共享该发言者的周额度。`forward_usage=False` 与周账本是两条路径。锁定版 `sub_agents/_toolset.py:2022` 传入 `delegated_spend_limits`，委派仍有独立的 6 次请求、8 次工具限制。
- [QQ 提醒范围](../core/application/qq/qq_conversation.py#L138)限私聊和点名群聊。[正文投递结算后](../core/application/qq/qq_orchestration.py#L299)复查余量，剩余大于零且不超过 10% 时领取一次提醒。确定发送失败才释放提醒锁。未点名群聊额度用尽时静默。[/quota](../plugins/toolbox/settings.py#L253)和[本人查询工具](../tools/adapter.py#L46)沿用同一份十格报告，命令本身不经过模型。在模型已被限额拦截时仍要能查。
- `SpendLimits` 自带的 `get_spend` 不提供这套用户界面、通知去重与无模型命令。保留业务入口。进程统计、单轮上下文估算、每周实际报告的 Token 三者分别展示和核对。

**额度耗尽后的前置成本。** 按[当前口径](agent-execution-controls.md#qq-用户周额度)，独立决策、媒体服务、日报和自动任务不计周额度。消息门控通过后，[语音转写和文件 OCR](../plugins/agent/handlers.py#L530)可能先于周额度检查发生。[截图意图](../core/runtime/cognitive.py#L359)在候选词命中时也可能先调用决策模型，之后才到[额度预查](../core/runtime/entry_policy.py#L107)。这符合当前计量范围，但不保证额度耗尽后外部服务成本为零。

若目标是节省额外调用，可以在核验身份并处理本地控制命令后、截图意图判断前复用 `WeeklyQuota.check`。更早跳过语音和 OCR 会影响已有消息存储、附件索引与语音命令，需要单独评估。始终保留请求前的最终检查、额度查询、重看问题、取消和未点名静默规则。

## 历史裁剪、媒体和文档

1. **计量先行。** [上下文监测](../core/runtime/harness_controls.py#L88)的 `ReportContextUsage` 可传入绑定实际模型的 [text_tokens](../core/runtime/context_tokens.py#L58) 作为 `tokenizer`。保留 `measure_after_compaction=True`，先只对照估算值和同次供应商报告，再决定是否影响裁剪。`SlidingWindowCompaction` 和 `TieredCompaction` 也提供分词器选项。`pydantic_ai/capabilities/compaction_threshold.py:161–166` 的 `CompactionThreshold` 另有估算逻辑，不能假设传一次分词器就统一全部阈值。避免调用 SDK 私有估算模块。
2. **保留实际发送前的裁剪。** [ProcessHistory](https://pydantic.dev/docs/ai/capabilities/process-history/)可做通用历史变换，运行顺序与[实际发出前](../core/runtime/pydantic_runtime.py#L403)不同。必须使用 SDK 最终保留的消息，按这次可见工具、模型、媒体和收尾策略预算后再前置 [QQ 历史](../core/runtime/session_context.py#L171)。[延迟输入](../core/runtime/pydantic_messages.py#L28)还负责在模型准备前保留轻量引用。不能从投递列表重建执行历史或提前解码全部媒体。
3. **去重仅限不可变页段。** 当前[控制项](../core/runtime/harness_controls.py#L199)采用 `SlidingWindowCompaction(keep_messages=12, receipts=True)`，`Band(over=16000)` 在达到阈值时使用 `Truncate`（默认文本计字符，二进制计字节），前台另有本轮内存 `WorkLog`。可试 [TieredCompaction](https://pydantic.dev/docs/ai/harness/compaction/) 先做 `DeduplicateFileReads`、再滑窗。键应包含规范化路径、读区间和内容版本。读失败不能覆盖之前成功取得的证据。优先选只读技能资料。若锁定版本无法从调用键区分失败结果，保留滑窗。
4. **图片转码不能替代文档解析。** [ConvertFiles](https://pydantic.dev/docs/ai/harness/convert-files/) 在本版处理模型不接受的图片字节，按 profile 转 PNG 或 JPEG。不会下载 URL 或缩放超限图片，转换失败会携带原件。`convert-files` 额外需要 `pillow-heif>=1.8.1`，当前锁只有 Pillow。保留[图片校验与 8192 像素边长约束](../core/media.py#L182)、[媒体预算](../core/runtime/media_inputs.py#L15)和[文档提取](../core/adapters/milky/document_parsing.py)。
5. **文档辅助模型有单独的数据与费用问题。** [FileUnderstanding](https://pydantic.dev/docs/ai/capabilities/file-understanding/) 会按模型能力处理不支持的输入，必要时交给另一模型描述。锁定版 `pydantic_ai/capabilities/file_understanding.py:187–224` 会检查 `UsageLimits` 并把返回用量加入 `RunUsage`，但内部调用只传 `parent_instrumentation(ctx)`，未见上述委派传递的发言者 `SpendLimits`。不要仅凭总用量相同就判断周账本已更新。要先确认允许外发的文件范围、下载规则、外发模型、费用与取消语义。现阶段保留本地附件暂存、按需启用的 DeepSeek OCR 和只读文档子代理。

## 其他模块和部署前检查

### 下载与浏览器生命周期

[聊天媒体](../core/adapters/milky/message.py#L95)、[平台附件](../core/adapters/milky/attachments.py#L102)与[引用图片](../core/adapters/milky/reply_context.py#L391)都有 `get` 后取完整内容的路径，状态码处理和日志也不同。建议共用分块读取、实际接收字节上限、响应状态、超时和脱敏错误处理。临时链接可能含授权信息，避免记录完整 URL。保留消息门控后的延迟下载、引用和当轮共用预算、下载顺序及落盘隔离。

先区分平台提供的资源地址、渲染器的外部媒体和供应商返回的下载链接。后两类复用 [PublicFetcher](../core/infrastructure/rendering/markdown_media.py#L95) 的逐跳校验和连接固定，按来源设置不同的限制。Milky 路径先核对部署认可的来源和凭据边界，不能把任意 URL 变成受信任的平台地址，也不能让某一来源的鉴权或网络例外扩展到另一来源。SDK 的模型文件下载器没有这些业务信息。

[雷达抓取](../skills/weather-hazards/tools/radar.py#L71)单独启动 Chromium，可改为 [get_browser](../core/infrastructure/browser_runtime.py#L57) 加独立的浏览器上下文，并在 `finally` 仅关闭自己的上下文。核对并发抓取、超时、渲染任务相互隔离和浏览器重启。不要因此向模型新增交互浏览器工具。

### 两个容器差异

1. **浏览器版本。** [Dockerfile 默认参数](../Dockerfile)和[安装命令](../Dockerfile#L45)以 `1.61.0` 安装 Chromium headless shell，运行时 [uv.lock](../uv.lock#L2230) 是 `1.66.0`。两版浏览器清单分别要求 [1228](https://raw.githubusercontent.com/microsoft/playwright/v1.61.0/packages/playwright-core/browsers.json) 和 [1259](https://raw.githubusercontent.com/microsoft/playwright/v1.66.0/packages/playwright-core/browsers.json)。按 [Playwright 的版本要求](https://playwright.dev/python/docs/docker)默认镜像有找不到浏览器的风险。推荐从依赖构建阶段取得锁定版 CLI 再安装浏览器和系统依赖，消除第二个版本源。保留 `PLAYWRIGHT_BROWSERS_PATH` 与非特权运行用户。
2. **可写目录。** [Compose](../docker-compose.yml#L32)使用只读根目录、单文件可写消息库、只读配置和可写缓存卷。[主库](../core/infrastructure/database/engine.py#L55)启用 [SQLite WAL](https://www.sqlite.org/wal.html)，在同一目录需要能创建或更新 `-wal`、`-shm` 文件。[日报库](../core/adapters/news/scheduler.py#L29)默认位于工作目录，另可通过 `HYPERBOT_NEWS_DB` 指定。应保留只读根目录，为数据库新增独立持久化目录和明确的应用路径配置，核对旧库、备份与恢复。`HYPERBOT_DB_FILE` 当前只决定宿主机绑定源。只读部署应在管理界面明确禁用保存，确需热更新时单独设计最小可写配置目录。

## 后续实施时怎样判断能删旧逻辑

每项先用同样的合成输入对照可见工具、实际模型输入、逻辑请求与实际外呼次数、平台回执和落库结果。不要用真实私聊或付费写入做双路对照。替换不通过时，回退对应模块，不能回放已经发出的平台请求。以下为现有验证入口和建议补的边界。

| 范围 | 现有入口 | 特别核对 |
| --- | --- | --- |
| 收尾和配额 | [周额度](../test/utils/weekly_quota_test.py)、[运行时](../test/integration/pydantic_runtime_test.py) | 强制收尾仍生成工具、文档委派、本周最后一笔跨周、并发提醒、关闭限额与十格查询。 |
| 工具和副作用 | [MCP](../test/utils/mcp_test.py)、[工具失败](../test/utils/agent_tool_errors_test.py)、[平台授权](../test/utils/platform_authorization_test.py)、[媒体](../test/utils/providers/openai_media_platform_test.py) | 取消、定义变化、未知结果、限额最后一个槽、明确拒绝与已受理后断连。 |
| 引文与托管工具 | [引文](../test/utils/agent_citations_test.py)、[OpenAI](../test/integration/openai_hosted_tools_test.py)、[DeepSeek](../test/integration/deepseek_messages_runtime_test.py) | 双来源去重、中文偏移、容器文件、托管工具失败后同一轮降级。 |
| 按需能力与输入 | [技能](../test/integration/skill_tools_runtime_test.py)、[群聊回放](../test/integration/qq_group_replay_runtime_test.py)、[ENS](../test/tools/ens_tools_test.py) | 工具下一请求可见，切换群、重载和续答重新授权，畸形列表不丢其他地点。 |
| 日报和任务 | [日报可靠性](../test/news/test_reliability.py)、[日报调用链](../test/news/test_pipeline_e2e.py)、[Clockwork](../test/plugins/clockwork_test.py) | 不合格初稿仍能修订，摘要来源不伪造，未知投递不补发，自动任务没有新增权限。 |
| 会话与计划 | [私聊续答](../test/integration/private_task_runtime_test.py)、[QQ 持久会话](../test/plugins/qq_sessions_test.py)、[投递](../test/plugins/agent_delivery_test.py) | 本人编号、跨群隔离、过期取消、撤回、零工具恢复、部分送达、自回声与发送后持久化失败。 |
| 部署 | [媒体校验](../test/utils/markdown_media_test.py) | 另需在隔离镜像用空目录核对浏览器启动、只读配置提示、两个数据库的写入与重启。现有单元检查不能代替镜像验证。 |
