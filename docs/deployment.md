# 单项目双进程部署

仓库根目录的 `pyproject.toml`、`uv.lock` 和[配置模板](../env.toml.example)适用于全部启动方式。Bot 负责 QQ 身份、平台工具授权和投递结算。Harness 负责模型、工具执行、记忆与工作区。两者只通过 ACP v2 Preview 交换业务消息。

## 本地启动

安装 uv 和 Python 3.14 或让 uv 安装所需解释器。Windows 推荐 PowerShell 7。在项目根目录执行。

```powershell
pwsh -File ./setup.ps1
```

初始化会同步锁定依赖、安装 Playwright Chromium 并补齐缺失的配置。已安装浏览器时可以传 `-SkipBrowser`。在 `.env` 中取消 `MILKY_CLIENTS` 的注释并设置实际地址、令牌和 `SUPERUSERS`，在 `env.toml` 设置模型和供应商密钥。检查 `news.toml` 与 `mcp.json`，登录 Milky 后运行以下命令。

```powershell
pwsh -File ./start.ps1
```

也可以直接用 uv。修改配置后重启 Bot。

```sh
uv sync --locked --no-dev
uv run --locked --no-dev playwright install chromium --only-shell
uv run --locked --no-dev python -m scripts.local_setup
# 完成配置后启动
uv run --locked --no-dev nb run
```

| `[harness]` 设置 | 行为 |
| --- | --- |
| `mode = "local"` | 默认。Agent 插件通过当前解释器启动一个子进程，使用 SDK 的 stdio 管道。stdout 专用于 ACP，日志走 stderr。 |
| `auto_start = false` | 首次需要 Harness 时启动。默认随 Bot 启动。 |
| `auto_restart = true` | 本地进程退出或启动失败后自动重试，间隔从 1 秒退避至 30 秒。关闭此项后，失败需重启 Bot。 |
| `startup_timeout_seconds = 60` | 本地启动和协议握手的超时秒数。 |
| `mode = "remote"` | 需要时连接远程 WSS，Bot 不负责拉起或停止远端服务。 |
| `mode = "disabled"` | 不建立 ACP 连接，聊天入口停用，依赖 Harness 的命令和任务无法执行。 |

关闭 Bot 时插件撤销会话授权并回收本地进程。连接中断后不自动重放当前轮次、平台操作或投递。等待新的连接后再发起新请求。两种传输共用[会话与权限协议](agent-boundaries.md#acp-进程边界)。

本地子进程从宿主收到筛选后的配置快照。Bot 默认使用 `state/bot`，Harness 使用 `[harness].state_dir` 指向的 `state/harness`，两者不得重叠。两个进程默认使用相同系统账号，文件访问仍受该账号的系统权限控制。需要系统级隔离时请选择远程模式和独立账号。

## 迁移已有数据

先停止旧服务，单独备份配置、数据库和附件。首次启动前按来源**任选一条**执行。目标 `state/` 必须不存在。

```powershell
# 当前目录仍是旧单进程布局，保留本地配置
pwsh -File ./setup.ps1 -MigrateFrom .
# 从另一份单进程目录复制并导入配置
pwsh -File ./setup.ps1 -MigrateFrom 'D:\old-hyperbot' -ImportConfig
```

- 单进程迁移拆分消息库、日报、附件、额度、笔记、工作区和任务恢复数据。旧版根目录的 `hyperbot.db` 或 `frontier.db` 中的额度和回执移至 `state/harness/budget.db`，消息库和 `news.db` 复制到 `state/bot/`。脚本在临时目录处理数据库副本和附件索引，检查通过后发布 `state/`。原数据保留。
- 原地迁移会先将已有 `.env` 备份为 `.env.pre-migration`，再于迁移成功后追加 Bot 状态路径。从其他目录导入配置推荐使用干净的检出目录，已有不同内容的配置不会被覆盖。
- `-ImportConfig` 读取旧 `.env`、版本 2 的 `env.toml` 和可用的 `news.toml`。旧 Dashboard 字段会被忽略。本地模式默认启用，无需证书。原地升级保留 `mcp.json`，跨目录导入时请另行检查并复制需要的 MCP 配置。
- 仅支持标准目录。自定义数据库、外置挂载、旧容器卷请先按[存储说明](storage.md)单独备份和核验。切换前验证历史、附件、周额度、任务和笔记。回退时停机并恢复旧程序、原配置和备份。

如果旧项目同时有 `sandbox/` 和 `cache/sandbox/`，脚本只迁移后者，保留根目录的 `sandbox/`。遇到旧版脚本误报 `State directory supplied with --legacy` 时，请更新代码，在旧项目根目录重试 `pwsh -File ./setup.ps1 -MigrateFrom .`。无需删除 `sandbox/` 或 `.env.pre-migration`。若只有根目录的 `sandbox/` 存有记忆或工作区，请先核对实际数据布局。

## 远程 WSS

两台机器使用同一版本的项目和依赖锁，各自保管配置和状态。服务端配置模型、密钥和机器人名称，客户端配置 QQ、平台权限以及本机使用的服务。可在可信机器上生成一对证书，将主机名换成 Bot 实际连接的 DNS 名或 IP。

```sh
uv run --locked --group dev python scripts/init_acp_tls.py acp-certs --hostname harness.example.org
```

仅将 `acp-certs/bot/` 与 `acp-certs/harness/` 分别放到对应机器的 `acp-certs/` 下。修改 Bot 的 `env.toml` 中已有段落。

```toml
[harness]
mode = "remote"

[harness.remote]
host = "harness.example.org"
port = 8765
ca = "acp-certs/bot/ca.pem"
cert = "acp-certs/bot/bot.pem"
key = "acp-certs/bot/bot.key"
```

服务端在同一配置段设置监听地址和端口，证书路径改为 `acp-certs/harness/ca.pem`、`acp-certs/harness/harness.pem` 和 `acp-certs/harness/harness.key`。只允许可信 Bot 访问监听端口。双向 TLS 必需，可另设两端一致、至少 32 字符的 `token`。进程变量 `ACP_HOST`、`ACP_PORT`、`ACP_TLS_CA`、`ACP_TLS_CERT`、`ACP_TLS_KEY`、`ACP_TOKEN` 可覆盖相应字段。

服务端执行 `pwsh -File ./start.ps1 -RemoteServer` 或 `uv run --locked --no-dev python -m core.bridge.worker`。Bot 仍用常规启动命令，通过 `wss://harness.example.org:8765/acp` 连接。服务端独立管理退出和重启。

## Docker 和验收

准备好根目录的 `.env`、`env.toml`、`news.toml` 和 `mcp.json` 后执行 `docker compose up -d --build`。默认单容器启动两个进程，挂载 `/app/state` 和 `/app/cache`。旧数据卷不会自动迁移。使用容器时请将 Milky 地址设置为容器可达的地址。

在开发环境运行 `uv run --locked --group dev python scripts/check_deployments.py`，使用临时配置和离线模型分别验证 stdio 与双向 TLS WSS。
