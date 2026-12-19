# HyperBot SDK 设计与接入

本包是 Python 3.11+ 的异步服务端库。核心依赖 Pydantic 2、Pydantic AI Slim 和 Pydantic AI Harness。调用者提供身份、授权策略、模型、可信证据、投递和对账接口。包不读取机器人配置，不注册 matcher，不要求常驻服务。

## Harness 接入

- 用 `HyperBot.from_models(model=..., review_model=..., learning_model=..., authorize=...)` 组合三个模块。省略 `learning_model` 可关闭学习。直接传入 Pydantic AI 模型实例，或使用 `OpenAIModel` 延迟获取凭据。运行示例见 [full_runtime.py](../examples/full_runtime.py)。
- `Atlas` 每轮创建 `Agent`，由 `Agent.run` 调度模型和工具。`Planning` 管理计划，`Goal` 检查未完成项并调用独立验收。`SubAgents` 只开放显式注册的成员，成员看得到分配给它的任务文本，不继承父级工具。后台授权任务不开放读工具或再次委派。
- 任务记录保存计划、已确认读取、成员摘要、问题和答案。重新启动后重建本轮能力和模型客户端。授权、任务租约和累计请求及工具次数在模型和工具调用前检查。原始模型消息、客户端和凭据不会作为恢复数据保存。
- 学习模块把当轮可用偏好装入只读 `Memory`，把匹配且获准的纯文本方法按摘要去重、排序后注册为原生 `Capability`。模型先看到说明，调用 `load_capability` 后才获得正文。方法不挂载文件系统，也不携带操作工具。偏好提炼、方法生成、验收和监管均用单独的 `Agent.run`，不带主任务的操作工具。
- 已有 Pydantic AI 宿主可参考 [host_harness.py](../examples/host_harness.py)，每轮重新获取 `learning.capabilities` 和 `session.output_guardrail()`。使用非流式 `run`，避免审查前暴露分片。守卫只审查最终文本，工具副作用仍需单独授权。投递前通过 `submit_once` 校验原文和当前证据。已有同名记忆或技能工具时应先消除冲突。

## 数据边界

- `Identity(realm_id, actor_id)` 与 `AccessContext.scope_id` 组成个人数据隔离键。群聊映射时，同群共享 scope，actor 必须保留发言人身份。多个机器人部署时，用组织和机器人账号共同构造 realm。账号凭据只能由宿主验证和提供。
- `authorize(access, action, details)` 只接受明确的 True。宿主负责控制每项操作、只读工具和可信时钟。过期身份需要换新。授权标识和业务详情由宿主解释，回调不可假定输入来自可信终端。
- 存储默认使用内存。传入 `SQLiteStore(directory)` 后，任务、学习、技能目录和审查分别写入 tasks.sqlite、learning.sqlite、catalog.sqlite、supervisor.sqlite。使用专用目录，文件没有应用层加密。同步 SQLite 操作放到线程中执行，单个分区在事务内读取和替换 JSON 快照，适合中小规模单机部署。多个进程共享同一目录时需使用相同的身份映射和版本配置。
- 建库检查 SQLite user_version。当前为 1，遇到更高版本拒绝打开。原 Node 数据不直接导入。可通过 `PostgresLearningStore(dsn)` 的 `initialize()` 初始化可选后端，然后传入 `SQLiteStore(directory, learning_backend=backend)`。只迁移学习状态，其他库继续保存在本地。
- 身份对象中的 credential 不参与序列化。调用方仍需在入库、提交模型、共享与导出前脱敏，负责文件权限、保留期和备份清理。库无法控制外部回调已经执行的操作。授权回调、工具、模型和投递器都在宿主进程中运行。

## 从请求到送达

1. 使用稳定的请求 ID、目标修订号和证据目录调用 `HyperBot.run`。重复请求复用任务。改变目标、证据目录或审查策略后提升修订号。
2. 学习模块处理本人明确指令，按条件召回偏好和方法。自动采集、试用和共享分别授权。历史记录只通过预览及选择进入学习，不执行历史命令。
3. Atlas 的计划、执行、提问、成员结果和独立验收分别持久化。遇到 waiting 时对返回的 task_id 调用 `agent.answer`。对 blocked 或 paused 检查原因后调用 `agent.resume`。之后用同一请求再次调用 run。
4. 监管由宿主给定要求和独立读源。已注册工具的工作摘要不会自动成为事实。外部 Agent 内部的工具需用事件日志和执行钩子接线。对已封闭且没有工具调用的简短问答才能显式启用 simple。没有可信证据要求的普通研究任务保持拦截。
5. 缺证时，自动补证次数在读取前持久化。每个请求修订最多一次，失败返回 paused、缺失项及原因。宿主可在 `await bot.session(access, result.task_id)` 返回的会话上调用 collect，随后重跑同一请求。预算耗尽后需重新确认目标修订。
6. 默认只向受信宿主返回审查通过的候选。传入渠道后由运行时投递，或由宿主调用 `bot.commit(access, result, channel)`。禁止直接发送草稿。渠道必须按稳定键去重，并能查询未知结果。收到确认后记录交付摘要。采用和独立验收仍需另行登记。

## 与当前机器人衔接

普通函数接入参考 [existing_agent.py](../examples/existing_agent.py)。未来适配器在现有门控、内容安全和队列内构造 AccessContext，用现有中性请求构造 executor 输入。独立 verifier 使用宿主许可的核对模型或确定性函数。把正文、工件摘要、引用、投递目标编成不可变载荷交给监管，实际发送时验证同一载荷。将 QQ 的投递结果转换为 Receipt，不能把部分成功当成全部成功。保留现有 delivery 到 workspace 的锁顺序、最终回复规则与送达后历史结算。后台任务可由 Clockwork 定时调用 drain、pulse 和 flush。

## 运维

- 数据库及模型配置按实例显式传递。外部存储由创建者关闭。新建模块交由 HyperBot 组合，避免将运行中的同一个模块实例同时绑定给多个宿主。
- 所有 Unix 时间戳使用秒。自然语言时间默认 UTC+08，指定 IANA 时区时依赖宿主时区数据库。任务默认租约 30 秒，单步超时 60 秒。同步回调经线程执行，取消等待无法终止线程中的外部副作用。
- 监控任务 trace、监管 progress、候选 inspect_skill 和投递未确认状态。对权限撤销、长期等待、失败重试、预算耗尽、评测高风险及外部操作不确定设置宿主告警。
- 跨库写入分步完成。通过同一请求 ID、交付键和操作号重放及核对。任务记录和审查记录须保留到最后一次对账完成。跨库不提供全局原子提交或多节点分布式锁。
