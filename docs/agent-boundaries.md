# 通讯、会话编排与 Harness

NoneBot2 和 Milky 负责收发消息，Pydantic AI Harness 作为独立的 ACP 服务执行。同一项目管理依赖与配置，两端隔离持久化数据。详见[部署与迁移](deployment.md)。

| 层次 | 入口 | 输入与职责 |
| --- | --- | --- |
| 通讯 | [handlers.py](../plugins/agent/handlers.py) | 从 Milky 事件提取身份、原文、消息段及延迟下载器。接入存储与网关，按结果准备媒体，绑定平台发送回调。 |
| QQ 会话 | [session_admission.py](../core/application/qq/session_admission.py)、[qq_request.py](../core/application/qq/qq_request.py)、[QqTurnService](../core/application/qq/qq_orchestration.py) | 处理准入、去重、取消、排队、撤回、历史和送达结算。下载后的请求只带所需的数据和当轮调度状态。 |
| 通用编排 | [ConversationOrchestrator](../core/application/orchestration.py) | 通过[协议](../core/contracts/ports.py)读取历史、复用门控结果或执行策略、调用一次 `AgentCore`，根据回执写入已送达正文。 |
| QQ 权限与投递 | [QqConversation](../core/application/qq/qq_conversation.py)、[QQ 适配器](../core/adapters/milky/bindings/qq.py) | 核对当轮身份、权限、工作区和目标，绑定私聊或群聊策略，校验发送条件并把工件转换为平台消息。 |
| ACP | [HyperBotCore](../core/application/neutral_core.py)、[AcpRuntime](../core/bridge/client.py)、[HarnessAgent](../core/bridge/worker.py) | 传递当轮输入、已确认的历史、授权、工具回调和执行结果。 |
| Harness | [HyperBotRuntime](../core/runtime/runtime_gateway.py)、[ChatEngine](../core/runtime/cognitive.py) | 按[入口策略](../core/runtime/entry_policy.py)授予工具、工作区、记忆和预算，通过 [Agent.run](../core/runtime/pydantic_runtime.py) 执行。 |

## ACP 进程边界

[客户端](../core/bridge/client.py)使用官方 `agent-client-protocol` SDK 连接[服务端](../core/bridge/worker.py)。每个 Bot 复用一条可并发执行多轮任务的 ACP 连接。每条连接有独立的会话和回调表。本地由 Agent 插件通过 SDK 创建进程和私有 stdio 管道，在关闭时回收进程。远程只接受 `/acp` 上的 WebSocket 升级，始终验证双方证书，拒绝带浏览器 Origin 的请求。每条 JSON-RPC 消息作为一条 WebSocket 文本消息发送。凭据代表可信 QQ 宿主身份，不能发给普通用户。

