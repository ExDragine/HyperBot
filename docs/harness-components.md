# Harness 组件选型与离线评测

本次对照 `uv.lock` 中的 `pydantic-ai-slim 2.83.0`、`pydantic-ai-harness 0.83.0` 及对应安装包源码。官方文档会随版本更新。升级依赖时，先核对下表中的接口和触发条件。

## 已接入

| 场景 | 原生组件与接入点 | 保留的业务边界 |
| --- | --- | --- |
| 即将超时 | [Agent.run 的整轮时限](https://pydantic.dev/docs/ai/core-concepts/timeouts/) 与 [WrapUpAtLimits](https://pydantic.dev/docs/ai/harness/wrap-up-at-limits/)。[超时作用域](../utils/agents/runtime.py) 跟踪外层计时器，普通请求和私聊任务在进入模型循环前取最短剩余时间。 | 私聊获得投递锁后重算期限，群聊包含排队。文档委派沿用 SDK 的期限继承。硬超时、单次模型超时和投递确认仍各自生效。没有为总结增加一次请求。 |
| QQ 周额度 | [SpendLimits](https://pydantic.dev/docs/ai/harness/spend/) 与 `Budget.scope` 按发言者和北京时间周一分区，使用 [BatchSpendStore 的 SQLite 实现](../utils/database/spend.py)。 | 主代理和本地文档委派共享额度，默认关闭。并发的在途请求可能超额。详见[计量范围](agent-execution-controls.md#qq-用户周额度)。 |
| 收尾原因 | [执行控制](../utils/agents/harness_controls.py) 在 `after_run` 调用 `wrapped_up_by(result.new_messages())`，只取本轮收尾原因。 | 用量和已有追踪记录 `wrap_up` 事件，不记录问题、回答或工具参数。模型按预算收尾仍可能生成有用的正文。 |
| 前台时间与跨模型续答 | [AnnounceCurrentTime](https://pydantic.dev/docs/ai/harness/announce-current-time/) 给前台群聊和私聊提供上海时区的当前小时。[LabelCrossModelHistory](https://pydantic.dev/docs/ai/harness/label-cross-model-history/) 只挂到私聊续答和恢复总结上。 | [私聊任务](../utils/agents/private_tasks.py) 保留调用与回执，清除旧指令基线、能力指令增量及工具声明。QQ 信封中的原始时间不变，恢复总结继续禁用工具。 |
| 避免展示无可用数据的工具 | [ToolOutputLimits](https://pydantic.dev/docs/ai/harness/tool-output-limits/) 只配置截断，SDK 仍会注册溢出结果读取工具。[工具准备钩子](../utils/agents/pydantic_runtime.py) 按原生 `tool_kind` 过滤这两个工具，MCP 合并时保留其名称。 | 前台 QQ 仍可通过本轮内存 [WorkLog](https://pydantic.dev/docs/ai/harness/work-log/) 读取完整回执。自动任务没有新增文件访问权限。若以后启用 `Spill`，需一起调整过滤规则和存储隔离。 |

对应源码在 `pydantic_ai/agent/__init__.py`、`pydantic_ai/messages.py` 以及 `pydantic_ai_harness` 的 `wrap_up_at_limits`、`announce_current_time`、`label_cross_model_history`、`tool_output_limits` 各目录下的 `_capability.py`。本次接入仅使用公开接口。

## 下一步最值得评估的两项

1. **长文档分段去重。** [TieredCompaction 与 DeduplicateFileReads](https://pydantic.dev/docs/ai/harness/compaction/) 可以先替换重复读取的内容，再按需要使用滑动窗口。SDK 让应用提供 `file_key`。仅按路径匹配会误删同一文件不同页的证据。即使加上 `offset` 和 `limit`，可写文件还存在不同版本及失败读取覆盖旧证据的问题。优先考虑不可变的技能资料。线上仍使用 `SlidingWindowCompaction(keep_messages=12, receipts=True)`。
2. **定时任务读取技能参考资料。** [Skills(read_files=True)](https://pydantic.dev/docs/ai/harness/skills/) 可为已加载技能提供 `read_skill_file`。原型中，私聊和群聊定时任务加载 `rich-markdown` 后可以读到 `references/data.md`，加载前读取未成功。开启它会扩大可读文件范围，尤其要区分参考文档、技能源码及由业务工具包装的按需能力。线上继续关闭，保留现有 `load_capability` 权限。

两项实现可分别从 `pydantic_ai_harness/compaction/_deduplicate_file_reads.py` 与 `pydantic_ai_harness/skills/_capability.py` 查看。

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

四组报告共 11 个场景。每组串行运行，避免比较策略相互干扰。布尔值是约束，数值是对比指标。断言不满足或回放出错时脚本返回非零状态。

| 报告 | 观察内容 |
| --- | --- |
| Deadline | 用仅限评测的 90 秒预留值和 60 / 180 秒两组剩余时间稳定触发两条分支。检查工具列表和 `wrap_up` 原因。生产沿用 SDK 默认预留值。 |
| Private continuation | 续答、恢复总结分别组合相同和不同模型，检查时间、换模型提示、原始证据、工具权限及是否重放读取。 |
| Scheduled access | 私聊及群聊自动任务均可加载技能，常规文件读写、技能文件读取、溢出读取与私聊发问保持关闭。 |
| File evidence | 四个合成文件，九次分段读取，五个不同范围。最后请求一次压缩，对比工具调用与返回配对、两页目标证据及剩余字符数。字符数包含占位文本，不代表 token 或费用。 |

### 接入前的原型观察

以下为独立原型的观察值，尚未运行仓库中的评测脚本。文件样本的两个分级策略均使用 30,000 token 目标。每种策略经过 11 次脚本模型调用，压缩前文件回执共 42,611 个字符。

| 策略 | 目标页保留 | 压缩后文件回执字符数 |
| --- | ---: | ---: |
| 现有滑动窗口 | 0 / 2 | 14,241 |
| 先按路径去重 | 1 / 2 | 19,042 |
| 先按路径、起始行和行数去重 | 2 / 2 | 23,767 |

按页去重在该样本中保留了更多证据，也比现有滑动窗口占用更多上下文。另一个带人工延迟的超时原型中，第二次请求可见工具从 23 个降至 0 个，收尾原因是 `timeout`。工具数量取决于当轮配置，因此回放检查工具是否可用，不依赖固定总数。
