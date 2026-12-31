# HyperBot QQ

HyperBot QQ 是一个基于 [NoneBot2](https://nonebot.dev/) 与 Milky 适配器的 AI QQ 聊天机器人。QQ 消息经归一化、存储和回复门控后，默认由 [Pydantic AI Harness](docs/configuration.md#agent) 执行，支持多模型路由、工具调用、文件系统工作区、图片/视频生成、聊天记录检索、定时任务和 Web 管理面板。

QQ 私聊和群聊使用 Pydantic AI Harness，历史对话从 QQ 消息库读取。

- 私聊可直接提问、发文件或要求查询资料。主代理按需使用工具、维护本轮计划和委派文档分析。普通答复由 QQ 投递层发送。内容审核依赖所用模型供应商的策略，本地没有独立的内容分类或改写步骤。
- [群聊](docs/message_flow.md#群聊) 支持点名、唤醒词、引用追问和按配置主动回复。单独喊昵称或只 @ 机器人也能发起对话。

私聊和点名群聊中，模型可提出选择题。群聊请由原发起人在原群 @ 机器人后输入指令。请用文字发送 `继续任务 编号 答案`，单发 `继续任务` 可找回问题和编号。发送 `取消继续` 可清除待答问题和恢复记录。任务中断后，在发起新请求前发送 `恢复任务`，机器人会尝试总结已完成的步骤。总结生成或发送失败时可在原有效期内重试，原工具不会重复执行。详见[QQ 续答与恢复](docs/agent-sessions.md#qq-续答与恢复)。

已有部署请在重启前核对[环境变量和存储挂载](docs/configuration.md#升级已有部署)。

维护入口：[贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [变更记录](CHANGELOG.md) · [文档索引](docs/README.md)。设计文档描述当前边界或历史决策；具体行为以代码和测试为准。

## 能力概览

- **QQ 主链路**：群聊与私聊的文本、图片、语音、视频、文件、引用和合并转发；回复网关在媒体下载前完成黑白名单、@、唤醒词和 Decision LLM 判断。
- **智能体运行时**使用 Pydantic AI Harness。主模型可按需加载技能、检索历史、使用工作区与记忆、委派文档分析并调用平台工具。
- **富文本回复**：Markdown 正文与轻量组件按需渲染成长图，支持卡片、分区、步骤、表格、图表、公式、Mermaid、地图与网页快照；本地资源不依赖 CDN。
- **多模型路由**：OpenAI-compatible、Google Gemini、Anthropic Claude、DeepSeek 统一由供应商 profile 管理，模型目录提供上下文窗口与能力元数据。
- **工具与集成**覆盖平台操作、媒体生成、搜索、天文与地球科学、占卜、提醒与自动任务。[131 个常规工具](docs/harness-tool-audit.md)中，24 个查询直接声明为 Pydantic AI 工具。MCP 工具通过 `mcp.json` 接入。
- **DeepSeek 服务工具**中，服务账号余额仅限超级用户私聊查询。手动 OCR 只在私聊和点名群聊中开放，会将选定文件上传给 DeepSeek。自动解析附件仍由 [`document_parsing`](docs/deepseek-media.md) 单独控制。
- **沙箱计算**通过 `monty_calculate` 运行 Python 子集做统计和计算。每次使用独立进程，不挂载工作区，也不向沙箱提供 QQ、网络或其他工具。
- **2027 元旦祝福**在北京时间 1 月 1 日零点向通过群访问策略的群发送“新年快乐”。上线前可用 `/task info new_year_2027` 检查任务，详见[配置说明](docs/configuration.md#元旦祝福)。
- **运维能力**：FastAPI Dashboard、APScheduler 定时任务、独立新闻管线、Milky 申请事件处理、Wolfx 地震预警、QQ 持久会话与执行用量统计。

## 内置插件

`plugins/` 下由 NoneBot 加载 8 个插件包。管理命令中 `/update`、`/restart` 和 `/news` 仅超级用户可用。所有用户可通过 `/model` 查看当前模型配置，发送 `/额度`、`/周额度` 或 `/quota` 查看本周聊天额度的剩余百分比和进度条。查询命令不消耗聊天额度。`/task` 按超级用户或任务属主判断权限。

| 插件 | 功能 |
| --- | --- |
| `plugins/agent` | 核心对话入口：消息提取、引用上下文、DB 写入、回复门控、Agent 调度与回复发送 |
| `plugins/clockwork` | APScheduler 定时任务：内置任务、用户自动任务、任务命令和执行历史；`daily_news` 只注册任务，处理器位于 `plugins/news` |
| `plugins/dashboard` | FastAPI Dashboard：JWT 鉴权、状态/消息/设置/任务管理 API 与 `/dashboard` 静态前端 |
| `plugins/events` | Milky 申请事件：独立持久化收件箱、规则/受限决策、执行校验与恢复；默认只记录，`/events` 仅超级用户私聊管理 |
| `plugins/news` | 调用主 Agent 的 `daily-news` 技能，负责证据校验、归档、渲染与逐目标投递 |
| `plugins/playground` | `/paint`、`/video` 命令和戳一戳响应，复用共享图片/视频服务 |
| `plugins/toolbox` | `/update`、`/restart`、`/model`、`/quota`、`/set wake`、`/vehelp` 等管理命令 |
| `plugins/wolfx` | Wolfx CENC 地震预警：WebSocket 长连接、事件去重、渲染与推送 |

## 核心架构

```text
QQ / Milky MessageEvent
  ↓
plugins/agent on_message(priority=10)
  ↓
消息段提取 → 归一化 → 引用上下文 → DB 存储
  ↓
message_gateway 门控（黑白名单 / @ / 唤醒词 / Decision LLM）
  ↓
媒体下载与附件索引 → QqRequest → QqTurnService 排队并准备本轮 QQ 历史
  ↓
ConversationOrchestrator → QqConversation（核对身份，绑定本轮权限）
  ↓
HyperBotCore → HyperBotRuntime.prompt → ChatEngine.chat_agent() → EntryPolicy
  ↓
Pydantic AI Agent.run → Harness 技能、工作区、记忆、规划与子代理 → 工具执行与结果提取
  ↓
QqDelivery → UniMessage 文本、图片、视频或文件回复 → 回执结算
```

通讯、会话编排和 Harness 通过进程内接口协作。详见[各层职责与独立调用示例](docs/agent-boundaries.md)。

- 先存储、后门控、再下载媒体，未触发回复的图片和视频不会被下载。
- 群聊主动回复判断按需读取最多 4 条历史，私聊和直接点名跳过这次查询。
- 同一机器人在同一群内串行处理问答。不同群和不同私聊可并发。
- 工作区和附件按群号或私聊用户划分。群聊的 Harness 笔记按机器人账号和群号隔离。详见[会话与记忆](docs/agent-sessions.md#会话与长期记忆)。
- QQ 投递层把可信的 `AgentArtifact` 转换为平台消息。多媒体工件拆分后串行发送。

完整消息路径、历史边界与投递语义见 [消息、上下文与投递边界](docs/message_flow.md)。

## Agent 工具能力

平台、技能和供应商工具通过 `utils.tool_registry.tool` 声明。Harness 的 `Skills` 扫描内置技能，带工具的技能由同名 Pydantic AI `Capability` 管理。模型加载技能或成功读取对应的 `SKILL.md` 后，下一次请求才能使用本轮获准的工具。远端工具通过原生 `MCPToolset` 接入。详见[技能加载与上下文](docs/agent-execution-controls.md#上下文与文件处理)。

| 类别 | 代表能力 |
| --- | --- |
| 平台操作 | 发送消息/图片/视频/文件，好友、群组、群文件、公告、精华、反应、戳一戳 |
| 历史记忆 | 当前会话最近对话、聊天记录搜索、平台分页历史、按消息读取附件 |
| 子代理 | `document-agent` 只读分析本地文档 |
| 媒体生成 | AI 绘图、图片编辑、AI 视频 |
| 自动任务 | 创建、列出、暂停、恢复、取消用户自动任务 |
| 网络与资料 | 主模型原生联网，官方 DeepSeek Flash Responses 支持服务端搜索与链接读取 |
| 天文空间 | 极光、彗星、卫星图、火箭发射、空间天气 |
| 地球与天气 | 地震、雷达、风场、台风和 ENS 气象媒体 |
| 游戏/业务工具 | NRC 远行商人、精灵蛋、活动日历等 |
| 占卜 | 易经、塔罗 |

部分工具是受限工具：网页截图/录屏只有在用户明确要求查看网页外观或录制页面时才暴露；ENS 专业气象工具有独立前缀和门控规则。调用预算、用量统计和错误处理约定见 [Agent 执行控制](docs/agent-execution-controls.md)。MCP 外部工具在首轮 Agent 执行时异步发现，单个服务故障不会使全部工具失效。

上表列出机器人提供的工具。实际可用范围取决于[当前会话与权限](docs/message_flow.md#执行与投递检查)。前台私聊和群聊均支持规划和只读文档委派。只有私聊或点名群聊在 AskUser 追问时保存计划，发起人凭编号续答后才能接着使用。每个 QQ 号跨私聊和群聊共享每周 1 美元的模型费用额度，可用 `[limits].qq_weekly_usd_limit` 调整，0 关闭。详见[执行控制](docs/agent-execution-controls.md)。

## 技术栈

| 层面 | 技术 |
| --- | --- |
| 运行时 | Python 3.14+、uv |
| Bot 框架 | NoneBot2、FastAPI driver、nonebot-adapter-milky、nonebot_plugin_alconna |
| Agent | pydantic-ai-slim、pydantic-ai-harness |
| 模型 | OpenAI-compatible、Google Gemini、Anthropic Claude、DeepSeek |
| 存储 | SQLite、SQLModel、FTS5、WAL |
| 渲染/浏览器 | Playwright、markdown-it-py、Mermaid、Apache ECharts、KaTeX、Prism |
| 定时任务 | APScheduler / nonebot-plugin-apscheduler |
| 部署 | Docker、docker compose、uv |

## 快速开始

### 环境要求

- Python 3.14+ 与 [uv](https://docs.astral.sh/uv/)
- Playwright 浏览器依赖
- 可用的 Milky 服务和对应 NoneBot 配置
- 至少一个可用 LLM API key

### 安装

```bash
uv sync --locked
uv run --locked playwright install
```

本分支仅支持 Pydantic AI。升级时请删除 `[agent]` 中的 `runtime` 字段，或将其设为 `"pydantic_ai"`。其他值会在加载配置时被拒绝。详见[运行时配置](docs/configuration.md#agent)。

语音识别和语音合成的 Python 依赖已包含在默认 `uv sync` 安装中，无需安装 extras。
启用 `[speech_recognition]` / `[speech_synthesis]` 后，网关会按需调用 DeepSeek 的 ASR/TTS API；
QQ SILK 只在本地做格式转换，不再下载或加载语音模型。
配置与平台限制见 [DeepSeek 媒体能力](docs/deepseek-media.md)。

项目使用腾讯云 PyPI 镜像作为 uv 默认源。使用官方 DeepSeek profile 时，服务端审核参数见[供应商配置](docs/configuration.md)。

### 配置

```bash
cp .env.example .env
cp env.toml.example env.toml
```

在 `.env` 中设置 `NICKNAME`、`SUPERUSERS`、`HOST`/`PORT` 等 NoneBot 参数。在 `env.toml` 中填写主模型、辅助模型和所用供应商的 API key，并设置 Dashboard 密码。Decision 默认使用 DeepSeek。其余选项按需覆盖，保留 `config_version = 2`。使用 MCP 工具时复制对应配置。

```bash
cp mcp.json.example mcp.json
```

真实配置文件包含密钥，请保留在本地。[配置参考](docs/configuration.md)

### 启动

```bash
bash run.sh
```

Windows 使用 `.\run.ps1`。两个脚本都会循环执行 `uv run --locked --no-dev nb run`，进程退出 5 秒后自动重启。

### Docker

先准备 `.env`、`env.toml` 和 `mcp.json`。首次部署请创建容器用户可写的 `hyperbot-data/` 目录，让 SQLite 的日志和主库保存在一起。如果已有数据，请先按[升级说明](docs/configuration.md#升级已有部署)核对旧库和缓存卷，避免在空目录中另建数据库。

```bash
docker compose -f docker-compose.yml -f docker-compose.data.yml up -d
```

Compose 服务名为 `hyperbot-qq`，默认把容器 `8080` 映射到宿主 `3000`。管理面板位于 `http://localhost:3000/dashboard`。配置、数据库和缓存由运行时提供，镜像不包含这些数据。

## 配置概览

| 文件 | 用途 |
| --- | --- |
| `.env` | NoneBot 启动参数、全局名称和别名（`NICKNAME`）、[Logfire 请求监控](docs/configuration.md#logfire-请求监控) |
| `env.toml` | HyperBot QQ 应用配置：system prompt、模型与供应商、功能开关、策略、限额和 Dashboard |
| `mcp.json` | MCP 外部工具服务器定义 |

Logfire 默认开启。每次 Pydantic AI 模型请求结束后，本地日志会显示耗时、状态和 Token 用量。要在 Logfire 项目中查看调用链，在 `.env` 中设置 `LOGFIRE_TOKEN` 并重启。设置 `HYPERBOT_LOGFIRE_ENABLED=false` 可关闭监控。

`env.toml` 的要点：

- `[bot]`、`[models]`、`[providers.*]`、`[document_parsing]`、`[key]`、`[features]`、`[agent]`、`[limits]`、`[storage]`、`[dashboard]` 等配置段覆盖人设、模型角色、供应商协议、文件解析、开关与限额。
- `*_model_provider` 填写 `[providers.<name>]` 的名称而不是 URL；`type` 选择供应商类型，`api_mode` 选择接口协议，密钥和 base URL 保存在 profile。
- 绘画和视频 provider 的 `type` 必须为 `openai`；绘画协议跟随 `api_mode`，视频使用 Videos API。
- `[agent_policy]` / `[auto_reply_policy]` / `[paint_policy]` 控制响应名单、主动回复和媒体生成权限。
- Dashboard 保存会原子重载配置，同时返回 `changed_fields`、`config_revision`、`activation` 和 `restart_required`；`.env` 和 `mcp.json` 修改仍需重启。

逐字段说明、模型路由规则、provider 协议矩阵、访问策略语义和重载细节见 [配置参考](docs/configuration.md)。

## 自动任务与投递

Clockwork 启动时会自动建表，记录任务绑定的机器人账号和正在执行的任务。升级前已存在的任务会保留。新建 QQ 自动任务使用创建时的机器人账号。没有绑定机器人账号的旧用户自动任务无法执行。请暂停旧任务，再通过目标账号重新创建。

- 用户自动任务只开放联网、领域技能和媒体生成。群聊、私聊和静默任务均不继承前台聊天权限，不能读取聊天历史、操作工作区或直接发送 QQ 消息。最终正文和工件由调度器按投递模式处理。详见[自动任务权限](docs/agent-execution-controls.md#qq-工具与自动任务)。
- 用户群自动任务仅支持一个目标群。超级用户可用 `/task groups <job_id> set <群号>` 修改。已绑定账号的任务会先核对该机器人是否已入群。若历史群组配置与投递目标不一致，系统会停止执行该任务，核对并重新设置群号即可修复。私聊任务不能改为群任务，内置群发任务仍支持多个群。
- 手动运行和定时触发共用执行记录。同一任务执行中不能重复触发或改群。一次性任务成功后归档。部分送达或发送期间中断会暂停该任务，核对 QQ 记录后再决定是否恢复。若进程在发送时退出且未能记录结果，系统会阻止再次发送。确认未送达后可取消旧任务并重新创建。
- 日报按每期、每个群分别记录投递结果。失败重试和结果不明时的处理见[日报运维说明](docs/news-plugin.md)。

## Dashboard

启动后 Dashboard 挂载到：

```text
http://localhost:8080/dashboard
```

API 前缀为 `/api/dashboard`，现有分组包括 auth、status、tasks、messages 和 settings。首次部署时设置密码，省略 `jwt_secret` 时系统会生成随机密钥。配置保存与重载语义见 [配置参考](docs/configuration.md)。

## 项目结构

```text
hyperbot-qq/
├── plugins/
│   ├── agent/          # QQ 事件、引用、归一化、门控、附件和上下文
│   ├── clockwork/      # 定时任务系统（daily_news 处理器位于 plugins/news）
│   ├── dashboard/      # FastAPI Dashboard 和静态前端
│   ├── events/         # Milky 申请事件的收件箱、规则/决策与执行恢复
│   ├── news/           # 主 Agent 日报的校验、归档和投递
│   ├── playground/     # /paint 和 /video
│   ├── toolbox/        # 管理命令
│   └── wolfx/          # CENC 地震预警 WebSocket 监听与推送
├── tools/              # Agent 工具与 MCP 接入
├── utils/              # agents/ 包、agent_protocol/、消息、DB、LLM、渲染、HTTP、Milky helper
├── models/             # 供应商模型目录与 OpenRouter / LobeHub 名称表
├── skills/             # 只读内置 Skill，运行时挂载到 /skills
├── prompts/            # 共享 Agent 提示词；插件专属提示词随插件保存
├── renderer/           # Markdown 本地图表/公式/代码高亮前端源码
├── templates/          # 共享渲染模板；插件专属模板随插件保存
├── data/               # 易经、塔罗等静态数据
├── scripts/            # 维护脚本
├── test/               # pytest / nonebug 测试
├── docs/               # 设计文档、配置参考、文档索引与历史归档
├── cache/              # 运行时缓存和 sandbox
├── hyperbot.db         # 新安装的默认 SQLite 数据库
├── env.toml.example
├── mcp.json.example
└── pyproject.toml
```

## 测试与维护

```bash
uv sync --locked --group dev
uv run --locked pytest --collect-only -q
uv run --locked pytest test/ -q
uv run --locked ruff check .
uv run --locked python scripts/check_local_links.py
uv run python scripts/database_maintenance.py diagnose
```

测试使用 nonebug、pytest-asyncio 和第三方 stub；fixture 会生成临时 `env.toml`，不依赖本地真实配置。修改消息主流程、数据库 schema、工具权限、Agent backend 或 LLM 路由时应补针对性测试。CI 按 `uv.lock` 安装相同依赖，执行全量测试、Ruff、本地链接检查和渲染器资源校验；类型检查范围见 [贡献指南](CONTRIBUTING.md)。

## 文档导航

- [文档索引](docs/README.md)：按入门、架构与运行时、平台与集成、存储与运维、历史归档分类的全部文档。
- 常用入口为 [配置参考](docs/configuration.md)、[消息投递边界](docs/message_flow.md)、[Agent 执行控制](docs/agent-execution-controls.md) 和 [QQ 持久会话](docs/agent-sessions.md)。
- 插件、渲染器、模型目录与内置 Skill 的说明见各自目录下的 README/SKILL.md（已汇总到 [文档索引](docs/README.md)）；历史设计计划与审查记录保存在 [docs/archive/](docs/archive/README.md)，不作为当前行为依据。

## 开发提示

- 新工具按[工具声明与权限](docs/harness-tool-audit.md)选择 `LocalQuery` 或 `@tool`。领域工具放在对应技能的 `tools/` 下，在 `SKILL.md` 的 `metadata.include_tools` 中声明。
- 新插件：放入 `plugins/`，NoneBot 会按 `pyproject.toml` 的 `plugin_dirs` 加载。
- 不要在 `utils/agents/cognitive.py` 顶层 import 具体工具模块，容易触发循环依赖；`UniMessage` 等 alconna import 尽量延迟到 NoneBot 环境就绪后。
- 涉及消息主流程、DB schema、工具权限、Agent backend、LLM 路由的改动需要补测试，更多约定见 [AGENTS.md](AGENTS.md)。

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
