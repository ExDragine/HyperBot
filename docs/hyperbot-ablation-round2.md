# HyperBot 第二轮消融与六阶段收敛

本轮从[第一轮七阶段实现](hyperbot-ablation.md)出发。SDK 与 QQ 私聊 Atlas 共用 Harness 的计划、审批和扫描器。SDK 提供只读学习快照，私聊保留原有偏好提示和可写的 SOUL 工作区，额外接入原生失败回执。群聊的工具装配、历史和投递规则保持原样。

[实施前数据](hyperbot-ablation-round2-results.json) · [实施后数据](hyperbot-convergence-round2-results.json) · [复现实验](../scripts/hyperbot_ablation_round2.py) · [私聊用法](atlas.md)

## 1. 让失败回执与证据一致

[本地工具](../utils/agents/pydantic_tools.py)先按现有规则分类和脱敏。[私聊运行时](../utils/agents/pydantic_runtime.py)用 [ReportToolErrors](https://pydantic.dev/docs/ai/harness/report-tool-errors/) 只捕获明确的只读失败。参数错误和不可用工具通过 [ToolFailed](https://pydantic.dev/docs/ai/api/pydantic-ai/exceptions/#toolfailed) 结束本次调用。只有本轮记录的工具名、调用编号和内容都匹配，才会把具体提示带回内部消息。

| 合成查询 | 原生 outcome | WorkLog | QQ 状态 | 可作证据 | 保留中文限流提示 |
|---|---|---|---|---|---|
| 私聊成功 | success | success | success | 是 | 不适用 |
| 收敛前私聊失败 | success | success | error | 否 | 是 |
| 收敛后私聊失败 | failed | failed | error | 否 | 是 |

对照组在未绑定私聊 Harness 的工具上保留原回执，群聊仍得到相同的中文提示。探针给这条路径额外挂了实验日志，未向生产群聊添加 WorkLog。测试同时检查上游错误详情未进入日志和回复。

在隔离的异常处理对照里，模型连续提出两次同一请求。默认捕获范围会让模拟的结果不明写入进入两次，限制到只读异常后，首次异常就中断。该对照未加载写入账本。实际私聊中，已批准但校验失败的调用记为失败，未执行写入。写入后丢失回执则保留待核对状态。

## 2. 只在计划变化时写入

[HarnessTurn](../packages/hyperbot/src/hyperbot/atlas/harness.py) 通过 [Hooks.after_tool_execute](https://pydantic.dev/docs/ai/core-concepts/hooks/) 监听 `write_plan`、`add_task`、`remove_task`、`update_task_status`、`update_task_statuses`。保留租约和 64 项上限。宿主直接修改计划时，在回调返回边界比较快照。工作流分别保存各阶段的计划。

样本写两次计划、执行五次查询、读一次计划，中途提问，关闭 SQLite 和 Agent 后重开并补答。普通和高级模式得到相同结果。

| 路径 | 模型调用 | 计划写入 | 查询时看到的状态 | 最终状态 |
|---|---:|---:|---|---|
| 原先逐工具保存 | 10 | 8 | 历史基线未采集中间状态 | 完成 |
| 当前定向钩子和快照比较 | 10 | 2 | 前四次进行中，最后一次已完成 | 完成 |
| 去掉钩子，仅保留回调边界保存 | 10 | 2 | 前四次为空，最后一次仍在进行中 | 完成 |

该样本的计划写入减少 75%，模型调用数、补答前后的步骤与完成记录一致。此数值只衡量计划快照，不代表所有数据库写入或端到端耗时。[Planning 事件](https://pydantic.dev/docs/ai/harness/planning/) 对照在流式模型上可以完成，非流式 FunctionModel 在请求流式接口时中断，因此保留兼容非流式的钩子。

## 3. 让 PlanMode 提交审批

[延迟请求桥接](../packages/hyperbot/src/hyperbot/atlas/deferred.py) 用 [plan_approval_requests](https://pydantic.dev/docs/ai/harness/plan-mode/) 读取退出计划的原生请求，删除工具验证前手工截获退出调用的分支。只给出文本计划时也要求本人确认。批准计划不会保存允许执行具体写操作的凭证。

实验中本人确认前写入 0 次，批准后 1 次。只挂载 PlanMode 的独立对照会提前公开并执行一次自定义写工具，因此仍用 [PLAN_TOOLS](../packages/hyperbot/src/hyperbot/atlas/advanced.py) 限制可见和可执行工具。测试覆盖空摘要、拒绝、夹带写入、补答和重启恢复。

## 4. 只读记忆和技能

[学习快照](../packages/hyperbot/src/hyperbot/learning/harness.py) 用 [Permissions](https://pydantic.dev/docs/ai/harness/permissions/) 拒绝写记忆和删除记忆，PrepareTools 同时隐藏两个工具。只用拒绝规则时写入被阻止，但模型仍能看到工具。移除两层保护后，模拟调用改变了内存副本。第二轮的合成技能目录使用 [ReadOnlyWorkspace](https://pydantic.dev/docs/ai/api/pydantic-ai/workspaces/#readonlyworkspace)，技能名称和正文保持一致，写文件、建目录和删除均在进入后端前被拒绝。[第三轮](hyperbot-ablation-round3.md) 已将 SDK 的纯文本方法改为按需加载的原生 Capability。复现脚本保留临时文件目录作为只读对照，并核对 SDK 提供的方法编号和正文。QQ 的可写 SOUL 工作区保持独立。

读取快照后撤回偏好，保留撤权检查时模型调用 0 次，只保留权限规则时仍调用 1 次。SDK 继续在请求模型、执行工具和处理输出时复核有效性。

## 5. 共用扫描器，区分用途

[QQ 私聊](../plugins/agent/private_learning.py) 与 [SDK 学习材料](../packages/hyperbot/src/hyperbot/learning/skills.py) 使用 [ArtifactScanner](https://pydantic.dev/docs/ai/harness/artifact-scanning/) 和各自的附加规则。普通对话只做凭证筛查。偏好写入、自动提取和召回额外检查注入指令及隐藏字符，忘记操作保留独立通道。

| 13 条合成文本 | 旧规则 | 仅默认 | 仅自定义 | 默认加自定义 |
|---|---:|---:|---:|---:|
| QQ 私聊 | 4 | 2 | 5 | 7 |
| SDK 共享学习 | 6 | 2 | 7 | 9 |

附加规则保留旧命中，规范化后多识别一条全角凭证。只使用默认规则会漏掉旧样本。命中数不能推算真实准确率或误报率。

## 6. 跨轮防重与回归

[ToolBudgets.refuse_repeats](https://pydantic.dev/docs/ai/harness/tool-budgets/) 把同一轮中两次相同的模拟写入压到一次。沿用会话编号和完整历史重新运行后，累计执行变为两次。因此保留按任务和参数登记的写入账本、已确认回执和未确认状态，允许查询工具重新读取最新数据。

在仓库根目录使用已安装锁定依赖的宿主环境复现。去掉 `--check` 可打印本次数据。

```powershell
.venv\Scripts\python.exe -I -X utf8 scripts/hyperbot_ablation_round2.py --check
```

Pydantic AI Slim 2.82.0、Harness 0.82.0 下，三个独立进程复现全部十组结果。第一轮脚本输出与[第一轮收敛存档](hyperbot-convergence-results.json)一致。[SDK 专项测试](../packages/hyperbot/tests/test_native_convergence.py) 和 [QQ 运行时测试](../test/integration/pydantic_runtime_test.py) 覆盖真实装配路径。实验使用临时目录、示例配置、合成账号和 FunctionModel，未连接在线模型、QQ 或生产数据库。
