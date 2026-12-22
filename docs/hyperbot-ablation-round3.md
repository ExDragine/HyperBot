# HyperBot 第三轮消融分析

**两项改动均已完成，本轮收敛到此结束。** 私聊证据判断与工作区共用虚拟路径解析。SDK 的纯文本学习方法通过原生 Capability 按需提供，已移除合成技能文件系统。监管队列、跨轮预算、撤权检查、投递授权和群聊行为保持原样。

[第一轮](hyperbot-ablation.md) · [第二轮](hyperbot-ablation-round2.md) · [第三轮脚本](../scripts/hyperbot_ablation_round3.py) · [改动前](hyperbot-ablation-round3-results.json) · [改动后](hyperbot-convergence-round3-results.json)

| 范围 | 原生候选 | 实验结果 | 建议 |
|---|---|---|---|
| 私聊查证 | FileSystem、工具来源、WorkLog | 同一技能文件的三种路径均排除，普通笔记仍可作为证据 | 已修复 |
| SDK 学习方法 | SkillDefinition 和延迟 Capability | 6 组目录样本一致，普通和高级 Atlas 都用 2 次模型请求完成 | 已替换 |
| SDK 撤权检查 | Hooks | 4 个撤权时点和正常路径的读数一致，仍需 3 个检查位置 | 保持当前实现 |
| 监管队列 | ConcurrencyLimiter | 全局限流丢失分区限制，双层限流丢失终审优先 | 保留 ReviewPool |
| SDK 与私聊工具预算 | ToolBudgets 和 UsageLimits | 仅靠单次运行计数，补答重启后多执行 1 次查询 | 保留持久计数 |
| 私聊发送 | OutputGuardrail | 正文通过时仍无法用正文许可提交 QQ 完整回复 | 保留投递前校验 |

## 私聊证据分类

