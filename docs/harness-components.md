# Harness 组件选型与离线评测

本文记录当前实现。改动前的依据见基线 `0666e10` 的[置换审查](harness-audit.md)、[逐模块清单](harness-module-audit.md)和[生态组件对照](harness-ecosystem.md)。

各入口共用执行层，由 [EntryPolicy](../core/runtime/entry_policy.py) 选择本轮能力。QQ 通讯、权限复核、投递与独立调用方式见[宿主接口](agent-boundaries.md)。

本次对照 `uv.lock` 中的 `pydantic-ai-slim 2.83.0`、`pydantic-ai-harness 0.83.0` 及对应安装包源码。官方文档会随版本更新。升级依赖时，先核对下表中的接口和触发条件。

## 已接入

| 场景 | 原生组件与接入点 | 保留的业务边界 |
| --- | --- | --- |
| 即将超时 | [Agent.run 的整轮时限](https://pydantic.dev/docs/ai/core-concepts/timeouts/) 与 [WrapUpAtLimits](https://pydantic.dev/docs/ai/harness/wrap-up-at-limits/)。[超时作用域](../core/concurrency.py) 跟踪外层计时器，普通请求和私聊任务在进入模型循环前取最短剩余时间。 | 私聊获得投递锁后重算期限，群聊包含排队。文档委派沿用 SDK 的期限继承。硬超时、单次模型超时和投递确认仍各自生效。没有为总结增加一次请求。 |
| QQ 周额度 | [SpendLimits](https://pydantic.dev/docs/ai/harness/spend/) 与 `Budget.scope` 按发言者和北京时间周一分区，使用 [BatchSpendStore 的 SQLite 实现](../core/infrastructure/spend.py)。 | 主代理和本地文档委派共享每周模型费用额度，默认 1 美元，设为 0 关闭。并发的在途请求可能超额。详见[计量范围](agent-execution-controls.md#qq-用户周额度)。 |
| 收尾原因 | [执行控制](../core/runtime/harness_controls.py) 在 `after_run` 调用 `wrapped_up_by(result.new_messages())`，只取本轮收尾原因。 | 用量和已有追踪记录 `wrap_up` 事件，不记录问题、回答或工具参数。模型按预算收尾仍可能生成有用的正文。 |
| 前台时间与跨模型续答 | [AnnounceCurrentTime](https://pydantic.dev/docs/ai/harness/announce-current-time/) 给前台群聊和私聊提供上海时区的当前小时。[LabelCrossModelHistory](https://pydantic.dev/docs/ai/harness/label-cross-model-history/) 只挂到 QQ 续答和恢复总结上。 | [QQ 任务](../core/runtime/qq_tasks.py) 保留调用与回执，清除旧指令基线、能力指令增量及工具声明。QQ 信封中的原始时间不变，恢复总结继续禁用工具。 |
| 避免展示无可用数据的工具 | [ToolOutputLimits](https://pydantic.dev/docs/ai/harness/tool-output-limits/) 只配置截断，SDK 仍会注册溢出结果读取工具。[工具准备钩子](../core/runtime/pydantic_runtime.py) 按原生 `tool_kind` 过滤这两个工具，MCP 合并时保留其名称。 | 前台 QQ 仍可通过本轮内存 [WorkLog](https://pydantic.dev/docs/ai/harness/work-log/) 读取完整回执。自动任务没有新增文件访问权限。若以后启用 `Spill`，需一起调整过滤规则和存储隔离。 |

对应源码在 `pydantic_ai/agent/__init__.py`、`pydantic_ai/messages.py` 以及 `pydantic_ai_harness` 的 `wrap_up_at_limits`、`announce_current_time`、`label_cross_model_history`、`tool_output_limits` 各目录下的 `_capability.py`。本次接入仅使用公开接口。

## 本轮置换结果

| 场景 | 使用的组件 | 仍由应用负责 |
| --- | --- | --- |
| [引用来源](../core/runtime/citations.py) | 先用 [`TextPart.citations`](https://pydantic.dev/docs/ai/core-concepts/citations/) 的来源组和锚点。内容锚点保留正文，标记锚点可替换原脚注。 | 验证网页 URL、编号和去重。保留旧注解补缺、容器文件和 DeepSeek 搜索证据。 |
| [查询工具](../core/runtime/pydantic_tools.py) | [`FunctionToolset`](https://pydantic.dev/docs/ai/tools-toolsets/toolsets/) 调用原生 `Tool`。13 个领域查询使用 `LocalQuery`，10 个 QQ 查询通过 `RunContext.deps` 读取身份。 | [本轮新增 19 个原生声明](harness-tool-audit.md)，另有 107 个常规工具沿用 `ToolSpec`。只读授权按注册对象、所属模块和工具名核对，业务回执和会话过滤保持独立。 |
| [日报研究和修订](../core/application/news/editor.py) | [`TextOutput`、`PromptedOutput`、`NativeOutput`](https://pydantic.dev/docs/ai/core-concepts/output/) 直接返回 `NewsPayload`。研究保留原生联网记录，修订不启用联网。 | 日期、逐字引证、文章去重、最少篇数与总尝试次数仍由日报服务检查。格式错误不会丢掉已获得的来源。 |
| [跨轮计划](../core/runtime/qq_tasks.py) | 普通请求用内存计划。AskUser 暂停时才用 [`SqlitePlanStore`](https://pydantic.dev/docs/ai/harness/planning/) 保存项目，随原问题一起发布。 | 绑定机器人、会话、发起人、问题编号与群来源。普通对话和只读恢复均不继承计划。 |
| [媒体工件](../core/runtime/artifacts.py) | 沿用原生媒体块和 `ToolReturn.metadata` 中的本地回执。运行时和中性核心直接传递同一份 `AgentArtifact`。 | 发送前保留来源检查、顺序、文件名与语音标签。[投递契约](architecture.md#结果和错误)只接受类型化工件。 |
| [上下文测量与压缩](../core/runtime/harness_compaction.py) | `ReportContextUsage` 绑定各自模型的离线分词器。[分级压缩](https://pydantic.dev/docs/ai/harness/compaction/)先去重同版本同页，必要时再使用保留 12 条消息的滑窗。 | `FileReadEvent` 提供已解析路径和整份文件版本。还要检查页段、返回内容和调用编号。单独限制超长模型文本，保留工具参数、原始引用和签名。 |

风险修正详见[执行边界](agent-execution-controls.md)、[MCP 配置](configuration.md#只读-mcp)、[媒体生成](openai-platform.md)和[日报投递](news-plugin.md#delivery-semantics)。ENS 普通模式按地点校验批量输入。容器从锁定的 Python 环境安装 Chromium，数据库可选择[目录挂载](configuration.md#使用独立的-sqlite-目录)。

定时任务仍关闭 [`Skills(read_files=True)`](https://pydantic.dev/docs/ai/harness/skills/)。开启它会扩大可读文件范围，还需区分参考文档和技能源码。自动任务可使用已授权的技能工具，不能使用 Planning、AskUser、工作区或文档委派。

## 其他组件如何取舍

| 可复用能力 | 当前决定 |
| --- | --- |
| [ToolGuardrail](https://pydantic.dev/docs/ai/harness/guardrails/) 与 [PrepareTools](https://pydantic.dev/docs/ai/capabilities/prepare-tools/) | 可以表达参数约束和工具可见性。现有 `_TurnPolicy.prepare_tools` 已在同一钩子处理可见性。保留可信身份、当前群校验和执行前 Milky 实时复核。 |
| [ConversationSearch](https://pydantic.dev/docs/ai/harness/conversation-search/) 与 [ProcessHistory](https://pydantic.dev/docs/ai/capabilities/process-history/) | 可用于独立会话检索和历史处理。QQ 需要按账号、群、撤回状态及实际送达筛选，还需按媒体预算裁剪。继续使用现有会话库和 FTS，避免另存一份可跨会话搜索的聊天记录。 |
| [HandleDeferredToolCalls](https://pydantic.dev/docs/ai/capabilities/handle-deferred-tool-calls/) 与 [StepPersistence](https://pydantic.dev/docs/ai/harness/step-persistence/) | 继续使用原生检查点和延迟结果。QQ 发问后要释放锁，等待下一条已核验身份的消息。外部操作结果不明时停止恢复，禁止自动重放。 |
| [RequireVerification](https://pydantic.dev/docs/ai/harness/require-verification/) 与 [RepairToolArguments](https://pydantic.dev/docs/ai/harness/repair-tool-arguments/) | 前者检查代码编辑后的验证命令，QQ 需要核对文件版本与实际投递。后者会改变模型提供的参数，含平台写入的运行保持严格校验。 |
| [WebSearch](https://pydantic.dev/docs/ai/capabilities/web-search/) | 可用于按模型能力选择托管或本地检索。当前路由还需要在供应商拒绝扩展时降级、处理多协议及日报引证，保留已有适配器。 |
| [Pydantic Evals](https://pydantic.dev/docs/ai/evals/evals/) 与现有 Logfire | Evals 仅用于下面的离线比较。线上沿用现有用量收集与追踪，不增加外部服务、常驻进程或生产依赖。 |

## 离线回放

从仓库根目录运行 [scripts/eval_harness.py](../scripts/eval_harness.py)。首次准备隔离环境时，uv 可能需要联网下载依赖。已有完整缓存时可加 `--offline`。脚本本身使用 [FunctionModel](https://pydantic.dev/docs/ai/guides/testing/)、临时 v2 配置和合成文件，关闭 dotenv 和遥测上报，不调用真实模型或 QQ。

```shell
uv run --no-env-file --isolated --locked --with pydantic-evals==2.83.0 python scripts/eval_harness.py
```

四组报告共 12 个场景。每组串行运行，避免比较策略相互干扰。布尔值是约束，数值是对比指标。断言不满足或回放出错时脚本返回非零状态。

| 报告 | 观察内容 |
| --- | --- |
| Deadline | 用仅限评测的 90 秒预留值和 60 / 180 秒两组剩余时间稳定触发两条分支。检查工具列表和 `wrap_up` 原因。生产沿用 SDK 默认预留值。 |
| Private continuation | 续答、恢复总结分别组合相同和不同模型，检查时间、换模型提示、原始证据、工具权限及是否重放读取。 |
| Scheduled access | 私聊及群聊自动任务均可加载技能，常规文件读写、技能文件读取、溢出读取、规划与发问保持关闭。 |
| File evidence | 四个合成文件，九次分段读取，五个不同范围。比较纯滑窗、按路径、按页和当前实现。观察调用与返回配对、两页目标证据及剩余字符数。字符数包含占位文本，不能换算为实际费用。 |

### 接入前的原型观察

以下为独立原型的观察值，尚未运行仓库中的评测脚本。文件样本的两个分级策略均使用 30,000 token 目标。每种策略经过 11 次脚本模型调用，压缩前文件回执共 42,611 个字符。

| 策略 | 目标页保留 | 压缩后文件回执字符数 |
| --- | ---: | ---: |
| 原滑动窗口 | 0 / 2 | 14,241 |
| 先按路径去重 | 1 / 2 | 19,042 |
| 先按路径、起始行和行数去重 | 2 / 2 | 23,767 |

按页去重在该样本中保留了更多证据，也比原滑动窗口占用更多上下文。另一个带人工延迟的超时原型中，第二次请求可见工具从 23 个降至 0 个，收尾原因是 `timeout`。工具数量取决于当轮配置，因此回放检查工具是否可用，不依赖固定总数。
