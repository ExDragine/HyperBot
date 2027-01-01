# Bot 与 Harness 独立部署

| 运行项目 | 本地职责 | 依赖和配置入口 |
| --- | --- | --- |
| [Bot](../projects/bot/README.md) | NoneBot2、Milky、QQ 身份与权限、消息库、附件、定时任务、渲染、投递和结算 | [依赖](../projects/bot/pyproject.toml)、[应用配置](../projects/bot/env.toml.example)、[连接](../projects/bot/acp.env.example) |
| [Harness](../projects/harness/README.md) | Pydantic AI、模型路由、Decision、技能、工作区、记忆、续答、周额度和 MCP | [依赖](../projects/harness/pyproject.toml)、[应用配置](../projects/harness/env.toml.example)、[监听](../projects/harness/acp.env.example) |

新版 Python 部署模板使用各自的 `state/`。已有部署保留原配置，升级前阅读[数据目录与备份](storage.md)。下方旧库拆分步骤使用历史布局。

## 从旧版 ACP 升级

本次更新把媒体移入 ACP 内容块，QQ 业务扩展升级为 `hyperbot.qq/v3`。Bot 与 Harness 需要一起更新。原有证书可沿用。旧令牌如含空格或 Bearer 语法不支持的字符，请用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成新值，在两端同步替换。可选令牌通过 WebSocket 握手的 `Authorization` 请求头发送。

先暂停新请求，等待在途轮次投递结算，再切换两端。旧版裸 TCP 与换行分帧已移除。已有双向 TLS 证书、主机名和端口可沿用。原先只用令牌的部署需补齐证书。协议固定为 ACP v2 Preview，Python SDK 固定为 `agent-client-protocol==1.2.0`。SDK 包版本、ACP 协议版本和 `hyperbot.qq/v3` 扩展版本分别管理。握手不支持 v1 回退。会话只在当前连接中有效，长期历史和续答仍使用应用层记录。

## 构建与安装

如果已拿到独立源码包，直接解压即可。开发仓库集中维护源文件，在仓库根目录用 Python 3.14 和[导出脚本](../scripts/export_project.py)组装两个发布项目。脚本拒绝覆盖非空目录。升级时导出到新目录，分别部署。每份产物拥有完整的源码、静态资源、依赖锁、启动入口、配置模板和 Dockerfile，可以分开维护及发布。运行时无需原仓库、另一个项目的源码或共享文件系统。

```sh
python scripts/export_project.py bot dist/bot --archive dist/hyperbot-bot.zip
python scripts/export_project.py harness dist/harness --archive dist/hyperbot-harness.zip
```

在两个项目内分别执行以下命令。Linux 如缺浏览器系统库，使用 Playwright 的 `--with-deps` 安装。

```sh
uv sync --locked --no-dev
uv run --locked --no-dev playwright install chromium --only-shell
cp .env.example .env
cp env.toml.example env.toml
cp acp.env.example acp.env
```

- Bot 在 `.env` 中配置 Milky、`NICKNAME` 与超级用户，按需设置本地命令使用的绘图、视频、语音识别及文档解析凭据。复制 `news.toml.example` 为 `news.toml` 配置日报。
- Harness 在 `env.toml` 中填写主模型、辅助模型、决策模型及各自使用的供应商凭据。默认名称由 `[bot].name` 设置。无外部工具时将 `mcp.json` 写为 `{}`。启用外部服务前逐一核对其地址和权限。
- 两端的 `env.toml` 都要求 `config_version = 2`。配置变更后分别重启对应服务。两个项目可独立配置相同类型的媒体能力。若要沿用同一策略，需要分别核对本地命令和 Agent 工具的模型、名单和限流参数。
- 不要将 QQ 凭据、`SUPERUSERS` 或消息库交给 Harness。Bot 不需要主模型凭据。配置和身份材料不要提交给版本库。

## 同机连接与启动

唯一端点为 `wss://127.0.0.1:8765/acp`，地址和端口可分别通过 `ACP_HOST` 与 `ACP_PORT` 修改。两端均需证书。首次同机部署可在开发仓库根目录执行以下命令。目标证书目录必须是新目录。

```sh
uv run --locked --group dev python scripts/init_acp_tls.py acp-certs --hostname 127.0.0.1
cp -r acp-certs/bot dist/bot/certs
cp -r acp-certs/harness dist/harness/certs
```

两端使用各自 `acp.env.example` 的证书路径。可选的 `ACP_TOKEN` 作为额外校验，设置时两端需填写相同的随机值，长度至少 32 个符合 RFC 6750 Bearer 语法的字符。令牌不能代替证书。

分别从对应项目的根目录启动。可使用各自的进程管理器，任一端都不负责拉起或关闭另一端。

```sh
# Harness
uv run --locked --no-dev python -m core.bridge.worker
```

```sh
# Bot
uv run --locked --no-dev nb run
```

Bot 启动时无需连接 Harness。服务离线时，依赖模型或额度的操作会失败，恢复后新请求会尝试重新连接。中断轮次不自动重放。联通后可用 `/model` 核对 Harness 的模型名，用 `/quota` 核对当前账号额度。