[私聊证据过滤](../utils/agents/private_turn.py#L50) 按工具调用编号、名称和状态匹配实际回执，再排除内部工具与技能说明。旧逻辑只检查参数字符串是否以 `/skills/` 开头。[HarnessWorkspace](../utils/agents/harness_workspace.py#L106) 解析文件时则接受相对路径。现在两处都使用同一虚拟路径规范化函数，分类不修改原始参数或工具回执。

[实验](../scripts/hyperbot_ablation_round3.py#L325) 通过原生 FileSystem 读取临时工作区，再把每次读取分别作为一条查证请求的唯一回执，调用真实 [read_evidence](../plugins/agent/private_conversation.py#L235)。下表保留当时用计数器替代补证函数得到的历史数据。当前核验阶段已移除联网补证，脚本只记录证据状态。改动后的脚本仍在对照组调用工作区的 `realpath`，用于核对实际私聊判定。

| 文件参数 | 修复前状态 | 修复前补证次数 | 路径统一后的状态 | 补证次数 |
|---|---|---:|---|---:|
| `/skills/name/SKILL.md` | missing | 1 | missing | 1 |
| `skills/name/SKILL.md` | verified | 0 | missing | 1 |
| `./skills/name/SKILL.md` | verified | 0 | missing | 1 |
| `/notes.md` | verified | 0 | verified | 0 |

这里的 `verified` 是证据读取器给出的状态，最终模型审查和投递许可仍然独立。[私聊回归测试](../test/plugins/agent_private_test.py) 覆盖相对路径、重复分隔符、无效参数、普通笔记和相似目录名。解析失败的文件参数不贡献证据。

[WorkLog](https://pydantic.dev/docs/ai/harness/work-log/) 在 8 次调用中记录了 8 条成功结果，包括 2 次计划操作、1 次内部报告、3 次读取技能、1 次读取笔记和 1 次业务查询。修复前私聊采纳 4 条，统一路径后采纳 2 条。4 次文件读取都带相同的 `file_system.read_file` 类型。计划工具能从定义的 `capability_id` 识别，但内部报告和业务查询均没有来源标记。原生元数据能帮助分类，单靠成功状态或工具类型无法确定哪些内容能支持答案。

## SDK 的纯文本学习方法

[学习方法注册](../packages/hyperbot/src/hyperbot/learning/harness.py#L16) 使用 `SkillDefinition.render()` 和 [Capability 的 defer_loading](https://pydantic.dev/docs/ai/core-concepts/capabilities/)。每个方法保留校验、摘要编号、描述缩进和按编号去重排序。已删除两个合成目录类及其文件接口。

- [目录对照](../scripts/hyperbot_ablation_round3.py#L104) 覆盖单条、多行中文、重复、两条、逆序和加载前撤权。原生能力与临时目录中的 [Harness Skills](https://pydantic.dev/docs/ai/harness/skills/) 在工具名、说明、消息内容、调用参数、检查次数和结果上保持一致。撤权组均发出 1 次请求，未加载正文。
- [Atlas 对照](../scripts/hyperbot_ablation_round3.py#L132) 同时注入偏好与方法。普通和高级模式第一次请求都可见偏好、不可见正文，加载后才可见正文。两次均未公开写记忆、删记忆和写文件工具。
- 新数据中 `file_reference` 是测试专用的临时文件对照，`inline` 是 SDK 实际实现。生产代码不创建这些文件。QQ 内置技能仍从真实目录读取，私聊可写 SOUL 与偏好提示保持独立。

## 只改变写法的部分

[学习撤权策略](../packages/hyperbot/src/hyperbot/learning/harness.py#L47) 已使用原生 AbstractCapability。换成 [Hooks](https://pydantic.dev/docs/ai/core-concepts/hooks/) 后，正常样本同样请求模型 2 次、读工具 1 次、检查 4 次。依次在首个模型请求、执行工具、第二次模型请求、输出处理处撤权，两组均停止，已执行读取分别为 0、0、1、1 次。换成装饰器仍需维护同样的检查点。这里未覆盖所有第三方中间件排序，单独迁移的收益不足。

## 三个应保留的宿主边界

1. **监管队列。** [ReviewPool](../packages/hyperbot/src/hyperbot/supervisor/pool.py) 的对照将总并发设为 2、每分区并发设为 1。A 和 D 占用名额，依次排入 A 的第二次请求、B 的初审和 C 的终审，再释放 D。当前实现按 C、B、A 执行。单个 [ConcurrencyLimiter](https://pydantic.dev/docs/ai/api/pydantic-ai/concurrency/) 按 A、B、C 执行，A 同时占用两个名额。按分区再套全局限流后按 B、C、A 执行，终审优先仍然丢失。
2. **跨轮工具预算。** [实验](../scripts/hyperbot_ablation_round3.py#L257) 设总额为 2，首次查询和提问用完额度，关闭 SQLite 与 Agent 后重建并补答。当前普通和高级模式都阻止第二次查询。只移除工具持久计数，保留请求计数和 UsageLimits 并启用 [ToolBudgets(total=2)](https://pydantic.dev/docs/ai/harness/tool-budgets/)，两种配置都多执行一次。可以继续用原生预算限制单次运行，同时保留[任务级登记](../packages/hyperbot/src/hyperbot/atlas/harness.py#L155)。
3. **私聊发送许可。** [SDK 已提供](../packages/hyperbot/src/hyperbot/supervisor/__init__.py#L502) [OutputGuardrail](https://pydantic.dev/docs/ai/harness/guardrails/)。实验中模型正文通过检查，但按正文取得的许可不能提交[完整 QQ 回复](../plugins/agent/private_conversation.py#L91)。按完整回复取得的许可可以提交原件，单独修改附件字节、引用或收件人均被拒绝。实验仅提交到内存输出。继续保留发送前的授权复核、实际送达回执和失败处理。

## 复现与限制

使用宿主已安装锁定依赖的开发环境，在仓库根目录执行。去掉 `--check` 可打印 JSON。

```powershell
.venv\Scripts\python.exe -I -X utf8 scripts/hyperbot_ablation_round3.py --check
```

使用 Pydantic AI Slim 2.82.0、Harness 0.82.0、FunctionModel、示例配置、合成账户和临时存储。7 组结果在 3 个独立进程中复现。对照调用实际 SDK、原生 Agent 和 QQ 的指定函数，未连接真实 QQ、外部模型或生产数据库。结论针对这些行为样本，未评估在线模型质量、长期负载或版本升级。
