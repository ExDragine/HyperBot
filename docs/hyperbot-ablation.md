# HyperBot 自研能力消融分析

## 七阶段收敛结果

[变更前数据](hyperbot-ablation-results.json) · [收敛后数据](hyperbot-convergence-results.json) · [专项回归测试](../packages/hyperbot/tests/test_convergence.py)

| 阶段 | 已接入 SDK 与私聊的实现 | 验证与保留边界 |
|---|---|---|
| 1. 审批和补答 | 独立 SDK 和宿主共用 Agent.run。单个待批准操作走 DeferredToolRequests 和 DeferredToolResults，选择题使用 AskUser | 合成任务完成所需的模型调用从 3 次降至 2 次。审批前执行 0 次，审批后执行 1 次。保留自由补答、旧任务、多调用暂停、本人校验和写前登记 |
| 2. 评测 | 技能与工作流使用同一 Pydantic Evals 执行器 | 三个留出样例依次通过、未通过、通过。异常或缺失判定不提交本批结果。保留独立评判和版本核对 |
| 3. 存储 | 任务库升级到 v2。日志、成果、回执和操作结果单独存储，计数及心跳只读写主状态 | 旧库升级、隔离、删除、事务回滚均有测试。主状态仍保存任务历史和元数据 |
| 4. 电脑 | POSIX 新会话采用 DockerContainerBackend，已登录浏览器实现 ComputerUse 的 Display 协议 | Windows 与旧容器保留兼容路径。容器使用模拟后端验证。离线 Edge 实测点击、滚动、按键、遮罩截图和密码框拒绝 |
| 5. 应用 | GitHub 和 Google Workspace 的原生工具集经 NativeRead 读取固定资源 | 离线替换远端连接，验证 GitHub、Gmail、Calendar 的参数固定、账号隔离和写工具过滤。继续支持独立的固定 HTTPS 接口 |
| 6. 后台 | 两类 SDK 任务共用 Lease 的领取标记、有效性检查、续租、失效取消和清理 | 保留各自队列、投递、撤权和持久状态机。续租失败时取消在途协程 |
| 7. 复测 | 使用下方命令在三个独立进程复跑，输出一致 | 每组 baseline 表示脚本运行时使用的 SDK。历史基线单独存档。实验未连接真实模型或外部账号 |

存储实验改为在真实任务的 work_log 字段放置日志，用任务状态接口更新计数。日志分别为 0、10 万和 100 万字符时，十次更新累计序列化量均为 451 字节。旧探针把日志放在分区顶层，因此比较时应关注序列化量是否随日志长度增加。该数字不代表磁盘写入量或响应延迟。

## 收敛前的分析记录

以下为改动前的实验记录。涉及代码位置、可选依赖和替换建议时，以上方结果和当前实现为准。

**优先收敛工具审批和评测执行，保留身份授权、写操作回执、证据监管与发布决策。** 容器和应用接入有可用的现成组件，适合通过可选适配器验证。暂不建议替换整个任务系统。

分析范围为 [SDK](../packages/hyperbot/README.md) 与 [QQ 私聊 Atlas](atlas.md)。下列替换均在独立实验进程内完成，生产路径和群聊行为未改动。

## 实验方法

在仓库根目录使用已有的宿主开发环境运行 `uv run --locked --group dev python -I scripts/hyperbot_ablation.py`。本次直接使用根目录虚拟环境的 Python 3.14，Pydantic AI 2.82.0、Harness 0.82.0、APScheduler 3.11.3。脚本显式导入本仓库 SDK。对照组用当前实现，另一个组每次只移除指定行为或换入候选组件。协议替换会同时改变恢复方式，不能把请求数差异归因于单个类。

[实验脚本](../scripts/hyperbot_ablation.py) · [实测 JSON](hyperbot-ablation-results.json) · [原项目迁移范围](../packages/hyperbot/docs/parity.md)

