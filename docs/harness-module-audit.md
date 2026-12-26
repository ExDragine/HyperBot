# Pydantic AI 与 Harness 逐模块审查

> 下表保留改动前的模块快照。后续实施状态见[当前组件清单](harness-components.md#本轮置换结果)。本轮新增的[文件页去重与回复限制](../utils/agents/harness_compaction.py)及[媒体工件适配](../utils/agents/artifacts.py)不计入基线。

对应代码基线 `0666e10`。决策顺序见[主报告](harness-audit.md)，原生组件和外部库见[组件对照](harness-ecosystem.md)。链接和行号指向本轮实施后的相关位置，可用 `git show 0666e10:文件路径` 查阅改动前的代码。

共覆盖仓库跟踪的 241 个非测试 Python 文件，含插件入口、工具、内部辅助文件和运维脚本。每个文件只有一个主要结论，按该文件最应优先处理的事项归类。表内标明可参考的现有测试，本轮没有运行。前端、提示、技能和部署文件另列，不计入 Python 数量。

- **先修** 表示先解决行为差异或固定版本契约，包含同一问题涉及的多个文件，不能按文件数计算故障数。
- **收敛** 表示可以合并重复映射、简化兼容逻辑或让多条路径共用实现。
- **试点** 表示仅在指定子路径比较新旧行为，结果一致才迁移。
- **复用** 表示已有合适的框架或项目公共实现，继续沿用。
- **保留** 表示本地代码承担必要的业务语义，当前没有等价的整体替代。

| 模块 | 文件 | 先修 | 收敛 | 试点 | 复用 | 保留 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Agent 与 Harness](#agent-与-harness) | 34 | 2 | 9 | 5 | 4 | 14 |
| [QQ 消息入口与回执](#qq-消息入口与回执) | 16 | 0 | 4 | 2 | 2 | 8 |
| [平台契约与身份](#平台契约与身份) | 9 | 0 | 0 | 0 | 1 | 8 |
| [路由与决策](#路由与决策) | 14 | 0 | 5 | 2 | 2 | 5 |
| [供应商与模型](#供应商与模型) | 25 | 3 | 1 | 5 | 5 | 11 |
| [工具与 MCP](#工具与-mcp) | 25 | 1 | 3 | 2 | 2 | 17 |
| [领域技能](#领域技能) | 23 | 1 | 6 | 8 | 3 | 5 |
| [消息库与持久化](#消息库与持久化) | 17 | 0 | 2 | 1 | 2 | 12 |
| [平台事件](#平台事件) | 6 | 0 | 0 | 0 | 1 | 5 |
| [定时任务](#定时任务) | 8 | 0 | 1 | 0 | 1 | 6 |
| [日报](#日报) | 11 | 1 | 3 | 1 | 2 | 4 |
| [媒体与网络](#媒体与网络) | 12 | 0 | 1 | 1 | 2 | 8 |
| [消息编译与渲染](#消息编译与渲染) | 11 | 0 | 1 | 0 | 5 | 5 |
| [配置与 Dashboard](#配置与-dashboard) | 9 | 0 | 2 | 0 | 3 | 4 |
| [命令与外部订阅](#命令与外部订阅) | 11 | 0 | 0 | 0 | 6 | 5 |
| [运维与开发脚本](#运维与开发脚本) | 10 | 0 | 0 | 0 | 3 | 7 |
| **合计** | 241 | 8 | 38 | 27 | 44 | 124 |

另见[提示词与技能清单](#提示词与技能清单)和[前端与运行环境](#前端与运行环境)。

## Agent 与 Harness

入口装配、执行控制、历史、工具、工作区与跨轮恢复。 文件相对 `utils/agents/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:22`](../utils/agents/__init__.py#L22) | 保留 | 包入口 | 延迟导出避免导入工具时构造 Agent。不要用全局单例替换。 |
| [`assistant.py:30`](../utils/agents/assistant.py#L30) | 收敛 | Agent.run + output_type | 保留角色路由。普通辅助请求走 result.output。遍历候选 JSON 的旧入口等日报迁移后再删。 |
| [`capture.py:51`](../utils/agents/capture.py#L51) | 试点 | DecisionModel / 结构化输出 | 对照多题概率与布尔输出。无匹配或拒答继续隐藏捕获工具。候选命中时可能在周额度检查前产生独立决策费用。 |
| [`citations.py:195`](../utils/agents/citations.py#L195) | 试点 | TextPart.citations | 优先读取类型化来源和锚点，保留原始注解回退、位置校验、链接去重与按需编号。 |
| [`cognitive.py:381`](../utils/agents/cognitive.py#L381) | 收敛 | AgentArtifact + FilePart | 与 runtime_gateway 合并重复的媒体类型映射。只接受可信本地回执和原生输出，限制在本轮，保留投递回退。 |
| [`context_tokens.py:79`](../utils/agents/context_tokens.py#L79) | 试点 | Model.count_tokens / 本地分词 | 给 ReportContextUsage 传本地文本计数器做对照。保留最终请求分项和媒体占位，不能假定影响原生压缩阈值。 |
| [`event_agent.py:9`](../utils/agents/event_agent.py#L9) | 保留 | 受限 choice | 只允许管理员规则列出的动作，拒答转 defer。不能接入带群工具的主代理。 |
| [`execution.py:103`](../utils/agents/execution.py#L103) | 保留 | Agent.run(timeout=…) + 外层期限 | 初始化、等待工作区及提取工件也可能超时。保留错误码、取消统计及无整轮重试。 |
| [`group_turn.py:77`](../utils/agents/group_turn.py#L77) | 保留 | GroupRun + Permissions | 保留机器人、群号和成员边界。只读集合还影响未点名群聊的候选工具，应把普通查阅、账户信息与文件外发分别授权。 |
| [`harness_controls.py:185`](../utils/agents/harness_controls.py#L185) | 复用 | SpendLimits / ToolOutputLimits / WrapUpAtLimits | 继续按入口挂载。周额度事件只生成提醒候选，QQ 确认送达后再申请提醒锁。文件版本复核不可省。 |
| [`harness_skills.py:97`](../utils/agents/harness_skills.py#L97) | 收敛 | Skills + Capability | 纯说明技能有二次解析，但已缓存清单字节。工具声明仍与实时注册对象取交集，同批调用不提前授权。 |
| [`harness_workspace.py:159`](../utils/agents/harness_workspace.py#L159) | 保留 | WorkspaceBackend + FileMemoryStore | 技能只读、撤回路径、群笔记隔离及原子替换不等同于单目录工作区。保留版本冲突检查。 |
| [`inputs.py:75`](../utils/agents/inputs.py#L75) | 试点 | BinaryContent / FileUnderstanding | 先统一文本和二进制输入。自动描述媒体会增加模型调用，必须显式授权并计量。 |
| [`media_inputs.py:15`](../utils/agents/media_inputs.py#L15) | 保留 | InlineMediaBudget | 每次准备供应商视图都限制图片数及字节。后续工具回执也消耗预算，不能只管第一条输入。 |
| [`message_envelope.py:164`](../utils/agents/message_envelope.py#L164) | 保留 | QQ 消息信封 | 发言人、附件索引、正文、引用及图片占位有顺序关系。原生 ModelRequest 不提供可信 QQ 身份。 |
| [`neutral_core.py:213`](../utils/agents/neutral_core.py#L213) | 收敛 | AgentRuntimeRequest / AgentResponse | 保留首段引用语义和错误码。复用一个媒体映射入口，避免透传 reasoning。 |
| [`private_turn.py:35`](../utils/agents/private_turn.py#L35) | 保留 | 受限 scope | 保留前台私聊与定时私聊的不同授权。定时任务声明中无 planning，但装配时仅检查群聊，私聊定时任务会额外挂上本轮计划。 |
| [`progress.py:33`](../utils/agents/progress.py#L33) | 试点 | on_event / ProcessEventStream | 将观测通知与工具拦截分开，隔离 reporter 异常。QQ 默认仍不发过程通知。 |
| [`prompts.py:78`](../utils/agents/prompts.py#L78) | 复用 | Agent.instructions | 沿用按配置版本装配，保留各入口人设、固定技能与实际可用追问条件。 |
| [`pydantic_auxiliary.py:111`](../utils/agents/pydantic_auxiliary.py#L111) | 收敛 | NativeOutput / ToolOutput / PromptedOutput / TextOutput | 集中选择结构化输出，校验前保持单次分类预算。仅兼容路由保留手动文本解析。 |
| [`pydantic_messages.py:139`](../utils/agents/pydantic_messages.py#L139) | 收敛 | 原生工具对象 | 让供应商适配层直接产出工具实例，逐步消除 type 字典二次转换。保留受信任回执与签名。 |
| [`pydantic_runtime.py:460`](../utils/agents/pydantic_runtime.py#L460) | 先修 | after_model_request | 收尾违规时先让 SDK 看到计量结果，再阻止工具执行。保留压缩后裁剪、尝试上限及恢复禁用工具。 |
| [`pydantic_tools.py:161`](../utils/agents/pydantic_tools.py#L161) | 收敛 | Tool + RunContext + ToolReturn | 从无副作用的工具先迁移。新签名直接取 ctx.deps，不能绕过错误脱敏、回执认证和重试计数。 |
| [`qq_tasks.py:253`](../utils/agents/qq_tasks.py#L253) | 复用 | AskUser / StepPersistence / ConversationStore | 已用步骤与会话存储，默认含媒体外置。保留身份、撤回、编号和未决副作用拦截。inspect_recovery 只适合诊断。 |
| [`qq_turn.py:24`](../utils/agents/qq_turn.py#L24) | 保留 | ContextVar + deps | 绑定前台与受限入口，核实用户和群身份，正确恢复嵌套作用域。 |
| [`runtime.py:66`](../utils/agents/runtime.py#L66) | 保留 | 按键串行与 deadline | 模型并发限制无法保证 QQ 会话保序、排队取消及投递锁顺序。 |
| [`runtime_gateway.py:257`](../utils/agents/runtime_gateway.py#L257) | 收敛 | AgentResult 兼容层 | 逐步清理旧 uni_messages 和媒体别名，先查定时任务、日报和注入式调用方。保留结构化错误码。 |
| [`session_context.py:173`](../utils/agents/session_context.py#L173) | 保留 | Conversation + SessionWindow | 引用优先、完整轮次裁剪、历史预算及当前输入预留独立于 SDK 压缩。保留送达过滤。 |
| [`subagents/__init__.py:1`](../utils/agents/subagents/__init__.py#L1) | 保留 | 文档代理导出 | 保留最薄接口，导入包不提前建立模型。 |
| [`subagents/document.py:11`](../utils/agents/subagents/document.py#L11) | 复用 | SubAgent(read_only=True) | 仅本轮文件工具、独立 6 次请求和 8 次工具预算。主代理负责追问，禁用后台和继承业务工具。 |
| [`tool_errors.py:110`](../utils/agents/tool_errors.py#L110) | 先修 | UsageLimits + 预留计数适配 | 保持 SDK 私有 reserved_tool_calls 只在一处使用，升级前核对同批预留。保留 Retry-After，写失败不自动重放。 |
| [`transcript.py:8`](../utils/agents/transcript.py#L8) | 收敛 | ModelMessage 的投递投影 | 只保留平台所需字段及本地回执，不从投递对象反建被压缩的模型历史。 |
| [`usage.py:26`](../utils/agents/usage.py#L26) | 保留 | RunUsage + 逐尝试观测 | 区分供应商尝试、SDK 请求和逻辑工具。校对缺报及调用被拒绝时的账本，不以估算代替实报。 |
| [`workspace.py:17`](../utils/agents/workspace.py#L17) | 保留 | 应用目录准备 | 保留目录检查、旧 SOUL 文件兼容和编码恢复。群笔记单独挂载。 |

验证参考可查 [`pydantic_runtime_test.py`](../test/integration/pydantic_runtime_test.py)、[`agent_controls_test.py`](../test/integration/agent_controls_test.py)、[`private_task_runtime_test.py`](../test/integration/private_task_runtime_test.py)、[`skill_tools_runtime_test.py`](../test/integration/skill_tools_runtime_test.py)、[`weekly_quota_test.py`](../test/utils/weekly_quota_test.py)、[`agent_citations_test.py`](../test/utils/agent_citations_test.py)。

## QQ 消息入口与回执

从触发与撤回到投递结算。 文件相对 `plugins/agent/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:1`](../plugins/agent/__init__.py#L1) | 保留 | NoneBot 插件入口 | 只在插件加载时注册，不能因引入常驻 Agent 而在普通导入中启动事件监听。 |
| [`adapters/__init__.py:1`](../plugins/agent/adapters/__init__.py#L1) | 保留 | 平台接口导出 | 导入适配器保持纯净，避免离线脚本与测试触发 matcher。 |
| [`adapters/qq.py:604`](../plugins/agent/adapters/qq.py#L604) | 收敛 | Toolset / DeliveryReceipt | 可拆出媒体与工具投影，保留按账号和会话读写、工件→正文→引用顺序、部分送达及文本回执索引。 |
| [`attachments.py:102`](../plugins/agent/attachments.py#L102) | 收敛 | 受限下载器 + 工作区 | 先把整包读取改为共用有界下载，再给 SDK 文件引用。保留 Milky 链接获取、路径独占创建、入库失败清理及取消保护。 |
| [`document_parsing.py:47`](../plugins/agent/document_parsing.py#L47) | 试点 | 本地文档提取 / 现有 OCR | ConvertFiles 只转图片。可离线比较有文本层的 PDF 或 Office 文档提取，保留 OCR 开关、页码、字符总额、超时和原件。 |
| [`gateway.py:148`](../plugins/agent/gateway.py#L148) | 试点 | DecisionModel | 适合先验证单题概率。保留访问策略、活跃群跳过、冷却预占和失败静默，媒体下载仍在门控之后。 |
| [`group_channel.py:42`](../plugins/agent/group_channel.py#L42) | 保留 | 群聊队列 | 点名、提及他人、撤回竞争和按机器人与群串行由 QQ 入口判定，通用并发限制无法表达。 |
| [`handlers.py:1042`](../plugins/agent/handlers.py#L1042) | 保留 | 平台单轮编排 | 保留先存触发、补归一化、门控后下载与独立结算。低额度提醒只在确认送达后另发，结果不明保留锁。 |
| [`historical_attachments.py:117`](../plugins/agent/historical_attachments.py#L117) | 保留 | 按需附件读取 | 保留撤回复核、发言来源、段索引、数量限制与缺失时刷新，不能交给自动文件扫描。 |
| [`message_normalizer.py:53`](../plugins/agent/message_normalizer.py#L53) | 收敛 | QQ 消息归一化 | 转发的深度与节点规则可和引用解析共用。派生消息、原文顺序、失败标志继续供搜索与重建使用。 |
| [`monitoring.py:50`](../plugins/agent/monitoring.py#L50) | 复用 | Logfire / OpenTelemetry | 已关闭正文、二进制、请求参数和历史采集。只聚合确实发出的调用，保留运行 ID 关联及失败降级。 |
| [`private_account.py:13`](../plugins/agent/private_account.py#L13) | 复用 | ArtifactScanner | 私聊任务已有凭据模式筛查，保留 bot 在线、自发限制和访问策略。扫描命中或未命中都不单独决定授权。 |
| [`qq_conversation.py:92`](../plugins/agent/qq_conversation.py#L92) | 保留 | QQ 轮次与 Conversation | 新轮次核验身份，群续答复核来源。保留主动回复额度静默、发送前文件版本核验、已送达后才清恢复标记。 |
| [`reply_context.py:756`](../plugins/agent/reply_context.py#L756) | 收敛 | 引用归一化 | 与当前消息共用转发限额和段解析，保留机器人、私聊对端、撤回核验及完整缓存与部分缓存的区别。 |
| [`session_admission.py:55`](../plugins/agent/session_admission.py#L55) | 保留 | QQ 排队与取消 | 同成员保序，按序号和相关来源取消、释放后唤醒下一项。保留群级串行之外的这层约束。 |
| [`storage.py:8`](../plugins/agent/storage.py#L8) | 保留 | 共享消息库 | 使用启动时绑定的数据库，工具单独开库会破坏同一轮的身份与事务边界。 |

验证参考可查 [`agent_delivery_test.py`](../test/plugins/agent_delivery_test.py)、[`agent_group_test.py`](../test/plugins/agent_group_test.py)、[`qq_group_replay_runtime_test.py`](../test/integration/qq_group_replay_runtime_test.py)、[`qq_session_runtime_test.py`](../test/integration/qq_session_runtime_test.py)、[`agent_monitoring_test.py`](../test/plugins/agent_monitoring_test.py)。

## 平台契约与身份

平台事实与模型视图是两类不同的数据。 文件相对 `utils/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`agent_context.py:14`](../utils/agent_context.py#L14) | 复用 | RunContext.deps | 不可变身份和挂载继续作为 deps，动态消息、工件和控制标记留在轮次状态。 |
| [`agent_orchestration.py:262`](../utils/agent_orchestration.py#L262) | 保留 | ConversationOrchestrator | 原生运行可结束于未送达状态。保留部分送达、正文单独确认、历史写失败和禁止自动重发逻辑。 |
| [`agent_protocol/__init__.py:1`](../utils/agent_protocol/__init__.py#L1) | 保留 | 平台契约导出 | 维持工具、历史与投递端口的轻量入口，平台层无须依赖 SDK 私有类型。 |
| [`agent_protocol/identity.py:9`](../utils/agent_protocol/identity.py#L9) | 保留 | workspace key | 保留可读旧键和异常值散列策略。工作区名不能由模型或任意 conversation_id 直接指定。 |
| [`agent_protocol/models.py:211`](../utils/agent_protocol/models.py#L211) | 保留 | 平台值对象 | 引用、提及、投递状态与文本回执属于平台事实。仅模型视图中的重复消息类型适合收敛。 |
| [`agent_protocol/ports.py:65`](../utils/agent_protocol/ports.py#L65) | 保留 | 平台端口 | 保留历史、门控、调用、发送和选工具的依赖方向。SDK 仅实现模型与工具层。 |
| [`attachment_refs.py:48`](../utils/attachment_refs.py#L48) | 保留 | 附件索引 | 保留段位置与后补记录去重，避免同一附件的旧记录重复进入预算。 |
| [`delivery.py:7`](../utils/delivery.py#L7) | 保留 | 投递结果 | 多段消息汇总应保留部分成功和不确定状态，不能折叠成 Agent 输出是否有值。 |
| [`platform_authorization.py:10`](../utils/platform_authorization.py#L10) | 保留 | 平台授权 | QQ 超级用户资格来自当前身份和配置，工具可见性、审批或模型选择均不可替代。 |

验证参考可查 [`agent_protocol_test.py`](../test/utils/agent_protocol_test.py)、[`agent_orchestration_test.py`](../test/utils/agent_orchestration_test.py)、[`agent_platform_boundary_test.py`](../test/utils/agent_platform_boundary_test.py)、[`platform_authorization_test.py`](../test/utils/platform_authorization_test.py)。

## 路由与决策

目录声明、供应商选择、决策与辅助模型。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`models/__init__.py:1`](../models/__init__.py#L1) | 保留 | 本地模型目录 | 继续导出目录与类型，避免导入时创建网络客户端。 |
| [`models/catalog.py:189`](../models/catalog.py#L189) | 保留 | ModelProfile 辅助 | 别名、展示名、离线快照和唯一匹配仍有价值。协议支持项可与 SDK profile 做差异检查，未知型号保守降级。 |
| [`models/types.py:64`](../models/types.py#L64) | 收敛 | ModelProfile + 本地能力 | 区分业务授权、协议能力和展示字段。并行调用能力不能推导出工具流式输出能力。 |
| [`utils/decision/__init__.py:1`](../utils/decision/__init__.py#L1) | 保留 | DecisionProvider | 向网关和捕获意图暴露统一协议，SDK 供应商类型留在适配器。 |
| [`utils/decision/llm.py:46`](../utils/decision/llm.py#L46) | 试点 | DecisionModel / Agent 输出 | 先迁显式启用原生决策的路径。兼容路由指定 text_json，切换 schema 会改变请求和重试成本。 |
| [`utils/decision/models.py:14`](../utils/decision/models.py#L14) | 试点 | DecisionRequest / DecisionResponse | 可复用 SDK 的问题与用量类型，但业务还要表示逐题拒答、延迟和来源，先加转换层。 |
| [`utils/decision/reply_gate.py:63`](../utils/decision/reply_gate.py#L63) | 保留 | 本地概率门控 | 保留严格大于阈值、拒答静默和受限历史。不可把模型布尔输出当作同语义概率。 |
| [`utils/decision/validation.py:42`](../utils/decision/validation.py#L42) | 保留 | Pydantic 判别联合 | 通用 LLM 和原生后端都须验证题号全集、概率、选项、拒答。可用类型校验替代单字段检查，保留跨题约束。 |
| [`utils/decision_llm.py:1`](../utils/decision_llm.py#L1) | 收敛 | DecisionLLM | 当前为转导出。待迁移内部调用后把实现移来，旧 Signal 名字只做兼容导出。 |
| [`utils/harness_profiles.py:7`](../utils/harness_profiles.py#L7) | 复用 | DetectLoops / ToolBudgets | 复用循环检测与预算工厂。只读例外还含已下线的 private_task_status，清理该名字，防止同名外部工具得到例外。 |
| [`utils/llm_factory.py:253`](../utils/llm_factory.py#L253) | 收敛 | ModelProfile / ModelSettings | 去掉无消费者的平铺字段，统一生成强类型设置。保留协议、端点、显式开关和目录交集，不能仅凭模型前缀放权。 |
| [`utils/reverse_geocode.py:38`](../utils/reverse_geocode.py#L38) | 复用 | run_auxiliary | 已复用无工具的辅助入口，保留坐标格式化、描述裁剪和失败回退。 |
| [`utils/signal_llm.py:12`](../utils/signal_llm.py#L12) | 收敛 | run_auxiliary | 保留旧入口的请求标签与附加参数，逐个迁移 capture 调用，清理重复组装。 |
| [`utils/structured_llm.py:43`](../utils/structured_llm.py#L43) | 收敛 | TextOutput / PromptedOutput | 仅容错文本路由需要手动提取。严格输出直接校验模型，别在解析失败后自动另发请求。 |

验证参考可查 [`catalog_test.py`](../test/models/catalog_test.py)、[`llm_factory_test.py`](../test/utils/llm_factory_test.py)、[`decision_validation_test.py`](../test/utils/decision_validation_test.py)、[`openai_decisions_test.py`](../test/utils/openai_decisions_test.py)、[`pydantic_auxiliary_test.py`](../test/integration/pydantic_auxiliary_test.py)。

## 供应商与模型

分开检查官方协议、兼容网关、托管工具及独立的媒体接口。 文件相对 `utils/providers/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:102`](../utils/providers/__init__.py#L102) | 保留 | Provider 注册表 | 保留按协议找适配器、按官方地址再选语义的两级分派，不能把兼容网关提升为官方服务。 |
| [`anthropic/__init__.py:23`](../utils/providers/anthropic/__init__.py#L23) | 试点 | AnthropicModelSettings / 缓存 | 固定前缀可评估原生缓存设置，现有顶层 cache_control、结构化方法和第三方 Messages 限制需分别比对。 |
| [`base.py:41`](../utils/providers/base.py#L41) | 保留 | Route + Provider | 保留 HTTPS 主机和路径核验、角色配置。协议对象可以只持有路由与强类型 SDK 设置。 |
| [`deepseek/__init__.py:1`](../utils/providers/deepseek/__init__.py#L1) | 保留 | 供应商包入口 | 保持轻量导出，不在模块初始化时注册工具或打开客户端。 |
| [`deepseek/agent_web.py:93`](../utils/providers/deepseek/agent_web.py#L93) | 保留 | RetryModelRequest | 有条件移除失败托管工具再请求。保留三种编码的无效结果判定，不得改用整轮重放或自动换供应商。 |
| [`deepseek/balance.py:12`](../utils/providers/deepseek/balance.py#L12) | 保留 | 余额服务 | 查询账户余额走供应商专用 API。检查端点回退是否仍匹配配置凭据，避免与用户 token 周额度混淆。 |
| [`deepseek/chat.py:64`](../utils/providers/deepseek/chat.py#L64) | 复用 | DeepSeekChatModel / DeepSeekResponsesModel | 两条路由已有原生模型，第三条 Messages 需单独处理。保留官方 Flash 资格和用户、推理、搜索开关。 |
| [`deepseek/constants.py:1`](../utils/providers/deepseek/constants.py#L1) | 保留 | 默认端点常量 | 独立服务地址与协议默认值用于路由识别，不能从模型名或聊天网关直接推导。 |
| [`deepseek/media.py:39`](../utils/providers/deepseek/media.py#L39) | 保留 | ASR / TTS / OCR | 独立鉴权、端点、文件类型与错误码有差异。没有核实能对接这三条协议的通用 SDK 实现。 |
| [`deepseek/pydantic_messages.py:24`](../utils/providers/deepseek/pydantic_messages.py#L24) | 先修 | AnthropicModel 私有钩子 | 目前依赖两个内部编解码入口。锁定签名、块顺序、工具 ID、HTTP 成功内的错误与截史重放契约，再评估升级。 |
| [`deepseek/tools/__init__.py:9`](../utils/providers/deepseek/tools/__init__.py#L9) | 复用 | 工具元数据 | 继续集中声明余额和 OCR 工具。只读身份与允许重复计费需要分别建模。 |
| [`deepseek/tools/balance.py:31`](../utils/providers/deepseek/tools/balance.py#L31) | 试点 | Tool + ToolFailed | 该工具无身份参数，读取运营账户余额。先明确可见入口，再迁原生 Tool 并保留稳定错误类别。不能当作个人额度查询。 |
| [`deepseek/tools/ocr.py:16`](../utils/providers/deepseek/tools/ocr.py#L16) | 保留 | 工作区文件工具 | 保留虚拟路径核验。手动 OCR 会整文件读取并外发，单独核对明确请求、允许来源、字节和总期限，不假定继承自动 OCR 配置。 |
| [`deepseek/web.py:123`](../utils/providers/deepseek/web.py#L123) | 保留 | 独立搜索接口 | 独立凭据、排队、限流、正文落盘与结果裁剪超出原生联网工具。统一 managed 与外部调用的重试计数。 |
| [`google/__init__.py:11`](../utils/providers/google/__init__.py#L11) | 复用 | GoogleModel / NativeOutput | 已有原生协议。保留 generate_content 和 schema 默认值，验证多模态角色及不可用参数。 |
| [`openai/__init__.py:91`](../utils/providers/openai/__init__.py#L91) | 保留 | 原生工具与 ModelProfile | 按目录、官方地址、显式配置和工作区筛选向量库、绘图、代码工具。SDK 能力声明不能代替授权。 |
| [`openai/audio.py:79`](../utils/providers/openai/audio.py#L79) | 试点 | Transcriber | 优先迁移官方非流式转写的请求与解码，复用已校验客户端和 WAV。保留时长、大小、空结果、错误码和实时合成。 |
| [`openai/client.py:19`](../utils/providers/openai/client.py#L19) | 复用 | AsyncOpenAI | 复用官方端点和密钥检查、禁重定向、零重试客户端，可注入原生转写模型。兼容网关另建客户端。 |
| [`openai/decisions.py:62`](../utils/providers/openai/decisions.py#L62) | 试点 | OpenAIDecisionsModel | 适合单题。先处理拒答映射、输入形式、题数上限、分数标签和答案校验严格度，再缩减手写协议。 |
| [`openai/hosted_tools.py:111`](../utils/providers/openai/hosted_tools.py#L111) | 保留 | NativeToolReturnPart / FilePart | 能从结构化段读取的先复用，容器引用仍需限量下载和本轮确认。绘图准入不得因换接口而失效。 |
| [`openai/images.py:224`](../utils/providers/openai/images.py#L224) | 先修 | ImageGenerator | 先明确生成与编辑客户端重试。通用静图可试 SDK，保留标注图、多帧、代理改写和 URL 下载路径。 |
| [`openai/platform.py:89`](../utils/providers/openai/platform.py#L89) | 试点 | Embedder / Batch | 若增加跨供应商嵌入再用 Embedder。现有运维 API 暴露原生对象，批次、后台响应和内容审核仍归管理脚本。 |
| [`openai/videos.py:127`](../utils/providers/openai/videos.py#L127) | 先修 | 网关客户端 | 明确创建与编辑的重试上限，和只读轮询分开。保留端点不支持才降级、超时、下载校验与大小上限。 |
| [`pydantic_models.py:34`](../utils/providers/pydantic_models.py#L34) | 复用 | 原生 Model / Provider | 四类协议已用 SDK。进一步拆分各模型的类型化设置，保留显式凭据隔离、Responses 存储策略和 DeepSeek 开关。 |
| [`web_search.py:10`](../utils/providers/web_search.py#L10) | 收敛 | WebSearchTool / WebFetchTool | 原生声明直接传给请求。仅保留本地候选筛选、提示和按端点的降级状态，逐步移除字典往返。 |

验证参考可查 [`pydantic_providers_test.py`](../test/integration/pydantic_providers_test.py)、[`deepseek_messages_runtime_test.py`](../test/integration/deepseek_messages_runtime_test.py)、[`openai_hosted_tools_test.py`](../test/integration/openai_hosted_tools_test.py)、[`paint_service_runtime_test.py`](../test/integration/paint_service_runtime_test.py)、[`speech_runtime_test.py`](../test/integration/speech_runtime_test.py)。

## 工具与 MCP

静态注册、工具执行与直接调用的授权边界。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`tools/__init__.py:183`](../tools/__init__.py#L183) | 收敛 | FunctionToolset.filtered | 可以在已授权快照上过滤公开集合，保留注册对象身份与缺失策略即拒绝的检查。当前原生 Tool 不会进入 ToolSpec 只读分支。 |
| [`tools/adapter.py:43`](../tools/adapter.py#L43) | 试点 | RunContext / ToolReturn | 把本人额度查询作为零业务参数试点，保留账号校验、点名限制与十格格式。分清延期媒体工件和即时上传或提及。 |
| [`tools/deepseek_search.py:20`](../tools/deepseek_search.py#L20) | 复用 | 本地 Tool | 维持搜索与抓取各自的结果格式、工作区落盘和受管重试。托管工具可用时不要重复列出。 |
| [`tools/mcp_client.py:139`](../tools/mcp_client.py#L139) | 保留 | MCPToolset / FastMCP | 保留配置权限校验、逐服务发现隔离、撤销过滤与重名优先级。直接调用也要检查同名服务的选取。 |
| [`tools/memory.py:73`](../tools/memory.py#L73) | 保留 | 受限历史查询 | 继续绑定本机器人和当前群或私聊对端，保留时间、发言人和撤回过滤。不能直接暴露步骤日志供搜索。 |
| [`tools/milky_file.py:28`](../tools/milky_file.py#L28) | 保留 | Milky 文件能力 | 虚拟路径、文件名和 URI 需单独校验，管理动作复核群权限，变更失败不可自动重放。 |
| [`tools/milky_friend.py:39`](../tools/milky_friend.py#L39) | 保留 | Milky 好友动作 | 好友请求处理与删除继续复核所有者。只读请求列表与点赞、戳一戳的副作用分开登记。 |
| [`tools/milky_group.py:31`](../tools/milky_group.py#L31) | 保留 | 群管理员复核 | 保留当前群、当轮角色和 no_cache 实时复核。Guardrails、AskUser 与模型审批均不授予群权限。 |
| [`tools/milky_message.py:122`](../tools/milky_message.py#L122) | 保留 | 消息查询与投递 | 获取历史附件复用撤回检查。直接发送、撤回、已读和自动最终投递分别结算，不重放不确定的写入。 |
| [`tools/milky_system.py:144`](../tools/milky_system.py#L144) | 保留 | 机器人所有者检查 | 账号资料、置顶和敏感读取需本人权限。普通资料查询与敏感读取不能合并到同一通用查询策略。 |
| [`tools/paint.py:21`](../tools/paint.py#L21) | 保留 | ImageGenerationTool / 本地绘图 | 入口继续执行权限、限流与参考图检查。SDK 可替换后端，不得绕开编辑缺图失败与单次工件发送。 |
| [`tools/reminder.py:24`](../tools/reminder.py#L24) | 复用 | Clockwork 任务入口 | 共享注册路径、北京时间与未来时间限制，持续提醒有持久所有者，不能改作单轮计时器。 |
| [`tools/scheduled_task.py:54`](../tools/scheduled_task.py#L54) | 保留 | 定时任务所有权 | 保留机器人、目标可达性和本人任务筛选。查询返回的 ToolResult 包含模板快照，改成纯文本会同时影响渲染与只读分类。 |
| [`tools/speech.py:20`](../tools/speech.py#L20) | 保留 | ToolReturn + 语音工件 | 保留开关、限额、错误码和合成标签。转写接口不负责 TTS。 |
| [`tools/video.py:35`](../tools/video.py#L35) | 保留 | ToolReturn + 视频工件 | 保留当前输入优先、缺参考媒体失败、限流和单次投递，网关轮询留给服务层。 |
| [`tools/webpage_recording.py:14`](../tools/webpage_recording.py#L14) | 保留 | 受限 Playwright | 保留显式录屏意图、录制时长控制及超时返回静态截图。通用浏览代理会扩大操作范围。 |
| [`tools/webpage_screenshot.py:17`](../tools/webpage_screenshot.py#L17) | 保留 | 受限 Playwright | 保留截屏意图、选择器和视觉模型回传条件，不能默认公开交互式浏览器。 |
| [`utils/mcp.py:104`](../utils/mcp.py#L104) | 先修 | MCPToolset.process_tool_call | 普通 MCP 按工具名推断可重试。绑定管理员授权、服务、定义、只读注解与任务模式，未知操作结果禁止重放。 |
| [`utils/milky_errors.py:72`](../utils/milky_errors.py#L72) | 保留 | 异常脱敏 | 保留平台状态码、返回码、参数脱敏和长度上限，工具汇报只暴露可纠正信息。 |
| [`utils/milky_tools.py:58`](../utils/milky_tools.py#L58) | 保留 | 平台与路径解析 | 保留账号在线检查、场景、挂载根和禁用路径，统一与工作区的解析样例，不允许模型声明身份。 |
| [`utils/progress_messages.py:221`](../utils/progress_messages.py#L221) | 收敛 | SDK 事件映射 | 保留非 QQ 入口的可读短语。当前内置子代理仅 document-agent，另三个代码代理标签先核对外部调用方。QQ 不发送进度。 |
| [`utils/task_list_reply.py:46`](../utils/task_list_reply.py#L46) | 保留 | A2UI + 工具快照 | 仅使用当前用户输入之后成功的任务查询回执，保留纯文本兜底。不可由模型重写任务 ID 或状态。 |
| [`utils/tool_helpers.py:16`](../utils/tool_helpers.py#L16) | 试点 | RunContext + BinaryContent | 优先将已筛选的媒体引用传给工具，禁止直接扫描原生历史替代最新用户消息与预算筛选。 |
| [`utils/tool_registry.py:100`](../utils/tool_registry.py#L100) | 收敛 | Tool / ToolDefinition | 保留来源、写操作和敏感读策略，逐步替换反射签名及返回类型推断。失败带 cause 的语义不能丢。 |
| [`utils/tool_rendering.py:28`](../utils/tool_rendering.py#L28) | 保留 | Jinja2 | 共用本地模板和样式加载，交给 UI 层处理，工具调用框架不承担图片排版。 |

验证参考可查 [`mcp_test.py`](../test/utils/mcp_test.py)、[`adapter_test.py`](../test/tools/adapter_test.py)、[`agent_tool_errors_test.py`](../test/utils/agent_tool_errors_test.py)、[`milky_group_test.py`](../test/tools/milky_group_test.py)、[`milky_file_test.py`](../test/tools/milky_file_test.py)、[`milky_system_test.py`](../test/tools/milky_system_test.py)。

## 领域技能

审查数据源、输入校验、工件与失败语义。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`skills/astronomy/tools/comet.py:7`](../skills/astronomy/tools/comet.py#L7) | 试点 | RunContext / Tool | 纯文本查询适合作为无平台身份依赖的第二个样例，保留 HTTP 错误原因、亮度字段和列表输出。 |
| [`skills/astronomy/tools/heavens_above.py:7`](../skills/astronomy/tools/heavens_above.py#L7) | 收敛 | ToolReturn.metadata | 复用图像工件构造，确认下载状态、大小和图像格式后再交付，不能仅凭非空响应判断成功。 |
| [`skills/astronomy/tools/rocket.py:11`](../skills/astronomy/tools/rocket.py#L11) | 试点 | Pydantic 数据模型 | 校验发射窗口、结果时间与字段缺失，保留时区换算和本地格式化。无需为结构化 HTTP 数据增加模型请求。 |
| [`skills/divination/tools/_iching_reader.py:76`](../skills/divination/tools/_iching_reader.py#L76) | 保留 | 本地计算 | 索引、卦象推导、变爻和排版是领域算法。恢复时使用原始结果，随机起卦不得自动再做一次。 |
| [`skills/divination/tools/iching.py:32`](../skills/divination/tools/iching.py#L32) | 试点 | Literal / args_validator | 把方法及关联参数约束移入工具参数校验，索引与已有错误提示继续复用。 |
| [`skills/divination/tools/tarot.py:177`](../skills/divination/tools/tarot.py#L177) | 试点 | 条件校验 | 预设牌阵与自定义张数约束适合类型化。只对输入纠正，结果已生成时不能把随机抽牌当作可重放读取。 |
| [`skills/ens-weather/tools/ens_normal.py:313`](../skills/ens-weather/tools/ens_normal.py#L313) | 先修 | TypeAdapter / BaseModel | queries 允许无元素约束的列表与 JSON，逐项调用 get 在 try 之前。统一校验 1 至 3 个结构化对象，再保留逐地点容错。 |
| [`skills/ens-weather/tools/ens_professional.py:194`](../skills/ens-weather/tools/ens_professional.py#L194) | 保留 | 原文门控 + 类型校验 | 保留 vep 的显式原文检查，产品、缩放和场景联动可由参数模型表达。加载技能不授予专业模式。 |
| [`skills/nrc-game/tools/NRCeggs_details.py:161`](../skills/nrc-game/tools/NRCeggs_details.py#L161) | 试点 | TypeAdapter | 外部响应先归一化为蛋尺寸、概率和分组，再共用文字与图片投影，保留无匹配与服务失败差异。 |
| [`skills/nrc-game/tools/NRCeggs_groups.py:109`](../skills/nrc-game/tools/NRCeggs_groups.py#L109) | 收敛 | 共用查询模型 | 单宠、双宠和分组查询可共用已校验的精灵记录，保留交集与名称歧义处理。 |
| [`skills/nrc-game/tools/NRCevent_calendar.py:20`](../skills/nrc-game/tools/NRCevent_calendar.py#L20) | 保留 | Playwright 固定流程 | 使用固定导航及截图，保留页面释放和元素缺失提示。无需向主模型开放浏览器控制。 |
| [`skills/nrc-game/tools/NRCmerchant_current.py:120`](../skills/nrc-game/tools/NRCmerchant_current.py#L120) | 试点 | Pydantic 别名 / 转换 | 主、备源经同一类型校验，继续保留优先级、字段映射、空结果和来源标记。 |
| [`skills/space-weather/tools/aurora.py:10`](../skills/space-weather/tools/aurora.py#L10) | 收敛 | 图像工件 | 构造远端图像引用不代表已下载或已送达。统一用待发送回执，由 QQ 发送器结算。 |
| [`skills/space-weather/tools/mars_weather.py:8`](../skills/space-weather/tools/mars_weather.py#L8) | 复用 | 文本工具 | 保留固定端点与本地数据提取，可跟彗星工具共用只读失败策略，避免按 URL 任意抓取。 |
| [`skills/space-weather/tools/space_weather.py:44`](../skills/space-weather/tools/space_weather.py#L44) | 收敛 | 类型化观测数据 | 磁场、等离子体和指数的时间与缺测规则留在业务层。共用有界读取、图片和多图回执。 |
| [`skills/weather-hazards/tools/earthquake.py:64`](../skills/weather-hazards/tools/earthquake.py#L64) | 试点 | TypeAdapter | 分别校验两种震情响应，同一展示层格式化。主动订阅和按需查询仍分开。 |
| [`skills/weather-hazards/tools/radar.py:63`](../skills/weather-hazards/tools/radar.py#L63) | 收敛 | 共享 browser_runtime | 地区列表只格式化静态数据，适合首个同步 Tool 试点。雷达页面另起 Chromium，改用共享进程和独立上下文。 |
| [`skills/weather-hazards/tools/satellite.py:104`](../skills/weather-hazards/tools/satellite.py#L104) | 收敛 | Literal / 枚举 | Literal 与 str 联合仍接受任意字符串。先确认兼容产品及时长集合，再收紧工具 schema 并限制视频读取。 |
| [`skills/weather-hazards/tools/typhoon.py:321`](../skills/weather-hazards/tools/typhoon.py#L321) | 保留 | 结构化数据与浏览器渲染 | 路径、预报机构、登陆摘要与叠图是专业逻辑。可共用页面隔离与资源限额，避免模型重新生成轨迹。 |
| [`skills/weather-hazards/tools/wind_map.py:6`](../skills/weather-hazards/tools/wind_map.py#L6) | 试点 | Literal / 枚举 | 允许的产品来源已经是固定映射，可由同一数据生成参数选择，继续交付受信工件。 |
| [`utils/ens_common.py:57`](../utils/ens_common.py#L57) | 复用 | ENS 公共组件 | 普通与专业路径已共用 URL、等待和坐标规则，不交给通用浏览器代理推断。 |
| [`utils/ens_gate.py:5`](../utils/ens_gate.py#L5) | 保留 | ContextVar | vep 从原始输入进入轮次。若并入依赖，必须证明原身份来源和异步任务隔离一致。 |
| [`utils/nrc_eggs.py:38`](../utils/nrc_eggs.py#L38) | 复用 | 确定性映射 | 分组 ID、名称和配色应共用，和 Agent 生命周期无关。 |

验证参考可查 [`domain_tool_contracts_test.py`](../test/tools/domain_tool_contracts_test.py)、[`ens_tools_test.py`](../test/tools/ens_tools_test.py)、[`image_and_weather_tools_test.py`](../test/tools/image_and_weather_tools_test.py)、[`space_weather_tools_test.py`](../test/tools/space_weather_tools_test.py)、[`divination_tools_test.py`](../test/tools/divination_tools_test.py)。

## 消息库与持久化

以投递事实、平台范围与业务事务作为判断依据。 文件相对 `utils/database/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:27`](../utils/database/__init__.py#L27) | 保留 | 存储接口导出 | 稳定旧导入与按调用取引擎的行为。无需为了换 Agent API 重组数据库包。 |
| [`attachments.py:78`](../utils/database/attachments.py#L78) | 保留 | 文件与数据库一致性 | 原子安装、失败回滚、取消等待提交及过期清理属于本地文件生命周期，FileSystem 不维护这些索引。 |
| [`engine.py:55`](../utils/database/engine.py#L55) | 复用 | SQLModel / SQLAlchemy | 共用连接 PRAGMA、外键、WAL 和线程调度，内存库例外。新增存储实现沿用统一引擎。 |
| [`events.py:9`](../utils/database/events.py#L9) | 保留 | TimeStamp | 服务地震推送与定时处理的事件标识独立于代理运行 ID，不可并入 StepPersistence。 |
| [`fts.py:178`](../utils/database/fts.py#L178) | 保留 | SQLite FTS5 | 保留 trigram 外部内容表、触发器和版本校验。ConversationSearch 不负责维护现有消息索引。 |
| [`maintenance.py:79`](../utils/database/maintenance.py#L79) | 保留 | SQLite 运维 | 诊断、重建、检查点和执行历史清理继续由运维路径处理，避免以 Agent 定时任务执行数据库修复。 |
| [`models.py:22`](../utils/database/models.py#L22) | 保留 | SQLModel | 独立消息主键、平台去重键、派生关系和附件关联不能由 SDK 消息 ID 代替。 |
| [`platform_events.py:63`](../utils/database/platform_events.py#L63) | 保留 | 持久收件箱 | 过期评估可重新排队，执行中断须记为 unknown。持久执行框架不能隐式重试 Milky 动作。 |
| [`qq_group_history.py:75`](../utils/database/qq_group_history.py#L75) | 保留 | 公开问答索引 | 引用优先、按送达时间选择、跨成员可见性与分段撤回属于群聊规则，不把整个模型记录开放给群。 |
| [`qq_lifecycle.py:170`](../utils/database/qq_lifecycle.py#L170) | 保留 | 撤回与成员边界 | 会话恢复和附件检索都检查成员、取消、来源序号与撤回，SDK checkpoint 存在本身不构成许可。 |
| [`qq_sessions.py:174`](../utils/database/qq_sessions.py#L174) | 保留 | QQ 会话事务 | 确认送达的正文与轮次、引用索引同事务提交，兼容自身回声先到。不能用模型运行结束时的自动存档替代。 |
| [`rows.py:37`](../utils/database/rows.py#L37) | 收敛 | 结构化消息投影 | 只复用一份平台元数据构造，保留附件选择、引用 JSON 容错和按主键重建模型内容。 |
| [`schema.py:80`](../utils/database/schema.py#L80) | 保留 | SQLite 结构校验 | 保留列与主键检查、平台键及查询索引。SDK 初始化自己的表不负责旧库兼容。 |
| [`search.py:81`](../utils/database/search.py#L81) | 试点 | SearchableHistorySource | 若需要跨客户端复用，只在已过滤的 FTS 查询上建适配器。保留短词回退、QQ 账号隔离、撤回和私聊范围。 |
| [`settings.py:16`](../utils/database/settings.py#L16) | 收敛 | 共用数据库调度 | 群设置支持同键多值，保留顺序。网关同步查唤醒词可改异步或做当轮快照，避免重复阻塞，配置更新需及时生效。 |
| [`spend.py:66`](../utils/database/spend.py#L66) | 复用 | BatchSpendStore | 现有 SQLite 按响应去重、批写及提醒锁可继续用。SDK 的时间窗口没有自然周，保留上海周一与已验证发言者组合。 |
| [`store.py:57`](../utils/database/store.py#L57) | 保留 | MessageDatabase | 平台去重、派生消息刷新、附件关联和确认正文入库属于同一事实来源。避免新增第二份 SDK 长期历史。 |

验证参考可查 [`database_test.py`](../test/utils/database_test.py)、[`database_bot_scope_test.py`](../test/utils/database_bot_scope_test.py)、[`database_performance_test.py`](../test/utils/database_performance_test.py)、[`qq_sessions_test.py`](../test/plugins/qq_sessions_test.py)、[`qq_shared_session_replay_test.py`](../test/plugins/qq_shared_session_replay_test.py)。

## 平台事件

模型提出候选动作，宿主执行并核对结果。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`plugins/events/__init__.py:3`](../plugins/events/__init__.py#L3) | 保留 | 插件注册 | 复用统一 HTTP 关闭钩子，在插件加载时再启动事件入口。 |
| [`plugins/events/runtime.py:43`](../plugins/events/runtime.py#L43) | 保留 | 事件队列与维护 | 按在线账号领件，启动恢复、过期清理和管理员私聊管理独立于模型。未知结果仅核对。 |
| [`utils/event_orchestration.py:53`](../utils/event_orchestration.py#L53) | 保留 | 平台状态机 | 执行前重读策略、核查有效期、先记动作再调用。写入中断必须 unknown，不能依赖工作流自动重试。 |
| [`utils/event_policy.py:55`](../utils/event_policy.py#L55) | 复用 | Pydantic 规则 | 保留群覆盖、过滤申请和发起者限制。始终可 defer，好友申请动作集另有限制。 |
| [`utils/milky_event_executor.py:57`](../utils/milky_event_executor.py#L57) | 保留 | Milky 复核 | 核对账号、待处理状态及群角色。群邀请缺少等价查询时保留短时窗口，不把模型选择直接变为平台动作。 |
| [`utils/platform_event.py:24`](../utils/platform_event.py#L24) | 保留 | InboundEvent | 以机器人、事件种类和平台标识构造稳定键，平台重发去重独立于模型运行 ID。 |

验证参考可查 [`events_test.py`](../test/plugins/events_test.py)、[`platform_events_test.py`](../test/utils/platform_events_test.py)。

## 定时任务

调度与执行权、代理调用和平台投递分开审计。 文件相对 `plugins/clockwork/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:1`](../plugins/clockwork/__init__.py#L1) | 保留 | 插件生命周期 | 保持启动注册与轻量导出，导入任务 API 不得启动重复调度器。 |
| [`agent_task_handler.py:58`](../plugins/clockwork/agent_task_handler.py#L58) | 复用 | HyperBotRuntime | 继续显式绑定受限用户或群，禁止继承前台授权。保留目标重验、静默模式及部分、未知投递状态。 |
| [`runtime.py:34`](../plugins/clockwork/runtime.py#L34) | 保留 | APScheduler 注册 | 保留已有任务配置和只迁移日报处理器的行为。Harness 轮内定时器不能替代持久注册。 |
| [`task_commands.py:99`](../plugins/clockwork/task_commands.py#L99) | 保留 | NoneBot 命令 | 管理员和本人权限分离，保留可见性、归档筛选与命令卡片。查询不能依赖有余额的模型。 |
| [`task_execution.py:20`](../plugins/clockwork/task_execution.py#L20) | 保留 | 持久认领 | 手动与定时执行共用 claim，保留取消、超时及落库失败边界。不要用 Agent 重试整个处理器。 |
| [`task_handlers.py:25`](../plugins/clockwork/task_handlers.py#L25) | 保留 | 固定任务 | 确定性抓取、事件去重、多目标计数与部分成功无需 Agent 循环，统一失败摘要即可。 |
| [`task_manager.py:516`](../plugins/clockwork/task_manager.py#L516) | 收敛 | SQLModel + APScheduler | 任务注册、目标匹配、领取与投递再检查继续本地实现。可分离同步事务和调度器操作，整段事务一次转到数据库线程。 |
| [`task_models.py:94`](../plugins/clockwork/task_models.py#L94) | 保留 | 任务状态模型 | 保留显式任务账号、所有者、目标、发送标记和执行历史，不能收缩为单个运行状态。 |

验证参考可查 [`clockwork_test.py`](../test/plugins/clockwork_test.py)、[`task_command_cards_test.py`](../test/plugins/task_command_cards_test.py)、[`scheduled_task_list_test.py`](../test/tools/scheduled_task_list_test.py)、[`reminder_tool_test.py`](../test/tools/reminder_tool_test.py)。

## 日报

区分检索、编辑、证据绑定、存档与发送。 文件相对 `plugins/news/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`__init__.py:3`](../plugins/news/__init__.py#L3) | 保留 | NoneBot 注册 | 预览脚本导入编辑和渲染模块时无需注册命令，保持延迟加载。 |
| [`commands.py:21`](../plugins/news/commands.py#L21) | 保留 | 管理员运维 | 预览与正式命名空间分离，补发限授权人员和明确失败的单一目标，未知结果先对账。 |
| [`config.py:11`](../plugins/news/config.py#L11) | 收敛 | Pydantic 配置 | 生产调度走主模型。model、provider、model_extra_body、model_timeout 及候选源选项应标明实际作用域，先查外部调用再弃用。 |
| [`delivery.py:13`](../plugins/news/delivery.py#L13) | 先修 | DeliveryResult | 取消已标未知，但发送超时会落入通用 failed，可被手工补发。区分明确失败与平台是否接收不明，保留逐目标租约。 |
| [`editor.py:106`](../plugins/news/editor.py#L106) | 试点 | TextOutput / PromptedOutput / NativeOutput | 先迁无联网修订，将 NewsPayload 从运行结果返回。研究阶段仍要保留搜索及读页记录、证据别名与日期核验。 |
| [`rendering.py:19`](../plugins/news/rendering.py#L19) | 保留 | Jinja2 + Playwright | 保留专用版式、来源名称与文本降级，结构化输出仅提供已验证内容。 |
| [`repository.py:158`](../plugins/news/repository.py#L158) | 保留 | 日报存储与租约 | 报次去重、生成租约、每目标一次认领、过期发送待对账均独立于 Agent 步骤。 |
| [`scheduler.py:27`](../plugins/news/scheduler.py#L27) | 复用 | Clockwork + 主模型 | 默认注入 research_agent=True 且 sources=None。沿用正式与预览分区、渲染失败降级和群目标读取。 |
| [`schemas.py:127`](../plugins/news/schemas.py#L127) | 复用 | Pydantic + 业务验证 | 新闻结构已有上限。保留日期窗口、规范 URL、去重、精确引文和跨条复用约束，不能只检查 JSON。 |
| [`service.py:67`](../plugins/news/service.py#L67) | 收敛 | 输出验证与修订预算 | 首稿计入 max_generation_attempts。迁移时只留一层内容纠正，避免在修订时重跑联网调查。 |
| [`sources.py:206`](../plugins/news/sources.py#L206) | 收敛 | MCPToolset / Exa | 显式注入的数据源和生产默认路径分开。保留共用日期解析，独立标注搜索池的用途，核实调用方后再删兼容代码。 |

验证参考可查 [`test_pipeline_e2e.py`](../test/news/test_pipeline_e2e.py)、[`test_reliability.py`](../test/news/test_reliability.py)、[`test_source_dates.py`](../test/news/test_source_dates.py)、[`test_repository.py`](../test/news/test_repository.py)、[`news_commands_test.py`](../test/plugins/news_commands_test.py)。

## 媒体与网络

内容获取、解码、限制和供应商协议分层处理。 文件相对 `utils/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`browser_capture.py:140`](../utils/browser_capture.py#L140) | 保留 | Playwright 固定操作 | 只在浏览器崩溃时重建并重试既定采集，保留等待条件、录屏与页面数据提取。无需新增浏览器操控工具。 |
| [`browser_runtime.py:57`](../utils/browser_runtime.py#L57) | 复用 | 共享浏览器 | 启动锁、连接检查、重启和停机共用。页面和 context 按用途隔离，雷达可接入。 |
| [`http_client.py:30`](../utils/http_client.py#L30) | 复用 | httpx2 | 继续按名称管理连接和关闭。统一审查传输连接重试、SDK 重试与工具重试的叠加，记录各层实际语义。 |
| [`media.py:182`](../utils/media.py#L182) | 收敛 | BinaryContent | 共享嗅探、解码和缩放，再转成原生多模态值。保留 MIME 更正、异常媒体丢弃和模型能力选择。 |
| [`media_access.py:17`](../utils/media_access.py#L17) | 保留 | QQ 媒体策略 | 黑名单优先，命令、普通工具和托管生成共用策略，不能仅按模型支持情况公开。 |
| [`media_budget.py:10`](../utils/media_budget.py#L10) | 保留 | 平台媒体总量 | 图片数量与原始字节按当前输入优先分配。SDK token 上限不等价于下载、解码或内联字节限制。 |
| [`paint_service.py:19`](../utils/paint_service.py#L19) | 保留 | 媒体频率限制 | 保留按用户的滑动次数窗口和未使用名额归还。模型 token 额度没有相同语义，跨进程需求出现再引入共享存储。 |
| [`speech_codec.py:32`](../utils/speech_codec.py#L32) | 保留 | 隔离编解码 | 保留子进程超时、取消终止与 WAV 到 SILK 处理。Transcriber 接受的音频在这一层之后产生。 |
| [`speech_decode.py:15`](../utils/speech_decode.py#L15) | 保留 | PCM 上限 | 子进程限定解码输出大小和时长，模型输入限制无法保护解码过程。 |
| [`speech_recognition.py:28`](../utils/speech_recognition.py#L28) | 试点 | Transcriber | 以已解码的 OpenAI WAV 为唯一试点，保留多音频条数、字节、时长、转写长度及失败占位。 |
| [`speech_synthesis.py:29`](../utils/speech_synthesis.py#L29) | 保留 | 合成服务 | 两种后端、时长和稳定错误码继续统一封装，与转写 API 分离。 |
| [`video_service.py:3`](../utils/video_service.py#L3) | 保留 | 媒体服务导出 | 维持命令和工具的单一接口，改动集中在供应商客户端，避免两处创建独立任务。 |

验证参考可查 [`media_inputs_test.py`](../test/utils/media_inputs_test.py)、[`paint_service_test.py`](../test/utils/paint_service_test.py)、[`video_service_test.py`](../test/utils/video_service_test.py)、[`model_media_runtime_test.py`](../test/integration/model_media_runtime_test.py)、[`http_client_lifecycle_test.py`](../test/tools/http_client_lifecycle_test.py)。

## 消息编译与渲染

SDK 多模态段进入平台渲染前后，仍需严格控制可显示的内容。 文件相对 `utils/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`card_message.py:93`](../utils/card_message.py#L93) | 保留 | 本地 JSON / XML 解析 | 保留输入上限、来源标记、URL 字段过滤和不自动下载的规则。外部卡片无权注入操作指令。 |
| [`command_cards.py:30`](../utils/command_cards.py#L30) | 复用 | MessageSurface | 命令文本与截图同源，渲染失败才回退文字，不需要模型重写。 |
| [`markdown_components.py:164`](../utils/markdown_components.py#L164) | 保留 | MarkdownIt 扩展 | 组件块、嵌套深度、围栏保护与无效块保留原文属于本地语法，结构化输出不直接覆盖。 |
| [`markdown_math.py:89`](../utils/markdown_math.py#L89) | 保留 | MarkdownIt 数学规则 | 保持转义、行内与块级公式判定一致，避免为了 A2UI 新增第二套 Markdown 词法处理。 |
| [`markdown_media.py:95`](../utils/markdown_media.py#L95) | 复用 | 受限媒体预加载 | 保留 DNS、IP 固定、重定向复核、大小和网页快照隔离。入站 Milky 链接另核实适用域，不能把两者混作同一路径。 |
| [`markdown_render.py:202`](../utils/markdown_render.py#L202) | 保留 | 本地截图 | 继续阻止原始页面远程加载、等待渲染完成并清理临时文件。UI 协议不能替代图片交付。 |
| [`markdown_rich.py:390`](../utils/markdown_rich.py#L390) | 复用 | Pydantic 判别联合 | 组件数、嵌套深度、图表维度与富文本容量继续在服务端验证，作为前端生成契约。 |
| [`message.py:95`](../utils/message.py#L95) | 收敛 | 有界下载 + DeliveryResult | 当前媒体直接读完整响应。与引用、附件统一状态码、体积和日志处理，仍延迟到门控后。文本拒绝与发送结果不明的回退规则保持分离。 |
| [`message_authoring.py:35`](../utils/message_authoring.py#L35) | 复用 | ExpressCompiler / MessageProcessor | 已使用官方编译和严格校验，保留单个静态 surface、组件许可、路径绑定、无交互和展示文本提取。 |
| [`message_catalog.py:22`](../utils/message_catalog.py#L22) | 复用 | A2UI Catalog | 继续由受控 schema 生成目录。生成时比较组件集合和可写字段，可信渲染结果不暴露给作者。 |
| [`message_surface.py:182`](../utils/message_surface.py#L182) | 保留 | A2UI 统一投影 | 保留 Markdown 和整条 A2UI 的分流、非法块可复制回退与单一数据模型，不套聊天 UI 协议。 |

验证参考可查 [`message_test.py`](../test/utils/message_test.py)、[`message_surface_test.py`](../test/utils/message_surface_test.py)、[`markdown_media_test.py`](../test/utils/markdown_media_test.py)、[`markdown_components_test.py`](../test/utils/markdown_components_test.py)、[`markdown_rich_test.py`](../test/utils/markdown_rich_test.py)。

## 配置与 Dashboard

运维接口与模型工具不共享授权。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`plugins/dashboard/__init__.py:14`](../plugins/dashboard/__init__.py#L14) | 保留 | FastAPI / StaticFiles | 挂载管理 API 与静态站点即可，管理端无引入对话 UI 运行时的需要。 |
| [`plugins/dashboard/api/__init__.py:10`](../plugins/dashboard/api/__init__.py#L10) | 复用 | APIRouter | 保留分模块路由，管理 API 与模型工具权限完全分开。 |
| [`plugins/dashboard/api/auth_routes.py:40`](../plugins/dashboard/api/auth_routes.py#L40) | 复用 | FastAPI Depends | 登录限流、认证 cookie 和响应模型继续走现有管理接口，不开放为工具。 |
| [`plugins/dashboard/api/messages_routes.py:15`](../plugins/dashboard/api/messages_routes.py#L15) | 收敛 | SQLModel 查询 | 异步路由中同步执行查询。可将分页、计数整体放入数据库工作线程。管理员消息查询与聊天检索的可见范围分开。 |
| [`plugins/dashboard/api/settings_routes.py:317`](../plugins/dashboard/api/settings_routes.py#L317) | 保留 | Pydantic 校验 + 写事务 | 继续串行读改写、保留掩码、原子发布和失败还原。Settings 来源类无法代替这套提交语义。 |
| [`plugins/dashboard/api/status_routes.py:104`](../plugins/dashboard/api/status_routes.py#L104) | 复用 | RunUsage / 本地摘要 | 保留进程累计与最近百轮无正文记录，复用 SDK 实际用量。区分缺报、预测、实测与周账本。 |
| [`plugins/dashboard/api/tasks_routes.py:23`](../plugins/dashboard/api/tasks_routes.py#L23) | 收敛 | FastAPI 响应模型 | 可共享任务状态与触发器类型，保留依赖注入、任务管理器事务及管理员视角。 |
| [`plugins/dashboard/auth.py:91`](../plugins/dashboard/auth.py#L91) | 保留 | 管理身份 | 继续由服务端验证会话与限流。模型身份、Guardrails 和前端路由均不能替代认证依赖。 |
| [`utils/configs.py:495`](../utils/configs.py#L495) | 保留 | HyperBotSettings | 已有冻结配置和显式版本校验。优先让消费者读取 settings 子模型并减少 EnvConfig 镜像，暂不改变 TOML、环境和热重载优先级。 |

验证参考可查 [`configs_test.py`](../test/utils/configs_test.py)、[`dashboard_routes_test.py`](../test/plugins/dashboard_routes_test.py)、[`dashboard_settings_lifecycle_test.py`](../test/plugins/dashboard_settings_lifecycle_test.py)、[`dashboard_auth_test.py`](../test/plugins/dashboard_auth_test.py)。

## 命令与外部订阅

显式命令、常驻订阅、固定任务避免增加不必要的模型调用。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`plugins/playground/__init__.py:3`](../plugins/playground/__init__.py#L3) | 保留 | 插件入口 | 只注册命令和通知，无需构建 Agent。 |
| [`plugins/playground/commands.py:60`](../plugins/playground/commands.py#L60) | 复用 | 共享媒体服务 | 命令保留原始提示词、输入附件、权限与限流。服务层切换后端时同步核对 /paint 和 /video。 |
| [`plugins/toolbox/__init__.py:3`](../plugins/toolbox/__init__.py#L3) | 保留 | 插件入口 | 保留命令注册和启动逻辑，避免导入时额外初始化模型。 |
| [`plugins/toolbox/menu.py:43`](../plugins/toolbox/menu.py#L43) | 复用 | A2UI | 静态菜单共用卡片与截图缓存，模型无须参与。 |
| [`plugins/toolbox/settings.py:254`](../plugins/toolbox/settings.py#L254) | 复用 | SpendLimits.status | 额度查询和模型工具共用同一格式化函数，命令无需模型即使额度耗尽也可用。保留唤醒词管理员约束。 |
| [`plugins/toolbox/update.py:91`](../plugins/toolbox/update.py#L91) | 复用 | assistant_agent | 只让无工具辅助调用概括变更，更新、重启、确认锁与播报由管理员命令执行。 |
| [`plugins/wolfx/__init__.py:5`](../plugins/wolfx/__init__.py#L5) | 保留 | NoneBot 生命周期 | 启动注册订阅处理器，停机等待客户端关闭。禁止由对话运行驱动持续订阅。 |
| [`plugins/wolfx/cenc_client.py:36`](../plugins/wolfx/cenc_client.py#L36) | 保留 | websockets | 17.4 仍在握手建立阶段初始化接收队列，关闭路径会访问它。保留兼容保护与重连，升级时重新核实。 |
| [`plugins/wolfx/cenc_handler.py:102`](../plugins/wolfx/cenc_handler.py#L102) | 复用 | Pydantic 事件模型 | 保留快照时效、震级门槛和先记事件再推送。若需逐群确认，复用消息投递状态，不让模型判定事实。 |
| [`utils/alconna.py:10`](../utils/alconna.py#L10) | 保留 | UniMessage 适配 | 保持平台依赖集中和导入时机，模型的 FilePart 不能直接替代 QQ 消息段。 |
| [`utils/timeutil.py:12`](../utils/timeutil.py#L12) | 复用 | ZoneInfo / APScheduler | 上海时区用于自然周和定时任务，模型时间提示不参与实际计算。 |

验证参考可查 [`playground_test.py`](../test/plugins/playground_test.py)、[`toolbox_init_test.py`](../test/plugins/toolbox_init_test.py)、[`wolfx_connection_test.py`](../test/plugins/wolfx_connection_test.py)、[`wolfx_test.py`](../test/plugins/wolfx_test.py)。

## 运维与开发脚本

脚本按真实副作用分类，离线检查与在线调用分开。 文件相对 `scripts/` 列出。

| 入口 | 结论 | 对照实现 | 处理依据 |
| --- | --- | --- | --- |
| [`check_local_links.py:32`](../scripts/check_local_links.py#L32) | 保留 | Markdown 链接检查 | 只关心仓库相对目标存在，不核对锚点或外部版本。核查审查索引应另比对目标行号。 |
| [`check_message_renderer.py:375`](../scripts/check_message_renderer.py#L375) | 保留 | 渲染回归脚本 | 浏览器布局、组件、公式和纯文本等确定性检查继续保留。Evals 可比较语义，不代替 DOM 与像素约束。 |
| [`daily_news_preview.py:13`](../scripts/daily_news_preview.py#L13) | 复用 | 日报预览 | 保留独立预览归档、JSON、HTML 和图片。它走真实生成入口，不能当作无模型离线评测。 |
| [`database_maintenance.py:25`](../scripts/database_maintenance.py#L25) | 保留 | 数据库运维命令 | 诊断、检查点与过期清理由显式命令控制，不作为代理工具暴露。 |
| [`eval_harness.py:237`](../scripts/eval_harness.py#L237) | 复用 | Pydantic Evals | 复用四组 11 个合成用例，保持临时配置与禁外发。补齐两种定时任务的计划差异、收尾计量、点名群聊续答和未知投递。 |
| [`generate_renderer_types.py:58`](../scripts/generate_renderer_types.py#L58) | 复用 | Pydantic JSON Schema / SkillGenerator | 已同时生成 TypeScript、组件目录和 qq-a2ui 清单。保留单一来源，避免手改生成文件。 |
| [`openai_platform.py:69`](../scripts/openai_platform.py#L69) | 保留 | 供应商管理脚本 | 保留显式 profile、批次、后台响应与原始 JSON 工具，不向 QQ 复活后台任务。 |
| [`sync_lobehub_model_names.py:99`](../scripts/sync_lobehub_model_names.py#L99) | 保留 | 离线目录同步 | 来源、包完整性和显示名整理独立于运行时模型 profile。 |
| [`sync_openrouter_model_names.py:34`](../scripts/sync_openrouter_model_names.py#L34) | 保留 | 离线目录同步 | 保留快照来源、摘要与差异检查。价格目录不能代替显示名规则。 |
| [`vendor_dashboard_assets.py:77`](../scripts/vendor_dashboard_assets.py#L77) | 保留 | 静态资源归档 | 本地资源、版本与摘要记录交给构建流程，不属于模型或工具执行。 |

验证参考可查 [`lobehub_sync_test.py`](../test/models/lobehub_sync_test.py)、[`openrouter_sync_test.py`](../test/models/openrouter_sync_test.py)、[`dependency_contracts_test.py`](../test/integration/dependency_contracts_test.py)、[`dashboard_vendor_test.py`](../test/plugins/dashboard_vendor_test.py)。

## 提示词与技能清单

| 清单 | include_tools 数 | 处理建议 |
| --- | ---: | --- |
| [astronomy](../skills/astronomy/SKILL.md) | 4 | 彗星与发射计划可先试类型化响应，空间站图片走单独工件。 |
| [daily-news](../skills/daily-news/SKILL.md) | 0 | 主动对话和强制加载共用说明，归档版额外绑定本轮证据，不能从提示中授予搜索权限。 |
| [divination](../skills/divination/SKILL.md) | 5 | 保留显式请求、抽取一次和按原结果续答。 |
| [eli5](../skills/eli5/SKILL.md) | 0 | 纯说明，按需加载即可，避免增加子代理。 |
| [ens-weather](../skills/ens-weather/SKILL.md) | 2 | 声明了两个工具，专业模式仍要求原消息的 vep 前缀。 |
| [nrc-game](../skills/nrc-game/SKILL.md) | 4 | 共享游戏数据归一化，商人主备源、日历和蛋组卡片各自保留。 |
| [qq-a2ui](../skills/qq-a2ui/SKILL.md) | 0 | 使用生成器更新清单及组件签名，只开放无交互组件。 |
| [qq-account](../skills/qq-account/SKILL.md) | 23 | 按好友、系统模块分组。工具可见不代表有所有者权限。 |
| [qq-files](../skills/qq-files/SKILL.md) | 12 | 区分查询、上传与管理员文件变更。 |
| [qq-group](../skills/qq-group/SKILL.md) | 21 | 声明群工具供已授权的调用入口选择，不意味着群聊默认开放群管理。 |
| [qq-media](../skills/qq-media/SKILL.md) | 3 | 保持生成、编辑和语音合成的共享授权与限流。 |
| [qq-operation-safety](../skills/qq-operation-safety/SKILL.md) | 0 | 保留为操作说明，不能代替工具执行前的权限核验。 |
| [qq-tasks](../skills/qq-tasks/SKILL.md) | 6 | 清理 when_to_use 中已下线的 private_task_status。保留任务所有者与目标检查，区分自动任务和 AskUser 续答。 |
| [rich-markdown](../skills/rich-markdown/SKILL.md) | 0 | 说明和 references 由受控路径读取，保留旧 ui 语法兼容。 |
| [space-weather](../skills/space-weather/SKILL.md) | 12 | 共用观测数据模型，图区分原始字节、链接与多图回执。 |
| [weather-hazards](../skills/weather-hazards/SKILL.md) | 10 | 保留雷达、卫星、台风与地震的不同数据源和时效。 |

[全局说明](../prompts/AGENTS.md) 和 [QQ 说明](../prompts/qq.md) 继续按入口装配，避免重复注入工具说明。[群聊门控](../plugins/agent/prompts/reply_check.md) 单独提供评分标准，保留历史仅供判断、边界值静默的约定。[图片描述](../prompts/image_summary.md) 和 [绘图提示](../prompts/system_prompt_image.md) 在生产 Python 代码中未找到按文件名加载的引用，可以先核对仓库外调用方再归档。

## 前端与运行环境

这里按职责归组，覆盖非测试路径中的 27 个自有 JS、TS、TSX 及声明文件（含生成类型和构建配置）。第三方压缩包、编译产物、静态模型数据和图片按其生成或消费路径核对。

| 层次 | 文件 | 处理建议 |
| --- | --- | --- |
| Dashboard 页面 | [`index.html`](../plugins/dashboard/web/index.html)、[`app.js`](../plugins/dashboard/web/app.js)、[`pages/Login.js`](../plugins/dashboard/web/pages/Login.js)、[`pages/Dashboard.js`](../plugins/dashboard/web/pages/Dashboard.js)、[`pages/Messages.js`](../plugins/dashboard/web/pages/Messages.js)、[`pages/Settings.js`](../plugins/dashboard/web/pages/Settings.js)、[`pages/Tasks.js`](../plugins/dashboard/web/pages/Tasks.js) | 保持管理接口分区。概览展示进程用量，不能据此计算单个 QQ 号剩余额度。设置、消息和任务仍走权限校验的 REST API。 |
| Dashboard 公共模块 | [`utils/api.js`](../plugins/dashboard/web/utils/api.js)、[`utils/auth.js`](../plugins/dashboard/web/utils/auth.js)、[`components/Header.js`](../plugins/dashboard/web/components/Header.js)、[`components/Pagination.js`](../plugins/dashboard/web/components/Pagination.js)、[`components/Sidebar.js`](../plugins/dashboard/web/components/Sidebar.js)、[`components/Toast.js`](../plugins/dashboard/web/components/Toast.js) | 鉴权、导航、分页与通知按管理页面复用，Pydantic AI 对话流不能替代。 |
| 消息运行时 | [`main.js`](../renderer/src/main.js)、[`message-surface.tsx`](../renderer/src/message-surface.tsx)、[`message-ui.tsx`](../renderer/src/message-ui.tsx)、[`message-types.ts`](../renderer/src/message-types.ts)、[`message-schema.ts`](../renderer/src/message-schema.ts)、[`catalogs/message-v1.json`](../renderer/src/catalogs/message-v1.json) | 保留 React、A2uiSurface、严格处理器及本地绘图组件。类型和目录由服务端生成，渲染所得字段仅供宿主写入。 |
| 组件和样式 | [`components/ui/alert.tsx`](../renderer/src/components/ui/alert.tsx)、[`components/ui/badge.tsx`](../renderer/src/components/ui/badge.tsx)、[`components/ui/card.tsx`](../renderer/src/components/ui/card.tsx)、[`components/ui/progress.tsx`](../renderer/src/components/ui/progress.tsx)、[`components/ui/separator.tsx`](../renderer/src/components/ui/separator.tsx)、[`components/ui/table.tsx`](../renderer/src/components/ui/table.tsx)、[`lib/utils.ts`](../renderer/src/lib/utils.ts)、[`theme.css`](../renderer/src/theme.css)、[`vendor.css`](../renderer/src/vendor.css) | 保留组件与样式合并。这里的进度组件与 QQ 周额度十格文本无关。 |
| 构建与测试配置 | [`renderer/vite.config.js`](../renderer/vite.config.js)、[`renderer/src/vite-env.d.ts`](../renderer/src/vite-env.d.ts)、[`renderer/package.json`](../renderer/package.json)、[`renderer/tsconfig.json`](../renderer/tsconfig.json)、[`playwright.config.js`](../playwright.config.js)、[`test/e2e/e2e_dashboard.spec.js`](../test/e2e/e2e_dashboard.spec.js)、[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) | Vite 负责构建离线包，CI 核对类型与截图。Dashboard 端到端检查不覆盖容器内浏览器实际版本。 |
| 模板 | [`templates/markdown_render.html`](../templates/markdown_render.html)、[`templates/markdown_render.css`](../templates/markdown_render.css)、[`plugins/news/templates/daily_news.html`](../plugins/news/templates/daily_news.html)、[`plugins/news/templates/daily_news.css`](../plugins/news/templates/daily_news.css)、[`templates/earthquake.html`](../templates/earthquake.html)、[`templates/nrc_eggs_details.html`](../templates/nrc_eggs_details.html)、[`templates/nrc_eggs_groups.html`](../templates/nrc_eggs_groups.html)、[`templates/nrc_merchant.html`](../templates/nrc_merchant.html)、[`templates/typhoon.html`](../templates/typhoon.html) | 通用消息和固定业务截图各自保留，模板内容由经过验证的字段提供，共用浏览器生命周期。 |
| 运行与部署 | [`run.ps1`](../run.ps1)、[`run.sh`](../run.sh)、[`pyproject.toml`](../pyproject.toml)、[`uv.lock`](../uv.lock)、[`Dockerfile`](../Dockerfile)、[`docker-compose.yml`](../docker-compose.yml) | 本地按锁启动。容器需统一浏览器安装版本并核对只读根文件系统下的数据目录，见主报告。 |
