# 迁移与验证对照

参考 agent-systems-20261216 的 README、PARITY、各项目 DESIGN、RUNTIME、类型声明、示例和测试。以下按服务端行为分组，对照 Python 回归用例。表中用例验证代表性路径，尚未逐条复跑原项目的所有场景。

| 原项目行为 | Python 接口 | 验证入口 |
|---|---|---|
| 原生计划、补答恢复、调用预算 | Planning / Goal / UsageLimits | test_harness.test_harness_pause_resume_with_plan, test_native_output_budget |
| 只读记忆、按需技能和成员隔离 | Memory / deferred Capability / SubAgents | test_harness.test_harness_planning_memory_skills_and_verification, test_native_reads_and_delegation |
| 独立宿主接入、撤回、补证后复核 | capabilities / output_guardrail | test_harness.test_host_harness_capabilities, test_invalid_native_review_fails_closed |
| 全流程模型调用 | HyperBot.from_models | test_harness.test_harness_learning_and_native_review |
| 主动判断、只读工作、丢回执恢复 | Atlas.report / reconcile | test_tasks.test_read_recovery |
| 后台任务、断连补答、去重、独立验收 | submit / drain / answer | test_tasks.test_restart |
| 执行检查点、租约、取消与撤权 | tick / pause / cancel | test_tasks.test_control_during_step, test_boundaries.test_lost_grant |
| 成员隔离和局部恢复 | delegate / trace | test_boundaries.test_member_checkpoint |
| 受限长期执行 | delegated / grant | test_boundaries.test_offline_delegation |
| 通知、回执、已读与定位 | messages / flush / locate | test_tasks.test_watch_and_inbox |
| 条件跟进、中文续问、状态版本 | chat / preview / confirm / pulse | test_tasks.test_follow_intent |
| P0 来源校验及撤权 | begin / finish / select_history / collect | test_learning.test_history |
| P1 长期要求、反例、遗忘和提案 | remember / recall / decide | test_learning.test_memory, test_consolidate |
| 在途学习撤销 | revoke / collect | test_learning.test_withdrawal_during_extraction |
| P2 训练材料隔离与正反例 | prepare | test_learning.test_skills |
| P3 角色分离、回退和停用 | publish / rollback | test_learning.test_skills |
| P4 固定分组、试用窗口和统计 | begin_trial / inspect_skill | test_learning.test_skills |
| 可选 PostgreSQL 学习状态 | PostgresLearningStore | test_postgres，需独立服务 |
| 目标修订、回执配对、证据依赖 | Session.append / collect | test_supervisor.test_events, test_dependent_fact |
| 实际提交校验和简单问答 | check / commit / stream_simple | test_supervisor.test_review, test_simple |
| 观察模式、审查预算和旧裁决 | guarded / ReviewPool | test_boundaries.test_shadow, test_timeout, test_stale_review |
| 分段、回放、日志 | sections / benchmark_replay / attach | test_boundaries.test_sections, test_supervisor.test_replay, test_journal |
| 组合、补证、送达与对账 | HyperBot.run / commit | test_runtime.test_background_restart, test_runtime.test_unknown_delivery, test_boundaries.test_manual_resolution |
| 独立安装、模型适配 | scripts/check_dist.py, OpenAIModel | test_runtime.test_provider，离线示例 |

## 兼容范围

- 合并两套服务端入口，保持 Python 风格的函数和字段名称。前端面板、原始数据库、Node 模块及其依赖没有复制进发行包。
- 通过宿主授权回调实现委托、审批人资格与业务权限。由宿主验证真实人员和长期授权引用，SDK 不签发外部平台登录令牌。
- 中文跟进解析覆盖常用日期时间和示例业务编号。复杂业务路由由宿主解析成 Rule。指令提取以本人明确表达和注入的 extractor 为准。
- 本地回放、证据读取与验收使用合成输入。真实通知渠道、模型、生产规模、跨节点恢复和全部原始场景的等价性需要接入项目另行验证。