## 跨主机与认证

两端均配置双向 TLS。建议使用专用于这一对服务的 CA，只有授权的 Bot 持有客户端证书。服务端证书的 SAN 必须匹配 Bot 连接的主机名或 IP。可使用已有证书，也可从开发仓库生成一对有效期 365 天的证书。替换示例中的 `harness` 为真实连接名。脚本只写出两份 CA 公钥证书、本端证书和本端私钥，签发私钥不落盘。

```sh
uv run --locked --group dev python scripts/init_acp_tls.py acp-certs --hostname harness
```

将 `acp-certs/bot` 的内容交给 Bot，将 `acp-certs/harness` 的内容交给 Harness，各自放入本地 `certs/`。在两份 `acp.env` 中启用示例的 `ACP_TLS_CA`、`ACP_TLS_CERT`、`ACP_TLS_KEY`。Bot 的 `ACP_HOST` 写服务名，Harness 的 `ACP_HOST` 写本地监听地址。只允许 Bot 访问监听端口。进程环境中的 `ACP_*` 优先于 `acp.env`。配置不完整时拒绝连接。

Bot 通过 WSS 访问 Harness 的 `/acp`。每条 ACP v2 Preview JSON-RPC 消息使用一条 WebSocket 文本消息，单条上限为 256 MiB。仅接受无浏览器 Origin 的客户端。反向代理应透传 TLS，保留端到端客户端证书校验。Bot 禁止自动跟随重定向，也不使用系统代理。服务端不提供明文 WS、裸 TCP 或 HTTP RPC 回退。基础对话支持标准 ACP 客户端。QQ 两端需匹配 `hyperbot.qq/v3` 扩展。见 [ACP v2 SDK 说明](https://agentclientprotocol.github.io/python-sdk/experimental-v2/)和[会话、工具授权与附件边界](agent-boundaries.md)。不要把该端点开放给任意 ACP 客户端。获信任的客户端可发起计费请求并代表平台授予当轮身份。

## Docker Compose

[Compose 示例](../docker-compose.yml)分别从 `dist/bot` 和 `dist/harness` 构建镜像。先完成导出，准备各端 `.env` 和 `env.toml`、Bot 的 `news.toml`、Harness 的 `mcp.json`，按上一节用主机名 `harness` 在仓库根目录生成证书。Compose 直接挂载两份证书目录并注入连接参数，无需复制到构建目录。Linux 下确保容器用户 UID 10001 能读本端证书目录和私钥，保持私钥仅属主可读。

```sh
docker compose config --quiet
docker compose up -d --build
```

只发布 Bot 的 `3000:8080`，ACP 端口留在内部网络。两个服务使用各自的缓存卷。若要绑定宿主消息库目录，先创建可写目录并指定 `HYPERBOT_DATA_DIR`，再附加 [数据库挂载配置](../docker-compose.data.yml)。独立构建任一项目时，在导出目录执行 `docker build .`，运行时为它单独挂载配置、证书和可写的 `/app/cache`。

## 从合并版迁移

先停止写入并备份旧数据库、WAL 和缓存。确认旧容器的实际挂载路径，尤其要检查单文件绑定的 `hyperbot.db`。新 Compose 不会自动绑定旧单文件或迁移数据。不要删除旧卷或让两套部署并发写入。

1. Bot 保留原来的 `hyperbot.db` 或 `frontier.db`、日报库、QQ 附件和相关索引。直接运行时消息库默认位于项目根目录，容器内默认位于 `/app/cache`。媒体和上传文件仍在 `cache/sandbox/memory/{key}/` 的媒体子目录。
2. Harness 保留 `cache/sandbox/workspaces/`、私聊 `cache/sandbox/memory/{key}/SOUL.md`、`cache/hyperbot/groups/` 和 `cache/harness-tasks/`。使用独立的持久卷。Bot 按轮经 ACP 提供已授权附件。
3. 若旧库已有周额度表，在**第一次启动 Harness 前**，从开发仓库运行下列命令。将源文件替换为旧库备份路径。目标是 Harness 的 `HARNESS_BUDGET_DB`，默认 `cache/budget.db`。新安装或从未生成过这两张表时可以跳过。

```sh
python -m scripts.export_budget old/hyperbot.db dist/harness/cache/budget.db
```

[迁移工具](../scripts/export_budget.py)只读打开旧库，仅复制 `qq_spend` 和 `qq_spend_receipt`，拒绝覆盖目标文件。容器部署需将导出的文件放入实际 Harness 缓存卷。验证额度、私聊笔记和群聊撤回后再切换流量。

## 离线验收

在开发仓库中执行以下命令。验收脚本导出到临时目录，分别使用两个独立解释器，通过双向 TLS 运行真实 ACP 会话。模型由本地测试模型替代，无需 QQ 账号或外部密钥。

```sh
uv sync --locked --no-dev --project projects/bot
uv sync --locked --no-dev --project projects/harness
uv run --locked --group dev python scripts/check_deployments.py
```
