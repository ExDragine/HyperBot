# 配置参考

HyperBot QQ 的应用配置在 `env.toml`。从 [完整配置示例](../env.toml.example) 复制后，填写主模型、辅助模型和所用供应商的密钥，并设置 Dashboard 密码。其余字段按需修改，省略的段和字段使用默认值。真实配置文件含密钥，不进入版本库。

本页描述当前实现；字段校验以 `utils/configs.py` 为准，能力与路由以 `utils/llm_factory.py` 和各服务代码为准。

## 升级已有部署

- **代码和命令**　用 `from hyperbot import Atlas, GroupAgent`。任务类型在 `hyperbot.atlas.models`，宿主类名见[运行架构](architecture.md#sdk-和宿主)。旧导入路径和命令别名已移除。私聊用 `/atlas` 管理原有任务。机器人昵称和唤醒词仍由 `NICKNAME` 和群设置决定。
- **环境变量**　把 `FRONTIER_` 前缀改为 `HYPERBOT_`。需要检查的变量有 `HYPERBOT_CONFIG`、`HYPERBOT_NEWS_CONFIG`、`HYPERBOT_NEWS_DB`、`HYPERBOT_TOKENIZER_JSON` 和 `HYPERBOT_DOCKER_TARGET`。未设置时使用各项默认值。
- **登录和模型请求**　旧名称的 Cookie 和浏览器令牌不再用于登录，请重新登录 Dashboard。模型供应商侧的匿名用户标识和提示缓存键使用新前缀，首次请求可能无法命中旧缓存。
- **本地数据库**　直接启动优先使用 `hyperbot.db`。若工作目录只有 `frontier.db`，宿主继续打开原库。两个文件同时存在时使用 `hyperbot.db`。启动不会移动或合并文件。

### Windows 从 master 原地切换

适用于用 Git、Python 3.14 和 uv 运行的近期 `master` 部署。保持原工作目录，已有的 `frontier.db`、`news.db` 和 `cache` 可以原地使用。不要提前创建 `hyperbot.db`。

1. 在原项目目录运行 `git status --short --branch`，确认当前分支为 `master`。先保存本地代码改动，记录 `git rev-parse HEAD` 输出。不要强制覆盖本地文件。
2. 停止旧版 `run.ps1` 及其自动重启任务，等应用进程退出。备份配置、数据库（包括现有的 SQLite 日志文件）和完整 `cache`。不要同时启动新旧实例。
3. 确认 `env.toml` 为 `config_version = 2`。`master` 默认没有 `[agent].runtime`，可继续省略。若曾手动设置该字段，改为 `"pydantic_ai"` 或移除。使用自定义路径时，按上文更新环境变量，保留原值。
4. 在原目录的 PowerShell 中逐条执行以下命令，前一步成功后再继续。项目会从 `packages/hyperbot` 安装配套 SDK。

```powershell
git fetch origin
git switch pydantic
git pull --ff-only origin pydantic
uv sync --locked --no-dev
uv run --locked --no-dev nb run
```

确认 Milky 已连接，检查私聊 `/atlas 帮助`、群聊 @ 问答、旧消息检索和 `/task`。验证后按 Ctrl+C 停止单次启动，再用 `.\run.ps1` 常驻运行。需要回退时停止新版，执行 `git switch master`，恢复旧配置与环境变量，运行 `uv sync --locked` 后启动旧版。先保存切换后产生的数据，以免恢复备份时覆盖新消息和任务记录。

### Compose 升级

1. 停止原服务并保留数据库和卷。记录原容器 `/app/cache` 对应的实际卷名，升级时不要使用 `docker compose down -v`。
2. 数据库默认挂载 `./hyperbot.db`，文件必须已存在。若沿用旧文件，在 `.env` 设置 `HYPERBOT_DB_FILE=./frontier.db`。
3. 新缓存卷名为 `hyperbot_cache`。要继续使用已有卷，在 `docker-compose.override.yml` 中按下面的写法引用旧卷。将示例名称换成第一步记录的实际卷名。
4. 用 `docker compose config --quiet` 检查配置，再运行 `docker compose up -d`。服务名为 `hyperbot-qq`。

```yaml
volumes:
  hyperbot_cache:
    external: true
    name: myproject_frontier_cache
```

## 配置文件

| 文件 | 职责 | 生效方式 |
| --- | --- | --- |
| `.env` | NoneBot 启动参数、[Logfire 请求监控](#logfire-请求监控) | 进程启动时读取，修改后重启 |
| `env.toml` | HyperBot QQ 应用配置：人设、模型、供应商、密钥、功能开关、策略、限额、存储和 Dashboard | 启动时校验；Dashboard 保存后原子重载，后续请求/任务读取新值；手工编辑需重启 |
| `mcp.json` | MCP 外部工具服务器定义 | 修改后重启 |

`env.toml` 的路径可由环境变量 `HYPERBOT_CONFIG` 覆盖，默认是工作目录下的 `env.toml`。机器人名称只来自 `.env` 的 `NICKNAME`：数组第一项是非空项中的默认显示名，全部非空项都作为全局唤醒词；某个群在数据库中配置了自定义唤醒词后，以该群配置为准。

`mcp.json` 每项必须提供 HTTP(S) `url`，`transport` 默认 `http`，也接受 `streamable_http`；支持 5–300 秒的 `startup_timeout_seconds` 和字符串 `headers`。旧的 stdio/SSE 接入以及 `command`、`args`、`env` 字段不再接受。

### 沙盒只读 MCP

默认没有 MCP 工具可在 Monty 中直接调用。在 `mcp.json` 的目标服务内添加 `sandbox_reads`，仅列出你信任且已核实只读的工具名。此配置会允许该服务的已授权私聊前台用户在沙盒中批量查询。示例中的地址和工具名需要替换为实际值。

```json
{
  "catalog": {
    "url": "https://example.org/mcp",
    "sandbox_reads": ["lookup"]
  }
}
```

每个服务最多列出 32 个名称，使用字母、数字和下划线，首字符不能是数字，长度上限为 51。服务端还需声明 `readOnlyHint: true`，不得声明破坏性操作或支持异步任务。只有同时满足条件的工具会生成 `sandbox_mcp_工具名`。普通 MCP 工具、表单和审批流程保持原样。每次读取前会重新检查当前配置、凭据绑定与服务端工具定义。移除授权后旧调用被拒绝，新增或轮换配置后请重启。

## Logfire 请求监控

HyperBot QQ 启动时默认启用 Logfire，旧部署无需补配置。它追踪 Pydantic AI 的 Agent 运行、模型请求和工具调用，包括经 Pydantic AI 调用的辅助模型和决策模型。直连供应商的独立接口（如 OpenAI Decisions、绘图和视频）以及底层 HTTP 重试不单独追踪。

每次模型请求结束后，NoneBot 以 `INFO` 级别输出一条摘要，包含供应商、模型、状态、毫秒耗时和输入输出 Token 数。缺失值显示为 `-`。主对话轮次内的调用可用 `hyperbot.run_id` 对照 [Dashboard 用量记录](agent-execution-controls.md#用量统计)中的 `run_id`。

在 `.env` 或进程环境中设置以下变量，重启后生效。

| 变量 | 默认行为 |
| --- | --- |
| `HYPERBOT_LOGFIRE_ENABLED` | 默认 `true`。设为 `false` 可关闭 Logfire 追踪和请求摘要，原有 Dashboard 统计保持运行。 |
| `LOGFIRE_TOKEN` | 可选的 Logfire 项目写入令牌。未配置时 SDK 也能使用本机 `.logfire/` 项目凭据或有写入权限的 `LOGFIRE_API_KEY`。没有凭据时不会向 Logfire 上报。 |
| `LOGFIRE_SERVICE_NAME` | 默认为 `hyperbot-qq`，用于在 Logfire 中筛选服务。 |
| `LOGFIRE_SEND_TO_LOGFIRE` | 默认为 `if-token-present`。设为 `false` 可保留本地摘要并关闭 Logfire 云端上报。独立配置的 OpenTelemetry 导出端点仍由其环境变量控制。 |

追踪关闭了提示词、回复正文、工具实参和返回内容、二进制附件的采集。调用链仍可包含模型名称、工具名称和定义、运行和会话标识、用量及错误类型。请勿把写入令牌放入 `env.toml`、代码或版本库。

## 配置版本与校验

- 必须显式声明 `config_version = 2`，且只能是整数 `2`；其他值、缺失值或旧版分区会直接报错。
- 已退役的配置段：`[information]`、`[endpoint]`、`[llm_endpoints]`、`[function]`、`[message]`、`[database]`、`[image_memory]`、`[memory]`。
- 已移除的字段：`[models]` 下的 `*_model_endpoint`、`*_model_use_responses_api`、`paint_base_url`、`video_base_url`；`[key]` 下的模型 API key；`[providers.*]` 下的 `capabilities`、`provider` 和 `use_responses_api`；`[document_parsing]`、`[speech_recognition]`、`[speech_synthesis]` 下的 `provider`（改名为 `credentials_profile`，只用于选择提供密钥的供应商 profile）。模型 endpoint、协议和密钥应配置在对应供应商 profile。`[platforms.feishu]` 与 `[content_check]` 对应的功能已移除，旧配置里残留的这两个配置段会被忽略。
- 旧配置中的 `signal_model` / `signal_model_provider` / `signal_model_capabilities` 会映射为 `decision_*`，但新配置应直接使用 `decision_*`；同名新旧字段不能同时出现。
- 模型角色和其余配置段拒绝未知字段；供应商 profile 允许保留额外键。
- 启动时 `utils/configs.py` 校验成功后才替换运行时快照；校验失败不会用半成品配置继续运行。Dashboard 保存失败时会回滚旧文件并重新加载旧配置。

## 配置段总览

| 配置段 | 用途 | 详见 |
| --- | --- | --- |
| `[bot]` | 主 system prompt；`{name}` 会替换为当前唤醒词 | 本页 |
| `[models]` / `[providers.*]` | 模型角色、供应商 profile、密钥和协议 | 本页 |
| `[document_parsing]` | DeepSeek 文件 OCR 解析 | [DeepSeek 媒体能力](deepseek-media.md) |
| `[key]` | NASA、GitHub 等非模型服务密钥 | 本页 |
| `[features]` | 对话、绘画和视频功能开关 | 本页 |
| `[agent]` | 主运行时、长文转图阈值、Fake-IP 媒体回退 | [消息媒体网络](message-media-network.md) |
| `[search]` | 独立网页搜索和读取工具 | [DeepSeek 联网](deepseek-web-search.md) |
| `[speech_recognition]` | DeepSeek 或 OpenAI 云端语音识别 | [OpenAI 配置](openai-platform.md) · [DeepSeek 配置](deepseek-media.md) |
| `[speech_synthesis]` | DeepSeek 或 OpenAI 云端语音合成 | [OpenAI 配置](openai-platform.md) · [DeepSeek 配置](deepseek-media.md) |
| `[agent_policy]` / `[auto_reply_policy]` / `[paint_policy]` | 访问名单与主动回复、绘画权限 | 本页 |
| `[limits]` | 调用预算、超时、限流 | [Agent 执行控制](agent-execution-controls.md) |
| `[sessions]` | QQ 持久会话的历史预算 | [QQ 持久会话](agent-sessions.md) |
| `[events]` | Milky 申请事件处理 | [Milky 申请事件](platform-events.md) |
| `[notifications]` | 内置任务与通知的初始目标群 | 本页 |
| `[storage]` | 历史查询窗口、图片与媒体 TTL | 本页 |
| `[debug]` | Agent 调试开关 | 本页 |
| `[dashboard]` | 管理面板密码与 JWT | 本页 |

## 模型与供应商

### 模型角色

`[models]` 按角色声明模型、供应商 profile 和模型能力，字段名为 `<角色>_model`、`<角色>_model_provider`、`<角色>_model_capabilities`：

| 角色 | 用途 |
| --- | --- |
| `basic` | 轻量辅助任务（如文档子代理、辅助 Agent） |
| `decision` | 回复门控、浏览器捕获意图等结构化判断 |
| `advanced` | 主对话 Agent；未配置时主 Agent 无法执行 |
| `daily_news` | 每日新闻的编辑与复核模型 |
| `paint` | 绘画模型，另有 `paint_size`、`paint_quality` |
| `video` | 视频模型，另有 `video_size`、`video_seconds` |

`*_model_capabilities` 描述该模型实际支持的多模态输入，可选值与别名：`text`、`vision`（别名 `image`）、`audio`、`video`、`file`（别名 `pdf`、`attachment`）。能力只配置在模型角色上，不能写在供应商 profile 里；供应商只描述接口。

`advanced_reasoning_effort` 设置主模型的思考强度，`basic_reasoning_effort` 用于辅助 Agent、文档子代理和逆地理编码。两项均可在 Dashboard 的「模型」页编辑。留空时使用供应商默认值，Responses 主模型则沿用 `[agent].reasoning_effort`（默认 `medium`）。

思考强度支持 `api_mode = "responses"` 和 `api_mode = "chat_completions"`。常用值为 `low`、`medium`、`high`、`xhigh`，仅为支持思考强度的模型和接口设置。对官方 DeepSeek 路由，HyperBot 将 `medium` 和 `xhigh` 分别映射为 `high` 和 `max`。

旧字段 `advanced_model_reasoning_effort` 和 `basic_model_reasoning_effort` 仍可读取。同一角色同时设置两个字段时，新名称优先。通过 Dashboard 保存「模型」后，配置文件会使用新名称。

`paint_size` 仍会被解析（默认 `"auto"`），但当前绘图请求固定使用 `size="auto"`，由图片模型结合提示词和参考图选择尺寸；`paint_quality` 会传给绘图接口。`video_size` 和 `video_seconds` 会传给视频接口。

### 供应商 profile

每个 `*_model_provider` 填写 `[providers.<name>]` 的名称。每个配置的 `type` 指定供应商类型，`api_mode` 指定接口协议。

| `type` | 可用 `api_mode` | 说明 |
| --- | --- | --- |
| `openai` | `chat_completions`、`responses` | OpenAI-compatible 代理 |
| `google` | `generate_content` | Google Gemini |
| `anthropic` | `messages` | Anthropic Messages |
| `deepseek` | `chat_completions` | DeepSeek 专用适配器 |

省略 `api_mode` 时，新建 profile 按 `type` 回退默认协议（`openai` → `chat_completions`，`google` → `generate_content`，`anthropic` → `messages`，`deepseek` → `chat_completions`）；与内置同名 profile 未写 `api_mode` 时沿用内置值，例如 `[providers.openai]` 仍是 `responses`。内置 profile 名称始终可用：`openai`（默认 `responses`）、`google`、`anthropic`、`deepseek`、`deepseek_responses`（`openai + responses`，默认地址 `https://api.deepseek.com`）、`deepseek_anthropic`（`anthropic + messages`，默认地址 `https://api.deepseek.com/anthropic`）；同名 `[providers.<name>]` 覆盖默认值。

给内置 profile 设置密钥时只需写 `api_key`。默认 Decision 使用 `[providers.deepseek]`，默认独立搜索工具使用 `[providers.deepseek_responses]`。使用自定义网关时，可添加 `[providers.<name>]` 并设置 `type`、`base_url` 和 `api_key`，再让对应的 `*_model_provider` 指向该名称。

profile 常用字段：

- `base_url`、`api_key`：地址与密钥。OpenAI 适配器的地址依次取 profile 的 `base_url`、`OPENAI_API_BASE`、`OPENAI_BASE_URL` 和官方默认地址。官方能力判定与 SDK 使用同一个地址。
- `native_web_search`：设置 `false` 关闭托管搜索。支持搜索的官方 OpenAI Responses 模型默认启用 `web_search`，官方 DeepSeek Flash 的 Chat Completions、Responses 和 Anthropic Messages 默认启用其搜索和网页读取工具。兼容 Responses 网关需显式设置 `true`。QQ 默认只发送正文。用户在当前消息明确要求引证时，正文显示编号，来源链接单独发送。同一规则适用于文字和图片。
- 官方 OpenAI Responses 主 Agent 按模型目录选择内置工具。`native_tool_search = false` 可关闭本地工具的延迟检索。兼容 Responses 网关可用 `native_tool_search = true` 显式启用工具检索。Chat Completions 使用普通工具绑定。
- `native_code_interpreter` 默认开启，支持该工具的 GPT 可在 OpenAI 容器里运行 Python。原生绘图沿用 `[features].paint_enabled`、媒体权限和 Agent 绘图限流。
- `file_search_vector_stores` 按 workspace 分配 OpenAI 向量库。仅已分配向量库的会话会获得文件检索工具。[配置示例](openai-platform.md#主-agent-的原生工具)
- `responses_store`：OpenAI 适配器的 Responses 路由默认发送 `store=false`。设为 `true` 可为支持此选项的路由启用 API 端响应保存。官方 OpenAI 的无状态请求会请求加密推理项，用于后续工具调用。官方 DeepSeek Flash 托管搜索固定使用无状态模式。
- 官方 OpenAI profile 可设 `native_decisions = true` 并填写官方 `api_key`，同时在 `[models]` 中配置 `decision_model = "gpt-6-luna"` 和对应的 `decision_model_provider`。回复门控、平台事件判断和截图意图将使用 `/v1/decisions`。这是独立于 `api_mode` 的 Decision 开关，默认关闭。接口使用原生判断题、选择题和评分题，无需设置 `decision_extra_body`。[OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)
- `structured_output_method`：Decision 结构化策略，`auto`、`json_schema`、`function_calling`、`json_mode`、`text_json`，默认 `auto`。
- `decision_extra_body`：只作用于 decision 请求的 `extra_body`，例如关闭 DeepSeek 思考模式；旧字段 `signal_extra_body` 仍可读取，不能与 `decision_extra_body` 配置不同内容。
- `safety_check`：可选的 DeepSeek Chatbot API 安全审核参数，例如 `{ level = "high" }`。官方 DeepSeek profile 默认使用高强度审核。
- `title`：可选的会话标题参数，例如 `{ enabled = true }`。只会发送到官方 DeepSeek 路由。

DeepSeek 可分别配置为 `deepseek + chat_completions`、`openai + responses`、`anthropic + messages`。使用官方地址和 DeepSeek 模型时，HyperBot 会在三种协议中发送不含聊天正文的稳定 scope ID，用于服务端 KV cache、内容安全和调度隔离；兼容代理不会收到该扩展字段。视觉输入只应配置给实际支持视觉的模型，例如 `deepseek-flash`；`deepseek-v4-pro` 仍是纯文本模型。`*_model_capabilities` 必须与实际模型能力一致。

### 模型路由

- 显式 `*_model_provider` 优先；没有显式 provider 时按模型名前缀推断：`deepseek*`、`gemini-*`、`claude-*`，其余走 OpenAI-compatible。
- 供应商 profile 名称必须存在；未声明的内置名称按上表默认值可用，未知名称报错。
- `models/` 模型目录为命中的模型卡注入上下文窗口、输出上限和能力元数据；目录外模型按未知模型降级。
- 绘图使用 `type = "openai"`。官方端点通过 Images API 生成和编辑图片，独立于聊天协议。兼容网关按 `api_mode` 选择 Images API 或可重写顶层模型的 Responses `image_generation` 接口。
- 官方 GPT-Image-2.6 支持通过 Agent 工具选择 GIF、SVG 和复杂度，GPT-Image-2.5 与 2.6 支持标注编辑。见 [OpenAI 媒体和平台接口](openai-platform.md)。
- 视频仅供兼容网关使用，官方 Sora 视频接口已停用。配置 `video_model` 和 `video_model_provider`，并将该 `type = "openai"` profile 指向网关。HyperBot 接受标准 Videos API 响应以及 `data`、`video`、`result` 或 `output` 包裹的任务响应，兼容 `pending`、`processing`、`running`、`succeeded` 和 `ready` 等状态。视频编辑优先使用 `/videos/edits`，网关返回 404、405 或 501 时会回退到 `/videos` 的 `input_reference` 形式。下载限制为 20 MB，响应中的结果链接通过公网地址校验后下载。 [官方停用公告](https://developers.openai.com/api/docs/deprecations)
- 每日新闻使用 `advanced_model` / `advanced_model_provider` 对应的主模型。归档预览和定时日报需要启用服务端联网的官方 DeepSeek Flash，可走 Chat Completions、Responses 或 Anthropic Messages。旧日报模型字段仍可解析。 [新闻插件运维](news-plugin.md)

## 其余配置段

### `[bot]`

`system_prompt` 是 QQ 会话的基础人设，和 `prompts/AGENTS.md` 的全局规范及 `prompts/qq.md` 的 QQ 说明共同组成系统提示词。`{name}` 按当前唤醒词注入。定时任务和日报归档使用各自的任务说明。

### `[features]`

`agent_enabled`、`paint_enabled`、`video_enabled` 控制对应入口。`qq_text_canary_enabled` 仅为旧配置兼容字段。

### `[key]`

这里保存 `nasa_api_key`（默认 `DEMO_KEY`）和 `github_pat`。模型密钥放在对应供应商 profile。

### `[agent]`

QQ 对话、定时任务、日报和辅助模型统一使用 Pydantic AI。可以省略 `[agent].runtime`，唯一允许的显式值为 `"pydantic_ai"`。升级前请删除其他值，配置校验失败时不会切换到其他引擎。会话、投递记录、工作区与 `SOUL.md` 沿用原有存储位置。

生产环境执行 `uv sync --locked`，开发测试环境执行 `uv sync --locked --group dev`。

主代理通过 `Agent.run` 执行，按任务权限启用以下能力。

| 能力 | 行为与边界 |
| --- | --- |
| `DetectLoops` | 最近 10 次工具调用内，同一工具和参数出现 5 次时终止后续请求。同一批出现 5 次相同调用时在执行前拦截。详见[执行控制](agent-execution-controls.md)。 |
| `Skills` | QQ 对话首轮直接提供媒体、提醒与自动任务、文件和账号工具。群聊仍用 `load_capability(id="qq-group")` 加载群管理技能，也支持用 `read_file` 读取相应的 `SKILL.md`。专业技能仍按需加载，工具权限在当前会话和执行时继续校验。 |
| `FileSystem` | 通过 `list_directory`、`find_files`、`search_files` 和 `read_file(path=...)` 定位、读取文件。只允许写入当前工作区，技能库与当前会话的记忆目录只读，不提供命令执行。 |
| `Memory` | 主笔记 `MEMORY.md` 映射到当前会话的 `SOUL.md`，用 `write_memory` 更新。私聊主笔记位于下文的 SOUL 路径，其他笔记和写入记录在 `cache/sandbox/harness/{workspace_key}/`，群聊笔记按[机器人和群号隔离](group-agent.md)，不对文件工具开放。日报归档不注入会话记忆。 |
| `Planning` | 通过 `write_plan`、`read_plan` 等工具管理本轮步骤，下一轮重新开始。 |
| `SubAgents` | `delegate_task` 可委派给只读的 `document-agent`。原生 `task_control` 支持子代理通过 `ask_parent` 等待主代理补充，不能再次委派。Atlas 托管的任务在等待用户补答时由 MDS 保留子任务历史。文件读取和提问合计最多 8 次，模型最多请求 6 次。 |

本地工具顺序执行，主代理的模型与工具次数沿用现有配置。图片原件在本轮内存中传递，发送给模型前继续执行媒体预算。进度按模型整次返回和工具事件上报，尚未接入逐段文本流和自动摘要。

启用 Harness 无须迁移会话数据库或修改供应商配置。

- 主代理和文档子代理使用 Pydantic AI 模型，支持 OpenAI、DeepSeek 的 Chat Completions 和 Responses、Anthropic Messages 及 Google Gemini。DeepSeek 的 Messages 路由启用服务端联网时使用带协议扩展的原生 Anthropic 模型，按原顺序回传签名和引用。此路由沿用 4,096 个输出 token 的默认上限，避免 SDK 自动切换到流式传输时丢失签名。请求失败不会切换 SDK 重放。
- 平台、技能和供应商工具用 `utils.tool_registry.tool` 声明。Harness 用 `Tool.from_schema` 注册 Python 函数，Pydantic 只校验业务参数。身份、群角色、配置和状态由服务端注入，`runtime`、`config` 和 `state` 不出现在模型可见的参数中。工具模块也可直接提供 Pydantic AI 的 `Tool`。兼容的 OpenAI Responses 模型使用原生 `ToolSearch` 按需搜索工具。
- MCP 沿用 `mcp.json` 的 HTTP 地址、请求头和发现超时。原生 `MCPToolset` 每轮建立独立会话，仅缓存工具清单。发现失败的服务在 60 秒后可重试。远端工具与本地工具或已注册的远端工具重名时跳过。
- Pydantic AI 的请求和工具钩子负责技能授权、历史裁剪、媒体预算、联网回退和用量统计。临时模型错误通过 `RetryOnModelErrors` 重试当前请求，不重新执行已完成的工具。
- Decision、兼容的 Signal 接口、新闻提取、翻译和逆地理编码都走 Pydantic AI。显式启用 `native_decisions` 的 OpenAI Decisions 路由继续使用专用客户端。
- 模型历史保留 Pydantic AI 的原始响应，QQ 消息和工具回执由 `TurnMessage` 承载。用量按本轮实际发出的请求和工具调用记录。

`message_image_text_threshold` 控制普通文字转长图的字符阈值（默认 500）；`message_media_fake_ip_fallback` 控制 Clash TUN Fake-IP DNS 回退，详见 [消息媒体网络](message-media-network.md)。

私聊自动化可选配置位于 `[agent]`。以下三项均默认留空，使用方式见[私聊 Atlas](atlas.md)。

| 配置 | 说明 |
| --- | --- |
| `private_hook_secret` | 外部事件 HMAC-SHA256 密钥，至少 32 字节。留空或过短时入口返回 404。Dashboard 脱敏显示 |
| `private_python_image` | 管理员预装的 Linux Python 镜像，须使用 `仓库@sha256:64位小写十六进制摘要` |
| `private_python_users` | 允许申请离线 Docker Python 的 QQ 用户号整数数组。与镜像同时配置才有效 |

### `[speech_recognition]`

语音识别默认关闭。启用后可选 `backend = "deepseek"` 或 `"openai"`，后者默认使用 `gpt-transcribe`。识别后的文字作为用户语音转写进入 Agent，原始音频继续保留为附件。网关通过后才调用转写 API。可设置 `timeout_seconds`、`max_audio_seconds`、`max_audio_bytes`、`max_audio_per_message` 和 `max_transcript_chars`。见 [OpenAI 配置](openai-platform.md#qq-语音) 与 [DeepSeek 配置](deepseek-media.md)。

### `[speech_synthesis]`

语音合成默认关闭，由 `get_speech` 投递 QQ 语音工件。DeepSeek 音色可选 `stella`（默认）或 `tide`。OpenAI 默认通过 Realtime 使用 `gpt-realtime-2.1-mini` 和 `marin`。`max_text_chars` 默认 300，`max_audio_seconds` 默认 60，`timeout_seconds` 默认 180。工具共用 `[paint_policy]` 权限，每个用户在 `rate_limit_window_seconds`（默认 600 秒）内可请求 `rate_limit_max_requests` 次（默认 3 次）。见 [OpenAI 配置](openai-platform.md#qq-语音) 与 [DeepSeek 配置](deepseek-media.md)。

### `[document_parsing]` 与 `[search]`

- 文件 OCR 的 `purpose` 可选 `text_recognition`（默认）或 `rich_layout_recognition`。`max_files_per_message`、`max_file_bytes`、`max_text_chars` 默认分别为 3、100 MiB 和 30000 字符。 [DeepSeek 媒体能力](deepseek-media.md)
- 网页正文的 `content_preview_chars` 默认 6000，`max_content_chars` 默认 24000。 [DeepSeek 联网](deepseek-web-search.md)

### 访问策略

- `[agent_policy]` 决定是否响应 QQ 消息。`whitelist_mode = true` 时，非零群必须在 `whitelist_group_list` 中，且用户必须在 `whitelist_person_list` 中。个人和群黑名单优先，且在白名单模式关闭时仍然生效。
- `[auto_reply_policy]`：控制群聊中未被 @/唤醒时是否走主动回复判断；`whitelist_mode = true` 时仅 `whitelist_group_list` 中的群参与，`blacklist_group_list` 优先。
- `[paint_policy]`：绘画和视频共用，覆盖 `/paint`、`/video` 命令和聊天 Agent 的媒体生成工具。黑名单优先；`whitelist_mode = true` 时用户号在 `whitelist_person_list` 中或群号在 `whitelist_group_list` 中即可使用，两份名单均为空时全部拒绝。可在 Dashboard 的“绘画与视频权限”中修改，保存后对后续调用生效。

### `[limits]`

主代理每次运行最多发起 `agent_model_call_limit` 次逻辑请求。供应商调用尝试（含重试）另受 `agent_model_attempt_limit` 限制。设为正数时该值为总上限。默认值 0 表示沿用本轮有效请求上限，前台私聊另外预留 `private_model_retry_reserve` 次尝试。详见[私聊长任务](agent-execution-controls.md#私聊长任务)。

私聊后台主模型按机器人及用户分开计数。北京时间每天最多请求 `private_daily_request_limit` 次，默认 120，取值 1 到 10000。不含独立审查、主动建议、网页预筛及嵌套模型的调用。超限任务会暂停，可次日手动继续。

私聊 Atlas 使用现有模型请求与工具次数上限。补答时扣除已使用次数。主 Agent 可通过 `private_run_token_limit` 和 `private_run_usd_limit` 设置每次运行的额外 token 上限和美元预算，默认均为 0，表示不启用对应限制。启用美元上限前请确认模型有可用定价，无法定价时会拒绝继续执行。预算基于返回的用量，单次请求可能超出剩余额度。独立审查、技能生成和子代理有单独的调用范围，不能把该数值当作整个账号的账单上限。详见[私聊 Atlas](atlas.md)。

绘画/视频限流与轮询、Agent 单轮超时、总任务超时、主图模型与工具调用预算。字段默认值与计数范围见 [Agent 执行控制](agent-execution-controls.md)。

| 用途 | 字段和默认值 |
| --- | --- |
| 绘画限流 | `paint_rate_limit_max_requests` 3 次，`paint_rate_limit_window_seconds` 600 秒 |
| 视频限流 | `video_rate_limit_max_requests` 1 次，`video_rate_limit_window_seconds` 900 秒 |
| 视频轮询 | `video_poll_interval_seconds` 15 秒，`video_poll_timeout_seconds` 900 秒 |
| [群聊话题并发](group-agent.md#话题并发) | `group_topic_concurrency` 默认 4，取值为 1–16 的整数。设为 1 可恢复单群串行执行。省略时使用默认值。 |
| Agent 超时 | `agent_llm_timeout_seconds` 900 秒，`agent_job_timeout_seconds` 3600 秒 |
| 前台私聊排队 | `private_queue_timeout_seconds` 默认 0，单独使用与任务执行相同的时长。正数指定独立秒数 |
| 前台私聊重试 | `private_model_retry_reserve` 默认 4，设为 0 可取消额外预留 |
| 前台私聊最终核验 | `private_review_timeout_seconds` 默认 60 秒，最少 1 秒。包含等待核验名额的时间 |
| 前台私聊核验输入 | `private_review_input_tokens` 默认 0，按 Decision 模型目录估算。未知窗口按 8192 token 处理。正数指定核验包上限 |

### `[notifications]`

保存内置任务与通知的初始目标群。任务管理页的数据库映射在启动时会覆盖对应任务的推送群（`apod_everyday`、`earth_now`、`eq_usgs`、`daily_news`、`nrc_merchant_alert`），因此需要持久修改现有任务的接收群时应使用任务管理页。`announce_group_id` 用于更新完成后的重启通知；`earthquake_group_id` 也供 Wolfx 地震预警读取；`test_group_id` 仍会被解析，但当前没有读取者。

NASA 每日一图、每日地球、日报与 NRC 商人提醒的初始群分别由 `apod_group_id`、`earth_now_group_id`、`news_summary_group_id`、`nrc_merchant_group_id` 设置。目标群字段默认都是空列表。

### `[storage]`

`query_message_numbers` 默认 20，限制回复网关的近期消息数和 QQ 会话的候选轮数。模型输入还会按 [历史预算](agent-sessions.md) 裁剪；`image_enabled`、`image_ttl_days`、`media_ttl_days`、`max_inline_images`、`max_inline_media_bytes`、`image_auto_cleanup` 控制附件缓存、内联媒体预算和清理。附件与历史语义见 [消息、上下文与投递边界](message_flow.md)，数据库结构见 [数据库说明](database-identity-migration.md)。

### `[debug]`

`agent_debug_mode` 打开 Agent 调试输出；生产环境保持关闭。

### `[dashboard]`

首次部署时设置 `password`。省略 `jwt_secret` 时会生成随机密钥并保存在 `cache/.runtime_jwt_secret`。`jwt_expire_hours` 默认 24。

## Dashboard 保存与重载

Dashboard 设置页通过 `/api/dashboard/settings/*` 读写 `env.toml`：

- 保存串行处理并发更新，使用独立临时文件和原子替换；备份只保留最近 10 份。
- 敏感值在读取时脱敏；提交仍是脱敏值时保留原密钥。无实际变更时不创建备份。
- 保存后调用 `EnvConfig.reload()`，成功才递增 `EnvConfig.REVISION` 并切换运行时快照；失败时原子恢复旧文件并重新加载旧配置。
- 响应包含 `changed_fields`、`config_revision`、`activation` 和 `restart_required`。`env.toml` 管理的配置在后续请求/任务读取时生效，无需重启；模型相关子代理在下一轮按配置版本重建，已经开始的模型调用不会重新执行。
- `.env` 中的 NoneBot 启动参数和 `mcp.json` 的服务器列表仍需重启。
- 源文件省略的配置段仍可在 Dashboard 查看默认值。保存时只写入发生变化的设置，并按需创建配置段。

## 会话、工作区与 SOUL

- 私聊主笔记为 `cache/sandbox/memory/dm-{user_id}/SOUL.md`，群聊主笔记为 `cache/hyperbot/groups/notebooks/{scope}/SOUL.md`，其中 `scope` 由机器人账号和群号计算。Agent 逐步记录稳定偏好与群体惯例，笔记不能覆盖安全、权限和工具规范。
- Agent 默认工作区是 `cache/sandbox/workspaces/{workspace_key}`；`/memory/{workspace_key}/` 映射到 memory 目录，`/skills/` 映射到仓库内置只读 Skill。
- 消息图片和上传文件保存在 `cache/sandbox/memory/{workspace_key}/...`；历史图片可重新注入为模型输入。群聊文件工具不能读取此目录下的 `SOUL.md`。
- 当前版本使用带 `group-` / `dm-` 前缀的会话目录；启动不会移动历史裸 `{id}` 目录，旧部署需先用包含迁移工具的历史版本完成升级。
- QQ 主 Agent 接收当前触发、区间背景和本人的近期轮次。所有群聊默认还可按引用或近期送达时间续接本群其他成员的公开问答。个人轮次和共享问答使用同一份历史预算。详见 [QQ 持久会话](agent-sessions.md)。

## 诊断

配置错误会在启动或 Dashboard 保存时明确报错。常用检查：

```bash
uv run --locked python -c "from utils.configs import EnvConfig; print(EnvConfig.REVISION, EnvConfig.ADVAN_MODEL)"
uv run --locked pytest test/utils/configs_test.py -q
```

`[events]`、`[limits]`、`[sessions]` 的行为分别以对应专题文档和代码为准；修改配置前先阅读该段说明，不要依赖历史部署的旧字段。

### 私聊应用、登录和发布

私聊工作台的可选资源配置位于 `cache/hyperbot/computers.toml`。按机器人账号和本人 QQ 号分开配置，限制文件访问权限。机器人从环境变量读取指定的秘密值。示例中的域名没有实际服务，部署时替换成已经批准的固定端点。

```toml
[owners."qq:42:7"]
cdp = "wss://browser.example.invalid/owner-session"
origins = ["https://app.example.invalid"]

[owners."qq:42:7".vault.account]
url = "https://app.example.invalid/login"
secret_ref = "HYPERBOT_ACCOUNT_PASSWORD"

[owners."qq:42:7".connectors.calendar]
url = "https://apps.example.invalid/calendar/upcoming"
[owners."qq:42:7".connectors.calendar.oauth]
endpoint = "https://auth.example.invalid/token"
client_id = "your-client-id"
client_secret_ref = "HYPERBOT_CALENDAR_CLIENT_SECRET"
refresh_ref = "HYPERBOT_CALENDAR_REFRESH_TOKEN"

[owners."qq:42:7".connectors.gmail]
url = "https://apps.example.invalid/mail/unread"
bearer_ref = "HYPERBOT_MAIL_TOKEN"

[owners."qq:42:7".connectors.github]
url = "https://apps.example.invalid/repos/changes"
bearer_ref = "HYPERBOT_REPO_TOKEN"

[owners."qq:42:7".connectors.create_issue]
url = "https://apps.example.invalid/issues"
method = "POST"
bearer_ref = "HYPERBOT_ISSUE_TOKEN"

[owners."qq:42:7".publish]
url = "https://deploy.example.invalid/static"
bearer_ref = "HYPERBOT_PUBLISH_TOKEN"
```

接口可直连返回所需材料的 HTTPS 服务，或由运营方提供数据裁剪网关。Calendar、Gmail 和 GitHub 在此是配置别名。先在服务侧完成账号授权，给每个账号配置最小权限凭据。OAuth 读取采用 refresh_token 换取访问令牌，初次授权及刷新密钥轮换由运营方处理。固定 POST 接口只接收 JSON。发布端点接收 `id`、`version`、`content`、`hash` 和 `name`。请在接收端校验权限及版本并保证幂等。

浏览器应按账号配置独立且限制网络出口的 Chromium 实例。仅环境变量引用名称以 `HYPERBOT_` 开头。请勿将凭据写入聊天、URL 参数、产品正文或工具结果。页面、截图、授权接口的返回正文可能被发给配置的模型、保存在私聊任务中并通过 QQ 返回。请在服务端先裁剪字段。更多说明见[私聊 Atlas](atlas.md)。

### 私聊原生只读资源

可在 `cache/hyperbot/computers.toml` 的本人配置下增加固定资源。以下为格式示例，部署时根据实际 MCP 工具列表确认带前缀的工具名、参数和只读标记。

```toml
[owners."qq:42:7".native.release]
service = "github"
tool = "github_get_latest_release"
arguments = { owner = "example", repo = "example" }
bearer_ref = "HYPERBOT_GITHUB_TOKEN"
```

`service` 支持 `github`、`gmail`、`calendar`。按账号分配最小权限令牌。可将 `bearer_ref` 换成已有的 OAuth 刷新配置。宿主安装了 SDK 的 `apps` 扩展。授权前不会连接服务。模型只能提供资源别名。本人需另行发送 `/审批 原生授权 release`，有效期 30 天。配置变化、过期或 `/审批 原生撤销 release` 后拒绝访问。令牌引用对应的账号改变时应更换引用名并重新授权。
