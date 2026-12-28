# 通讯、会话编排与 Harness

QQ 继续由 NoneBot2 和 Milky 收发消息。三个部分通过进程内的 Python 接口协作，共用现有的 Pydantic AI 执行流程。部署、配置、数据库和启动命令不变，无需 ACP、AHP 或额外的服务进程。

| 层次 | 入口 | 输入与职责 |
| --- | --- | --- |
| 通讯 | [handlers.py](../plugins/agent/handlers.py) | 从 Milky 事件提取身份、原文、消息段及延迟下载器。接入存储与网关，按结果准备媒体，绑定平台发送回调。 |
| QQ 会话 | [session_admission.py](../plugins/agent/session_admission.py)、[qq_request.py](../plugins/agent/qq_request.py)、[QqTurnService](../plugins/agent/qq_orchestration.py) | 处理准入、去重、取消、排队、撤回、历史和送达结算。下载后的请求只带所需的数据和当轮调度状态。 |
| 通用编排 | [ConversationOrchestrator](../utils/agent_orchestration.py) | 通过[协议](../utils/agent_protocol/ports.py)读取历史、复用门控结果或执行策略、调用一次 `AgentCore`，根据回执写入已送达正文。 |
| QQ 权限与投递 | [QqConversation](../plugins/agent/qq_conversation.py)、[QQ 适配器](../plugins/agent/adapters/qq.py) | 核对当轮身份、权限、工作区和目标，绑定私聊或群聊策略，校验发送条件并把工件转换为平台消息。 |
| Harness | [HyperBotCore](../utils/agents/neutral_core.py)、[HyperBotRuntime](../utils/agents/runtime_gateway.py)、[ChatEngine](../utils/agents/cognitive.py) | 转换输入，按[入口策略](../utils/agents/entry_policy.py)授予工具、工作区、记忆和预算，通过 [Agent.run](../utils/agents/pydantic_runtime.py)执行，返回正文、工件和用量。 |

## 一条 QQ 消息

1. 消息先落库，回复网关在媒体下载前运行。群聊主动参与最多取四条历史来判断。生产入口最初拒绝执行，网关通过后把同一个 `GateDecision` 交给编排器。排队后按持久轮次重建模型历史。
2. `QqSource` 保存机器人账号、成员角色、是否直接呼叫和作者原文。转发、引用、附件说明、OCR 和语音转写可补充模型输入，不能选择或代答 AskUser。门控后群通道丢弃原始事件，`QqRequest` 不传递 Milky 事件。
3. 编排器通过 `HistoryStore`、`PlatformToolProvider`、`AgentCore` 和 `DeliveryPort` 处理单轮请求。QQ 把权限和一次性投递绑定到同一个 `QqConversation`。执行前核对账号、群号、发言者、角色、消息序号、工作区、入口和点名状态。模型参数、历史元数据和能力名称不授予身份。
4. 私聊在投递锁内获取工作区锁。群聊按机器人和群号串行，释放工作区锁后再取投递锁。执行和投递前复核取消、撤回及成员变化。发送时清除当前执行权限，核对回复对象、投递目标和文件版本。
5. 只有确认送达的正文进入助手历史。媒体失败但正文已送达时，记录实际正文和部分失败状态。已送达的追问才登记可续答的消息号。结果未知时不重跑整轮、不补发、不重放有副作用的操作。见[投递规则](message_flow.md)和[持久会话](agent-sessions.md)。
6. QQ 不订阅 `progress_reporter`。低额度提醒在成功送达后独立发送，按 QQ 号和周次去重。未点名群聊不发额度提醒。群聊处理表情沿用原规则。

## QQ 平台服务与权限

[QqServices](../utils/qq_services.py) 由宿主传给 `ChatEngine`，经冻结的 `AgentContext` 供工具读取。生产入口显式注入 [MilkyServices](../plugins/agent/adapters/milky_services.py)。旧 QQ 调用方未注入时，在需要平台资源时才解析同一实现。

- 账号按当轮机器人 ID 实时获取，断线或账号不匹配时拒绝操作。敏感账号操作核对超级用户，群管理继续向平台复核请求者权限。平台工具仍使用现有 QQ API 方法。
- 消息检索需要绑定账号和会话。宿主提供检索、撤回过滤、历史附件暂存、群唤醒词、提及和任务管理操作。自动任务管理仍校验任务归属。工具不从模型参数接收数据库、客户端或权限对象。
- [文件访问接口](../utils/agent_files.py)按会话挂载和撤回限制解析路径。手动 OCR 额外核对本轮 [HarnessWorkspace](../utils/agents/harness_workspace.py)，只通过 SDK 读取匹配的文件。群聊只读文件，按机器人和群号挂载群笔记。只读文档子代理不继承主代理工具。受限定时任务、日报及恢复总结沿用各自的能力范围。
- 本地媒体工具和技能返回 `ToolResult` 中的 [AgentArtifact](../utils/agents/artifacts.py)。运行时只采纳可信本地回执和支持的模型媒体。QQ 投递端按原顺序构造消息段，保留文件名、来源、语音标注与表情 ID。普通字典和 MCP 返回值不能触发发送。

## 在其他宿主中调用

已有消息和投递系统的宿主可以实现[应用端口](../utils/agent_protocol/ports.py)，在 `ConversationOrchestrator.handle()` 中传入自己的历史、回复策略和投递实现。已提前执行门控时传入 `GateDecision`。只需要一次模型调用时，可以直接调用 `HyperBotRuntime.prompt()`。

下面的函数使用项目的 `env.toml` 和模型路由，调用时会产生模型请求。独立入口要显式传入非 QQ 的 `ConversationRef`。省略会话的旧调用保留 QQ 兼容行为。

```python
from utils.agent_protocol import ConversationRef, Participant
from utils.agents.runtime_gateway import AgentRuntimeRequest, HyperBotRuntime

runtime = HyperBotRuntime()


async def ask(text: str, user_id: str):
    return await runtime.prompt(AgentRuntimeRequest(
        prompt=text,
        conversation=ConversationRef("local", "example", "private", user_id),
        principal=Participant(user_id, user_id),
        allow_local_tools=False,
        allow_native_web_search=False,
    ))
```

- 独立宿主负责鉴别用户、构造会话身份、保存历史和投递。未指定工作区键时按平台、账号、租户和会话标识派生。不要让外部用户指定工具对象、入口策略或工作区键。
- 如需使用本地工具，开启 `allow_local_tools` 并在工作目录准备 `mcp.json`。未接入外部工具时使用 `{}`。通用工具和技能可以独立加载，QQ 模块及其专用 Provider 工具在导入前排除。QQ 技能说明不会自动装配，QQ 工具名也不能通过工具覆盖或 MCP 重名重新加入。
- 直接调用可按需传入 `progress_reporter`。结果中的 `status`、`text`、`artifacts` 和 `usage` 描述执行结果。平台自行确认送达。独立宿主退出时应关闭使用过的共享资源，包括 [HTTP 客户端](../utils/http_client.py) 和按需启动的浏览器。

相关用例见[独立入口](../test/integration/standalone_harness_test.py)、[编排与投递](../test/plugins/qq_orchestration_test.py)及[中性请求转换](../test/utils/agent_neutral_core_test.py)。
