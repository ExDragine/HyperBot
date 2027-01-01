# HyperBot Harness · Pydantic AI

本项目独立提供 ACP 服务，负责模型、技能、工作区、记忆和额度。服务无需 NoneBot、QQ 账号或平台数据库。

若此目录只有项目清单和模板，请先在开发仓库根目录执行 `python scripts/export_project.py harness dist/harness`，进入导出的目录。独立源码包可直接解压使用。

## 安装

使用 Python 3.14 和 uv，在本项目根目录执行。

```sh
uv sync --locked --no-dev
uv run --locked --no-dev playwright install chromium --only-shell
cp .env.example .env
cp env.toml.example env.toml
cp acp.env.example acp.env
echo '{}' > mcp.json
```

在 `env.toml` 中设置名称、主模型、辅助模型、决策模型和对应供应商凭据。按需配置 `mcp.json`。持久化工作区、记忆、任务与额度账本。

## 连接与启动

将 `ACP_HOST` 设为本地监听地址。默认端点为 `wss://127.0.0.1:8765/acp`。所有部署均要求双向 TLS。在 `acp.env` 中填写 `ACP_TLS_CA`、`ACP_TLS_CERT`、`ACP_TLS_KEY` 三个本地路径。可额外设置两端一致的随机 `ACP_TOKEN`，至少 32 个符合 RFC 6750 Bearer 语法的字符。

采用专用 CA 签发的双向 TLS 证书，服务端证书需匹配连接地址。仅将本端私钥交给本服务。不要向公网开放 ACP。进程环境优先于 `acp.env`。

```sh
uv run --locked --no-dev python -m core.bridge.worker
```

配置令牌后，Bot 通过 WebSocket 握手的 `Authorization: Bearer` 请求头提交令牌。令牌不进入 ACP 消息。

QQ 业务使用 ACP v2 Preview 与 `hyperbot.qq/v3` 扩展，双方必须支持相同版本。升级时请同时更新 Bot 与 Harness，旧版 ACP v1 连接会被拒绝。项目独立启停。不要重放中断或结果未知的请求。

通过认证的标准 ACP v2 客户端也可以直接使用 `initialize`、`session/new`、`session/prompt` 和 `session/close`。每次对话使用新会话，等待 `session/update` 的 `idle` 终态。未协商 QQ 扩展的基础会话支持文本、图片和音频，禁用本地工具、原生联网和 QQ 操作。客户端证书仍代表可信宿主，模型调用可能产生费用。

用 `docker build .` 可单独构建镜像。运行时通过环境变量设置连接参数，挂载本端配置文件到 `/app` 下的同名路径，并将本端可写的持久卷挂载到 `/app/cache`。

## 存储与升级

新版模板将持久数据放在本项目的 `state/`。已有部署保留原配置，不要直接切换目录。未设置 `HYPERBOT_STATE_DIR` 时保持历史布局。容器挂载旧卷时显式设置 `HYPERBOT_STATE_DIR=/app/cache`。

停机后分别备份，恢复到不存在的新目录。自定义数据库路径、配置与证书请另行备份。旧布局将备份命令中的 `state` 改成 `.` 并追加 `--legacy`。恢复上线时保持原部署路径。核对备份清单中的数据库和持久文件，备份时不要混用两个项目的目录。

```sh
python scripts/storage.py backup harness state ../harness-snapshot
python scripts/storage.py restore harness ../harness-snapshot ../harness-restore
```

## 配置生命周期

本服务启动时校验本地配置并绑定独立快照。修改配置后重启本服务。每次执行使用同一份模型和工具配置，QQ 身份与权限仍按轮复核。