三次独立进程输出一致。使用确定性 FunctionModel、合成资料、内存库和临时 SQLite。工具写入是进程内计数，重启实验关闭并重建存储连接与 Agent。原生审批通过序列化消息历史重建 Agent。没有使用真实账号、模型服务或生产数据。结果说明调用与状态变化，不估算真实模型准确率、费用节省比例或峰值吞吐。

## 可以替换哪些部分

| 自研点 | 实际对照结果 | 建议与保留条件 |
|---|---|---|
| [审批与恢复](../packages/hyperbot/src/hyperbot/atlas/harness.py#L169) | 当前模型提出调用、获批后重提、根据结果回答，共 3 次请求。原生 `Permissions` 配合延迟调用共 2 次。两者均在审批前执行 0 次，首次有效批准后执行 1 次 | 优先迁移普通工具的暂停和恢复协议。保留 QQ 本人身份校验、参数及配置摘要、过期、撤权和回执。详见 [Permissions](https://pydantic.dev/docs/ai/harness/permissions/) 与 [Deferred Tools](https://pydantic.dev/docs/ai/deferred-tools/) |
| [交互式补答](../packages/hyperbot/src/hyperbot/atlas/harness.py#L395) | 原生提问能在新 Agent 中恢复，给出两项候选后仍能回答第三个城市。0 或 1 个选项在创建问题时被拒，2 或 5 个选项可用 | 用 [AskUser](https://pydantic.dev/docs/ai/harness/ask-user/) 处理选择题。保留开放问题、QQ 编号、补答归属、手动登录和旧任务恢复。不要虚构选项来迁就协议 |
| [流程离线试用](../packages/hyperbot/src/hyperbot/runtime/workspace.py#L131) | 同一生成器、同一判定函数、三份留出材料，现有循环与 [Pydantic Evals](https://pydantic.dev/docs/ai/evals/evals/) 均为通过、失败、通过 | 用 Dataset 统一执行、收集结果和报告。[私有技能](../packages/hyperbot/src/hyperbot/learning/lab.py#L80) 已经使用它。保留独立样本、反馈、旧版基线、结果哈希和升级门槛。测试未证明模型评审质量 |
| [周期时间计算](../packages/hyperbot/src/hyperbot/atlas/routines.py#L48) | 6 个 UTC 偏移、4 个执行时刻、每天或工作日、14 天覆盖闰日、5 种时间边界，共 3,360 例。直接调用 CronTrigger 有 576 例恰好命中当前时刻。查询起点后移 1 微秒后差异为 0 | [APScheduler CronTrigger](https://apscheduler.readthedocs.io/en/3.x/modules/triggers/cron.html) 可负责宿主复杂日历。SDK 的固定时差算法很短，现阶段不值得新增强依赖。未测夏令时和节假日 |
| [成员消息确认](../packages/hyperbot/src/hyperbot/atlas/advanced.py#L174) | 非流式模型加 BufferedPeers，成员两次分别看见、没看见同一条消息。直接换 [Peers](https://pydantic.dev/docs/ai/harness/peers/) 时模型报缺少流式实现。提供流式实现后两次结果与当前一致 | QQ 当前保留适配器。能支持流式请求并验证用量、中断、恢复后再移除对私有字段的访问。此次只测当前运行内消息，长期信箱和父任务唤醒仍属业务逻辑 |
| [任务日志存储](../packages/hyperbot/src/hyperbot/atlas/advanced.py#L90) | 同一条记录追加两次，TaskLog 与 FileWorkLogStore 均只保留一条。测试上限 4 字符，输入 6 字符，前者留 4 且丢弃参数，后者留 6 且保留参数 | [WorkLog](https://pydantic.dev/docs/ai/harness/work-log/) 继续负责记录和检索。可抽出独立日志表或包装原生存储。必须补齐参数清除、容量限制、所有者隔离、租约校验及任务删除 |

### 最值得保留的三个约束

1. **执行前登记和防重。** 原生托管审批只传布尔值时没有执行，传入本人批准元数据后执行一次。把相同历史和批准结果再次提交到新 Agent，累计执行两次。元数据由宿主在核对身份后产生，它本身不能验证 QQ 身份。独立故障实验保留 [StepPersistence](https://pydantic.dev/docs/ai/harness/step-persistence/)，模拟写入已发生但回执丢失。重启后重复同一动作，保留 [reserve_effect](../packages/hyperbot/src/hyperbot/atlas/harness.py#L229) 执行 1 次，只移除该登记则执行 2 次。两组任务都显示阻塞，恢复摘要中的未决工具列表都为空。该测试模拟工具异常，并未模拟操作系统断电。继续保留任务级登记、[投递 outbox](../packages/hyperbot/src/hyperbot/core/delivery.py) 和回执核对。接收方没有幂等键或查询接口时，保留结果未知状态。
2. **跨任务额度。** 同一所有者当天两个单次请求任务，每轮请求上限保持为 1。开启日额度 1 时，首个完成、第二个阻塞。只关掉日额度后两个都完成。[按所有者累计的计数](../packages/hyperbot/src/hyperbot/atlas/harness.py#L147) 不能交给单次运行预算。
3. **证据补齐与撤权。** 使用始终放行的模拟评审，比较 [review_candidate 与 check](../packages/hyperbot/src/hyperbot/supervisor/__init__.py#L486)。有效资料在补读一次后通过，关闭补读后无法通过。返回已撤销资料时两组都拒绝。保留来源、版本、完整性、一次补证和最终正文许可。这个实验没有测外部搜索质量。

### 一个比删除代码更有价值的存储改动

[SQLiteStore._apply](../packages/hyperbot/src/hyperbot/storage/__init__.py#L55) 每次修改都会重新编码整个分区。实验在同一合成分区内仅修改十次计数器，测量实际送入 SQLite 的 JSON 正文字节数。

| 分区中不变的 ASCII 日志字符数 | 十次累计序列化字节 |
|---:|---:|
| 0 | 391 |
| 100,000 | 1,000,391 |
| 1,000,000 | 10,000,391 |

这项指标没有计算 SQLite 页、WAL 或实际磁盘写入。建议先把大日志和作品内容迁出频繁更新的状态行，再考虑更换存储引擎。先用同库独立表、按所有者和任务索引，保留版本判断与事务。验收时应看到计数器更新的序列化体积不再随日志增长，同时能原子清理、拒绝旧租约写入。

## 有成熟设计可用，尚未验证等价性

下表来自锁定版本的包源码、项目调用链及官方文档。没有连接外部服务。组件存在只能说明可以复用某层接口。

| 现有实现 | 可以复用的设计 | 不应一并移除的部分 |
|---|---|---|
| [DockerPython 与 DockerSession](../packages/hyperbot/src/hyperbot/atlas/computer.py#L211) | [DockerContainer](https://pydantic.dev/docs/ai/harness/docker-container/) 支持工作区生命周期、引用恢复、命令与文件操作。先对持续会话做试验 | 原生默认允许联网，必须显式关闭。镜像摘要、非 root、文件挂载、资源限额、超时清理、用户隔离和销毁需逐条验证。一次性 Python 仍可继续走受限执行器，普通计算已用 Monty |
| [浏览器和桌面动作](../plugins/agent/private_desktop.py#L117) | [ComputerUse](https://pydantic.dev/docs/ai/harness/computer-use/) 已有显示器和输入协议。可以让现有浏览器实现受限的屏幕适配器。新建匿名浏览器可评估 [CDP Browser](https://pydantic.dev/docs/ai/harness/cdp-browser/) | 已登录远程会话的账号独占、页面精确匹配、遮罩、本人接管和凭据引用。不要把原始 CDP 命令开放给已有登录态的模型 |
| [应用连接器](../plugins/agent/private_desktop.py#L47) | [GoogleWorkspace](https://pydantic.dev/docs/ai/harness/google-workspace/) 提供 Gmail 和 Calendar 等服务的 MCP 工具，[GitHub](https://pydantic.dev/docs/ai/harness/github/) 支持工具集和按请求鉴权 | 现有固定 GET 别名只批准一个资源。两种原生集成都要显式设为只读、裁剪工具、绑定本人令牌并限制回传范围。给定别名的授权不能扩展到整个邮箱或仓库。保留专用 POST、发布、OAuth 生命周期管理 |
| [SDK 全流程后台队列](../packages/hyperbot/src/hyperbot/runtime/background.py#L117)、[Atlas 任务](../packages/hyperbot/src/hyperbot/atlas/__init__.py#L334)、[私聊轮询](../plugins/agent/private_worker.py#L375) | 两个 SDK 层都有领取、租约和续租。先抽出共享机制。多进程长任务再评估 [Pydantic AI Durable Execution](https://pydantic.dev/docs/ai/capabilities/durable_execution/overview/) 或 [Temporal](https://docs.temporal.io/durable-execution) | 私聊 worker 直接驱动 Atlas，外部 SDK 还要处理完整审查及投递，两种任务生命周期不同。保留请求编号、取消撤权、重启、通知账本。不能仅凭两处 tick 就断定任务被双跑 |
| [例行、提醒与主动建议](../packages/hyperbot/src/hyperbot/atlas/routines.py) | 短时等待可用 [Timers](https://pydantic.dev/docs/ai/harness/timers/)，日历表达式复用宿主调度器 | 默认计时器只覆盖当前运行。保留跨进程订阅、快照差异、已签名事件去重、安静时间、建议频率和本人确认 |
| [个人技能](../packages/hyperbot/src/hyperbot/learning/lab.py)、[共享技能试用](../packages/hyperbot/src/hyperbot/learning/skills.py)、[流程实验](../packages/hyperbot/src/hyperbot/runtime/workspace.py#L128) | 用 [Skills](https://pydantic.dev/docs/ai/harness/skills/) 和 [Memory](https://pydantic.dev/docs/ai/harness/memory/) 加载，评测共享 Dataset。生成可复用能力可考察 [Capability Creation](https://pydantic.dev/docs/ai/harness/capability-creation/) | 私有代码执行、多人分组试验、本人留出验证各有目的。保留来源同意、撤回传播、样例隔离、发布审批、回滚。私聊流程试用与 SDK 分组实验不能互相替代 |
| [团队](../packages/hyperbot/src/hyperbot/atlas/team.py) 与 [跨任务派发](../packages/hyperbot/src/hyperbot/atlas/harness.py#L332) | 当前轮次委派已使用 SubAgents、DynamicWorkflow、Peers。继续复用原生调度、工具和上下文传递 | 角色授权版本、长期记录、子任务权限交集、暂停父任务和结果归并均需持久状态 |
| [作品库](../packages/hyperbot/src/hyperbot/runtime/workspace.py#L52) | 版本号、不可变快照和条件更新是成熟的数据建模方式。按需将内容改为独立行或按摘要存储 | 小型私有作品库已有容量及版本限制。没有分支、合并或对外协作需求时，无需再引入 Git 服务 |

## 建议的改动顺序

1. **先验证审批协议的替换。** 在 [私聊工具入口](../utils/agents/pydantic_runtime.py#L249) 试一个本地可逆操作，原生审批仅生成待确认请求。QQ 侧恢复前重新检查本人、任务、参数、工具配置版本和权限。保留写入登记。用重复确认、审批后改参、过期、拒绝、任务取消、回执未知及重启验证。验证通过前不切换写操作。
2. **统一评测并分离大对象。** 新旧评测器并行读同一份离线样本，比较每一条结果、错误、超时和缺失项，禁止双发外部动作。先迁移日志，再迁作品。用序列化体积和任务读写延迟检验收益。
3. **只在有真实环境时迁移连接器和桌面。** 先对同一只读资源做结果、范围及跨用户隔离对照，再单独验证容器生命周期。保持固定别名可用。没有通过功能和权限用例时，继续保留已有实现。
4. **推迟基础设施更换。** 当前没有跨节点吞吐或恢复数据证明需要引入新的调度集群。先统计租约过期、恢复耗时、排队延迟和未知回执率。所有改动应限定在 SDK 与私聊，群聊继续走原有路径。