1. 双方通过 `initialize` 协商 ACP v2 Preview 和 `hyperbot.qq/v3` 扩展。双方固定使用官方 Python SDK 的 `acp.experimental.v2`，拒绝 v1。每轮新建 `session/new`，会话只接受一条新消息。相同幂等键再次提交只返回原 `messageId`，不会重新执行。正文、图片、音频、嵌入资源和链接使用 ACP 内容块。已确认历史、可信授权和期限经 [版本化元数据](../core/bridge/wire.py) 传递。仅允许已登记的日报输出模型，工具函数、模型类和平台实例不能序列化进请求。
2. [平台回调](../core/bridge/platform.py) 按会话号查找宿主保存的身份。Harness 通过 `_qq/tool` 请求已登记的 QQ 工具。宿主复核群目标和权限，重新构造上下文，敏感操作沿用实时校验。定时任务和日报没有平台回调权。额外的 `_model/*` 和 `_quota/*` 请求分别处理辅助模型和额度操作。
3. [ACP 交互](https://agentclientprotocol.com/protocol/v2/draft/prompt-lifecycle)中，`session/prompt` 受理后立即返回 `messageId`。客户端在提交前注册更新处理，核对 `user_message` 的编号，从 `agent_message` 取得正文，等到 `state_update` 的状态为 `idle` 且原因为 `end_turn` 后才读取结果和工件。`cancelled` 与 `error` 均不投递模型正文。QQ 发送前调用 `_qq/verify` 校验工作区版本。正文送达后通过 `_qq/delivered` 登记追问来源并清理已完成的恢复记录。无论是否送达，都关闭本轮会话。投递结算与历史仍以 QQ 回执为准。
4. 取消时撤销宿主回调权限并发送 `session/cancel`。断线时放弃当前请求，下一轮按需重建连接。没有进程内回退。投递或工具结果不明时，先核对平台记录。

[Harness 内置 ACP 适配器](https://pydantic.dev/docs/ai/harness/acp/)自行维护模型会话。为保证撤回、权限和已送达历史的一致性，项目使用 ACP SDK 实现上述业务扩展，复用原生 `Agent.run`。[协议测试](../test/integration/acp_worker_test.py)覆盖了标准客户端、QQ 对话、拒绝越权、取消和断线。

### WebSocket 传输

两端用 `websockets` 建立双向 TLS 连接。可选令牌按 [RFC 6750](https://www.rfc-editor.org/rfc/rfc6750#section-2.1) 在 WebSocket 升级请求的 `Authorization` 头中发送。令牌校验失败返回 HTTP 401。

锁定的 ACP Python SDK 1.2.0 的 WebSocket 工厂不接受客户端 SSL 上下文。[传输适配器](../core/bridge/endpoint.py)只处理已认证连接的 JSON 文本消息和断线通知。请求分发、响应关联、取消及 v2 类型校验使用[官方 SDK](https://agentclientprotocol.github.io/python-sdk/experimental-v2/)。断线时撤销会话授权，唤醒等待终态的请求。

### 公开协议与 QQ 扩展

持有可信凭据的客户端可直接使用 ACP v2。一轮对话从 `initialize`、`session/new` 到 `session/prompt`，收到 `state_update` 的 `idle` 终态后用 `session/close` 关闭。普通会话支持文本、图片、音频，服务端生成隔离会话标识，禁用本地工具、原生联网和 QQ 扩展。一次会话只插入一条用户消息，后续使用新会话。模型请求仍可能产生费用。不要把宿主证书分发给第三方。

Bot 与 Harness 在 `initialize` 的 `capabilities._meta` 中双向确认 `hyperbot.qq/v3`。扩展标记用于协商能力，本地依靠宿主持有的子进程管道确定对端，远程通过 WSS 双向 TLS 认证。QQ 工具、撤回、历史授权、用量结算和送达回执经已协商的扩展处理。可选进度通过 `session/update` 的 `notice` 通知，仅交给主动订阅的调用方。

| 业务数据 | ACP 载体 |
| --- | --- |
| 用户和助手正文 | `text` |
| 图片与音频 | `image`、`audio` |
| 视频与文件字节 | `resource`，使用独立的 URN 和内嵌 blob |
| 远程工件 | `resource_link`，只接受 HTTP(S) |
| QQ 表情编号、附件说明 | 对应内容块的 `_meta` |
| 送达确认、文件版本复核 | `_qq/delivered`、`_qq/verify` |

### 附件和工件

Bot 持有授权路径列表，`_qq/attachment` 逐个核对当前会话、路径和群撤回状态。Harness 将收到的字节写入当前轮次临时目录，单文件最多 100 MiB。群聊继续只读，长期笔记与临时附件分开。QQ 上传工具使用当次调用的临时文件。回复中的本地工件按字节传输，Bot 拒绝服务端返回的本地路径。两端无需互挂目录或共享数据库。

## 一条 QQ 消息

1. 消息先落库，回复网关在媒体下载前运行。群聊主动参与最多取四条历史来判断。生产入口最初拒绝执行，网关通过后把同一个 `GateDecision` 交给编排器。排队后按持久轮次重建模型历史。
2. `QqSource` 保存机器人账号、成员角色、是否直接呼叫和作者原文。转发、引用、附件说明、OCR 和语音转写可补充模型输入，不能选择或代答 AskUser。门控后群通道丢弃原始事件，`QqRequest` 不传递 Milky 事件。
3. 编排器通过 `HistoryStore`、`AgentCore` 和 `DeliveryPort` 处理单轮请求。QQ 把权限和一次性投递绑定到同一个 `QqConversation`，仅传递能力声明。执行前核对账号、群号、发言者、角色、消息序号、工作区、入口和点名状态。模型参数、历史元数据和能力名称不授予身份。
4. 私聊在投递锁内获取工作区锁。群聊按机器人和群号串行，释放工作区锁后再取投递锁。执行和投递前复核取消、撤回及成员变化。发送时清除当前执行权限，核对回复对象、投递目标和文件版本。
5. 只有确认送达的正文进入助手历史。媒体失败但正文已送达时，记录实际正文和部分失败状态。已送达的追问才登记可续答的消息号。结果未知时不重跑整轮、不补发、不重放有副作用的操作。见[投递规则](message_flow.md)和[持久会话](agent-sessions.md)。
6. QQ 不订阅 `progress_reporter`。低额度提醒在成功送达后独立发送，按 QQ 号和周次去重。未点名群聊不发额度提醒。群聊处理表情沿用原规则。

## QQ 平台服务与权限

宿主把 [MilkyServices](../core/adapters/milky/bindings/milky_services.py) 绑定到当前 ACP 会话。执行平台工具时，宿主从该会话重建冻结的 `AgentContext`，经 [QqServices](../core/contracts/qq.py) 访问在线账号。Harness 只收到本轮授权数据和受限回调。会话结束、授权撤销或服务缺失时拒绝平台操作。

- 账号按当轮机器人 ID 实时获取，断线或账号不匹配时拒绝操作。敏感账号操作核对超级用户，群管理继续向平台复核请求者权限。平台工具仍使用现有 QQ API 方法。
- 消息检索需要绑定账号和会话。宿主提供检索、撤回过滤、历史附件暂存、群唤醒词、提及和任务管理操作。自动任务管理仍校验任务归属。工具不从模型参数接收数据库、客户端或权限对象。
- [文件访问接口](../core/capabilities/agent_files.py)按会话挂载和撤回限制解析路径。手动 OCR 额外核对本轮 [HarnessWorkspace](../core/runtime/harness_workspace.py)，只通过 SDK 读取匹配的文件。群聊只读文件，按机器人和群号挂载群笔记。只读文档子代理不继承主代理工具。受限定时任务、日报及恢复总结沿用各自的能力范围。
- 本地媒体工具和技能返回 `ToolResult` 中的 [AgentArtifact](../core/contracts/models.py)。运行时只采纳可信本地回执和支持的模型媒体。QQ 投递端按原顺序构造消息段，保留文件名、来源、语音标注与表情 ID。普通字典和 MCP 返回值不能触发发送。

## 离线验证定时任务

下面的例子只运行应用层。用一个实现 [PromptRuntime](../core/contracts/runtime.py) 的对象替代模型，可以检查群聊定时任务的身份和提示，无需 `env.toml`、数据库或 QQ 连接。

```python
import asyncio

from core.application.qq.scheduled_job import run_scheduled_prompt
from core.contracts.runtime import AgentRuntimeRequest, AgentRuntimeResult
from core.contracts.tasks import ScheduledJob


class PreviewRuntime:
    async def prompt(self, request: AgentRuntimeRequest, /, *, progress_reporter=None):
        assert request.job_prompt == "scheduled-task"
        assert request.user_id == "42" and request.group_id == 456
        return AgentRuntimeResult(text=request.prompt)


job = ScheduledJob(
    owner_user_id="42", target_type="group", target_id="456",
    prompt="整理今日天气", delivery_mode="final", archived=False,
)
result = asyncio.run(run_scheduled_prompt(PreviewRuntime(), "weather", "7", job))
assert result.text == "整理今日天气"
```

这个例子只验证请求构造。生产环境由 [TaskExecutor](../core/application/tasks/task_execution.py) 先领取任务，宿主在发送前通过 [DeliveryLease](../core/contracts/tasks.py) 复核执行凭据和投递目标。[独立进程测试](../test/integration/application_boundary_test.py)还覆盖了结算结果不明时不重试的行为。

## 在其他宿主中调用

已有消息和投递系统的宿主可以实现[应用端口](../core/contracts/ports.py)，在 `ConversationOrchestrator.handle()` 中传入自己的历史、回复策略和投递实现。只需要一次模型调用时，可以使用 `AcpRuntime.prompt()`。

下面的函数经 ACP 使用 Harness 端配置的模型路由，调用时会产生模型请求。独立入口要显式传入非 QQ 的 `ConversationRef`。宿主在事件循环退出前调用 `await worker.close()`。

```python
from core.contracts import ConversationRef, Participant
from core.contracts.runtime import AgentRuntimeRequest
from core.bridge.client import AcpRuntime, worker

runtime = AcpRuntime()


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
- 如需使用本地工具，开启 `allow_local_tools` 并在 Harness 工作目录准备 `mcp.json`。未接入外部工具时使用 `{}`。通用工具和技能可以独立加载，QQ 模块及其专用 Provider 工具在导入前排除。QQ 技能说明不会自动装配，QQ 工具名也不能通过工具覆盖或 MCP 重名重新加入。
- 直接调用可按需传入 `progress_reporter`。结果中的 `status`、`text`、`artifacts` 和 `usage` 描述执行结果。平台自行确认送达。`await worker.close()` 仅关闭本端连接。服务退出时自行释放 HTTP 客户端和浏览器。

相关用例见[独立入口](../test/integration/standalone_harness_test.py)、[编排与投递](../test/plugins/qq_orchestration_test.py)及[中性请求转换](../test/utils/agent_neutral_core_test.py)。
