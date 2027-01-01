# Provider 协议

`core/providers/` 按供应商组织实现。`core/providers/llm_factory.py` 解析路由并通过注册表分发，主 Agent 使用对应路由提供的能力。

主模型、文档代理与辅助模型通过 `create_agent_model` 创建。`core/providers/pydantic_models.py` 将 `Route` 和请求设置映射到 Pydantic AI 模型。模型能力从本地目录读取。

## 两个角色

| 角色 | 负责什么 | 以什么为键 | 现有实现 |
| --- | --- | --- | --- |
| `ChatAdapter` | 声明协议、默认结构化输出策略 | `[providers.<name>].type` | `openai`、`google`、`anthropic`、`deepseek` |
| `Vendor` | 官方服务的请求语义：识别官方端点、专属请求字段、推理强度取值、托管搜索、结构化输出覆盖 | 官方端点 | `deepseek`、`openai`、`anthropic` |

两者分开，是因为它们各自独立变化：DeepSeek 一家厂商可经三种适配器到达（`deepseek`、`openai` Responses、`anthropic` Messages）；`openai` 适配器又同时服务任意兼容代理，这些代理不能收到 OpenAI 专属字段。没有 `Vendor` 认领的路由一律按兼容代理处理，不发送任何专属字段。

## Route

工厂把 profile 与协议解析一次，得到 `Route(model, profile, adapter, api_mode, model_family)`。适配器和厂商只接收 `Route`，不再各自从原始 profile 推导 `type` 或 `api_mode`。

## 协议方法

`ChatAdapter`：

- `structured_output_method(route, capabilities)` 选择适配器的默认结构化输出策略。
- `structured_output_options(method)` 将策略映射到 SDK 参数。OpenAI 适配器在 JSON Schema 模式下启用 `strict`。
- `api_modes` 和 `default_api_mode` 声明支持的协议和缺省协议，路由和配置校验读取同一份声明。

`Vendor`：

- `serves(route)`：路由是否到达本厂商的官方端点。
- `request_overrides(route, *, user_id, cache_key)`：官方 API 的专用请求参数。
- `normalize_reasoning_effort(route, effort)`：把通用强度名映射为厂商取值。
- `native_web_search(route)`：返回 `(是否支持, 原因)`；返回 `None` 表示走通用规则。
- `structured_output_method(route, capabilities)`：返回 `None` 表示交给适配器决定。
- `native_search_tools` 声明启用托管搜索后可注入的工具类型。
- `hosted_tools_middleware(...)` 根据官方路由和工作区授权提供托管工具。DeepSeek 的三种协议由原生模型适配层保留联网工具调用、思考内容和读链签名。
- `web_search_middleware()` 为官方路由提供专属联网中间件。DeepSeek 在这里处理同名工具和同一轮内的降级。中间件不改写短追问，主模型根据会话上下文决定是否搜索。
- `standalone_web_search_hint(tool_names)` 根据实际暴露的独立工具提供提示。
- `decision_backend(route, ...)` 提供已启用的官方原生决策接口。OpenAI Decisions 的 SDK 调用和负载转换位于 `openai/decisions.py`。
- `profile_fields`：只有本厂商 API 理解的 profile 字段（值必须是 table），例如 DeepSeek 的 `safety_check` 和 `title`。

`ChatAdapter.default_profiles` 声明该供应商自带的 `[providers.<name>]` 表。配置加载时由 `default_profiles()` 汇总内置 profile，再合并用户配置。

`BaseChatAdapter` 和 `BaseVendor` 提供默认实现，子类只写与默认不同的部分。

## 回复中的网页引文

[回复投影](../core/runtime/pydantic_messages.py)优先读取 Pydantic AI 的 [`TextPart.citations`](https://pydantic.dev/docs/ai/core-concepts/citations/)。同一段可以有多个网页来源。`ContentCitationAnchor` 保留所覆盖的正文，`MarkerCitationAnchor` 定位已有脚注，无位置或位置越界时把编号放在段末。文档来源不参与网页编号，网页来源只展示标题与链接。

[引文处理](../core/runtime/citations.py)用旧注解补充同段缺少的网页，按正文顺序为相同 URL 复用编号，最多列出 8 个来源。仅在用户要求引证时显示编号，QQ 正文确认送达后再发来源。此处只读取响应，不开启额外的联网能力。

OpenAI 保留 `openai_include_raw_annotations`，代码解释器继续从原始注解提取容器文件。DeepSeek Messages 保留原始搜索和读链结果，日报仍按工具调用核验搜索证据。

## 新增供应商

1. 在 `core/providers/` 新建供应商包，实现 `BaseChatAdapter` 并声明其协议、内置 profile 和 SDK 参数。
2. 在 `core/providers/__init__.py` 的 `_ADAPTERS` 登记。`_ADAPTERS` 的顺序就是按模型名推断的顺序。
3. 厂商提供官方端点扩展时实现 `Vendor`，并登记到 `_VENDORS`。`serves()` 根据协议和实际主机名识别官方端点。
4. 在 `core/providers/pydantic_models.py` 接入原生模型。使用离线 HTTP 响应测试实际请求和返回值，或用 `FunctionModel` 测试工具执行。

## 约束

- `core/providers/__init__.py` 与 `base.py` 在导入时不加载任何厂商 SDK；适配器在首次使用时加载（配置加载读取内置 profile 时会触发）。
- DeepSeek 的余额和手动 OCR 工具由 `deepseek/tools/` 注册，在公开和执行前分别核对 QQ 身份。余额只允许超级用户在前台私聊中查询。手动 OCR 只允许前台私聊和点名群聊使用，详见[文件读取与外发限制](deepseek-media.md#手动-ocr)。[Provider 注册表](../core/providers/__init__.py)标明工具包所属平台，独立聊天入口在导入前跳过 QQ 专用包。通用搜索和模型路由保持独立。
- DeepSeek 的余额、OCR、语音及独立联网接口由各服务模块实现。`openai/images.py` 接入官方 Images API 和兼容网关绘图。`openai/videos.py` 只接入兼容视频网关。共享绘图和视频服务仍是应用入口。
- `openai/audio.py` 提供文件转写与 Realtime 合成，`openai/platform.py` 提供显式调用的会话、后台任务、批处理、嵌入和内容审核。见 [OpenAI 媒体和平台接口](openai-platform.md)。
- DeepSeek 托管媒体接口的 `credentials_profile` 只用于选择密钥；只有 `type = "deepseek"` 的 profile 在 `base_url` 为空时默认使用官方地址，其他 profile 必须显式填写 `base_url`，避免把别家的密钥发到 DeepSeek。
