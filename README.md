# HyperBot QQ

HyperBot QQ 是一个基于 [NoneBot2](https://nonebot.dev/) 与 Milky 适配器的 AI QQ 聊天机器人。QQ 消息经归一化、存储和回复门控后，默认由 [Pydantic AI Harness](docs/configuration.md#agent) 执行，支持多模型路由、工具调用、文件系统工作区、图片/视频生成、聊天记录检索、定时任务和新闻归档。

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
- **2027 元旦祝福**在北京时间 1 月 1 日零点向通过群访问策略的群发送“新年快乐”。仅在指定时间窗口投递，过期不补发，详见[配置说明](docs/configuration.md#元旦祝福)。
- **运维能力**：APScheduler 定时任务、独立新闻管线、Milky 申请事件处理、Wolfx 地震预警、QQ 持久会话与执行用量统计。

## 内置插件

`plugins/` 下由 NoneBot 加载 7 个插件包。管理命令中 `/update`、`/restart` 和 `/news` 仅超级用户可用。所有用户可通过 `/model` 查看当前模型配置，发送 `/额度`、`/周额度` 或 `/quota` 查看本周聊天额度的剩余百分比和进度条。查询命令不消耗聊天额度。`/task` 按超级用户或任务属主判断权限。

| 插件 | 功能 |
| --- | --- |
| `plugins/agent` | 核心对话入口：消息提取、引用上下文、DB 写入、回复门控、Agent 调度与回复发送 |
| `plugins/clockwork` | APScheduler 定时任务：内置任务、用户自动任务、任务命令和执行历史；`daily_news` 只注册任务，处理器位于 `core.adapters.news.scheduler` |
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
HyperBotCore → AcpRuntime → ACP v2 Preview / WSS → Harness 服务
  ↓
HyperBotRuntime.prompt → ChatEngine.chat_agent() → EntryPolicy
  ↓
Pydantic AI Agent.run → Harness 技能、工作区、记忆、规划与子代理 → 工具执行与结果提取
  ↓
QqDelivery → UniMessage 文本、图片、视频或文件回复 → 回执结算
```

NoneBot2 和 Pydantic AI Harness 独立运行。两端只通过 ACP 通信。Bot 保存 QQ 身份、工具授权、消息和送达记录，Harness 管理模型、工作区、记忆和周额度。断线后下一次请求按需重连，结果未知的轮次不重放。见[独立部署与升级](docs/deployment.md)和[协议与权限边界](docs/agent-boundaries.md)。

- 先存储、后门控、再下载媒体，未触发回复的图片和视频不会被下载。
- 群聊主动回复判断按需读取最多 4 条历史，私聊和直接点名跳过这次查询。
- 同一机器人在同一群内串行处理问答。不同群和不同私聊可并发。
- 工作区和附件按群号或私聊用户划分。群聊的 Harness 笔记按机器人账号和群号隔离。详见[会话与记忆](docs/agent-sessions.md#会话与长期记忆)。
- QQ 投递层把可信的 `AgentArtifact` 转换为平台消息。多媒体工件拆分后串行发送。

完整消息路径、历史边界与投递语义见 [消息、上下文与投递边界](docs/message_flow.md)。

## Agent 工具能力

QQ 平台工具使用 `core.capabilities.declarations` 声明。Harness 通过 `core.capabilities.tool_registry` 适配原生工具。Harness 的 `Skills` 扫描内置技能，带工具的技能由同名 Pydantic AI `Capability` 管理。模型加载技能或成功读取对应的 `SKILL.md` 后，下一次请求才能使用本轮获准的工具。远端工具通过原生 `MCPToolset` 接入。详见[技能加载与上下文](docs/agent-execution-controls.md#上下文与文件处理)。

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
| 存储 | SQLite、SQLAlchemy、aiosqlite、Alembic、FTS5、WAL，见[本地存储](docs/storage.md) |
| 渲染/浏览器 | Playwright、markdown-it-py、Mermaid、Apache ECharts、KaTeX、Prism |
| 定时任务 | APScheduler / nonebot-plugin-apscheduler |
| 部署 | Docker、docker compose、uv |

## 快速开始

开发仓库集中维护源码和集成测试。两个发布项目各有自己的 Python 3.14 环境、依赖锁、配置模板、启动脚本和 Dockerfile。先在仓库根目录导出到两个空目录。

```sh
python scripts/export_project.py bot dist/bot
python scripts/export_project.py harness dist/harness
```

分别在两个目录执行 `uv sync --locked --no-dev` 和 `uv run --locked playwright install chromium --only-shell`。复制各自的 `.env.example`、`env.toml.example`、`acp.env.example`，去掉 `.example` 后缀。Bot 端配置 Milky，Harness 端配置模型和密钥。两端通过 `wss://<host>:8765/acp` 通信，同机也需要双向 TLS 证书。标准 ACP v2 客户端可使用受限基础对话，QQ 操作需要双方协商 `hyperbot.qq/v3`。详见[独立部署、Docker 和数据迁移](docs/deployment.md)。

| 项目 | 工作目录 | 启动命令 |
| --- | --- | --- |
| [Harness](projects/harness/README.md) | `dist/harness` | `uv run --locked --no-dev python -m core.bridge.worker` |
| [NoneBot2](projects/bot/README.md) | `dist/bot` | `uv run --locked --no-dev nb run` |

两个目录均可单独复制到其他主机。根目录的 `pyproject.toml` 和 `uv.lock` 供开发与集成测试使用。

## 配置概览

| 文件 | 用途 |
| --- | --- |
| `.env` | Bot 的 NoneBot 运行参数，或 Harness 的额度库与[请求监控](docs/configuration.md#logfire-请求监控) |
| `env.toml` | 两个项目分别配置本地启用的功能、模型、供应商和限额 |
| `acp.env` | 本端连接地址、端口和认证材料路径 |
| `mcp.json` | Harness 的外部工具定义 |
| `news.toml` | Bot 的日报配置 |

`env.toml` 的要点：

- `[bot]`、`[models]`、`[providers.*]`、`[document_parsing]`、`[key]`、`[features]`、`[agent]`、`[limits]`、`[storage]` 等配置段覆盖人设、模型角色、供应商协议、文件解析、开关与限额。
- `*_model_provider` 填写 `[providers.<name>]` 的名称而不是 URL；`type` 选择供应商类型，`api_mode` 选择接口协议，密钥和 base URL 保存在 profile。
- 绘画和视频 provider 的 `type` 必须为 `openai`；绘画协议跟随 `api_mode`，视频使用 Videos API。
- `[agent_policy]` / `[auto_reply_policy]` / `[paint_policy]` 控制响应名单、主动回复和媒体生成权限。
- 配置文件修改后重启服务。已有配置中的旧面板段不再读取，可直接删除。

逐字段说明、模型路由规则、provider 协议矩阵、访问策略语义和重载细节见 [配置参考](docs/configuration.md)。

## 自动任务与投递

Clockwork 的[任务存储、状态规则和定时触发](docs/architecture.md#clockwork-调度)分别实现。Bot 启动时按数据库恢复任务，配置文件中的目标群只用于创建缺失的内置任务。使用 `/task groups` 修改已有任务的群组。

Clockwork 启动时会自动建表，记录任务绑定的机器人账号和正在执行的任务。升级前已存在的任务会保留。新建 QQ 自动任务使用创建时的机器人账号。没有绑定机器人账号的旧用户自动任务无法执行。请暂停旧任务，再通过目标账号重新创建。

- 用户自动任务只开放联网、领域技能和媒体生成。群聊、私聊和静默任务均不继承前台聊天权限，不能读取聊天历史、操作工作区或直接发送 QQ 消息。最终正文和工件由调度器按投递模式处理。详见[自动任务权限](docs/agent-execution-controls.md#qq-工具与自动任务)。
- 用户群自动任务仅支持一个目标群。超级用户可用 `/task groups <job_id> set <群号>` 修改。已绑定账号的任务会先核对该机器人是否已入群。若历史群组配置与投递目标不一致，系统会停止执行该任务，核对并重新设置群号即可修复。私聊任务不能改为群任务，内置群发任务仍支持多个群。
- 手动运行和定时触发共用执行记录。同一任务执行中不能重复触发或改群。一次性任务成功后归档。部分送达或发送期间中断会暂停该任务，核对 QQ 记录后再决定是否恢复。若进程在发送时退出且未能记录结果，系统会阻止再次发送。确认未送达后可取消旧任务并重新创建。
- 日报按每期、每个群分别记录投递结果。失败重试和结果不明时的处理见[日报运维说明](docs/news-plugin.md)。

## 项目结构

```text
hyperbot-qq/
├── plugins/
│   ├── agent/          # QQ 事件、引用、归一化、门控、附件和上下文
│   ├── clockwork/      # 定时任务系统
│   ├── events/         # Milky 申请事件的收件箱、规则/决策与执行恢复
│   ├── news/           # 日报命令注册和预览
│   ├── playground/     # /paint 和 /video
│   ├── toolbox/        # 管理命令
│   └── wolfx/          # CENC 地震预警 WebSocket 监听与推送
├── tools/              # Agent 工具与 MCP 接入
├── core/
│   ├── contracts/      # 消息、执行与投递契约
│   ├── application/    # 会话编排、QQ 授权、任务、日报
│   ├── bridge/         # ACP 客户端、独立服务入口和 QQ 工具回调
│   ├── runtime/        # Pydantic AI 和 Harness
│   ├── capabilities/   # 本地工具、技能与 MCP
│   ├── providers/      # 模型供应商和路由
│   ├── adapters/       # Milky、调度器、日报投递
│   ├── infrastructure/ # 配置、存储、媒体和渲染
│   └── bootstrap/      # 宿主服务装配
├── models/             # 供应商模型目录与 OpenRouter / LobeHub 名称表
├── skills/             # 只读内置 Skill，运行时挂载到 /skills
├── prompts/            # 共享 Agent 提示词；插件专属提示词随插件保存
├── renderer/           # Markdown 本地图表/公式/代码高亮前端源码
├── templates/          # 共享渲染模板；插件专属模板随插件保存
├── data/               # 易经、塔罗等静态数据
├── projects/bot/       # Bot 依赖锁、发布清单、配置模板和镜像
├── projects/harness/   # Harness 依赖锁、发布清单、配置模板和镜像
├── scripts/            # 独立打包、部署验收与维护脚本
├── test/               # pytest / nonebug 测试
├── docs/               # 设计文档、配置参考、文档索引与历史归档
├── cache/              # 运行时缓存和 sandbox
├── hyperbot.db         # 未设置 HYPERBOT_STATE_DIR 时的 SQLite 数据库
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
- 不要在 `core/runtime/cognitive.py` 顶层 import 具体工具模块，容易触发循环依赖；`UniMessage` 等 alconna import 尽量延迟到 NoneBot 环境就绪后。
- 涉及消息主流程、DB schema、工具权限、Agent backend、LLM 路由的改动需要补测试，更多约定见 [AGENTS.md](AGENTS.md)。

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
