# HyperBot QQ · NoneBot2

本项目负责 QQ 消息、身份与权限复核、存储、调度、渲染和送达确认。只连接外部 Harness，不会启动模型服务。

若此目录只有项目清单和模板，请先在开发仓库根目录执行 `python scripts/export_project.py bot dist/bot`，进入导出的目录。独立源码包可直接解压使用。

## 安装

使用 Python 3.14 和 uv，在本项目根目录执行。

```sh
uv sync --locked --no-dev
uv run --locked --no-dev playwright install chromium --only-shell
cp .env.example .env
cp env.toml.example env.toml
cp acp.env.example acp.env
cp news.toml.example news.toml
```

在 `.env` 中配置 Milky、昵称和超级用户。按需填写 `env.toml` 中本地命令和媒体服务的凭据。持久化消息数据库、日报数据库与附件。

## 连接与启动

将 `ACP_HOST` 设为 Harness 地址。默认端点为 `wss://127.0.0.1:8765/acp`。所有部署均要求双向 TLS。在 `acp.env` 中填写 `ACP_TLS_CA`、`ACP_TLS_CERT`、`ACP_TLS_KEY` 三个本地路径。可额外设置两端一致的随机 `ACP_TOKEN`，至少 32 个符合 RFC 6750 Bearer 语法的字符。

采用专用 CA 签发的双向 TLS 证书，服务端证书需匹配连接地址。仅将本端私钥交给本服务。不要向公网开放 ACP。进程环境优先于 `acp.env`。

```sh
uv run --locked --no-dev nb run
```

配置令牌后，Bot 通过 WebSocket 握手的 `Authorization: Bearer` 请求头提交令牌。令牌不进入 ACP 消息。

QQ 业务使用 ACP v2 Preview 与 `hyperbot.qq/v3` 扩展，双方必须支持相同版本。升级时请同时更新 Bot 与 Harness，旧版 ACP v1 连接会被拒绝。项目独立启停。不要重放中断或结果未知的请求。

用 `docker build .` 可单独构建镜像。运行时通过环境变量设置连接参数，挂载本端配置文件到 `/app` 下的同名路径，并将本端可写的持久卷挂载到 `/app/cache`。容器内设置 `HOST=0.0.0.0`、`HYPERBOT_DB_DIR=/app/cache` 和 `HYPERBOT_NEWS_DB=/app/cache/news.db`。

## 存储与升级

新版模板将持久数据放在本项目的 `state/`。已有部署保留原配置，不要直接切换目录。未设置 `HYPERBOT_STATE_DIR` 时保持历史布局。容器挂载旧卷时显式设置 `HYPERBOT_STATE_DIR=/app/cache`。

停机后分别备份，恢复到不存在的新目录。自定义数据库路径、配置与证书请另行备份。旧布局将备份命令中的 `state` 改成 `.` 并追加 `--legacy`。恢复上线时保持原部署路径。核对备份清单中的数据库和持久文件，备份时不要混用两个项目的目录。

```sh
python scripts/storage.py backup bot state ../bot-snapshot
python scripts/storage.py restore bot ../bot-snapshot ../bot-restore
```

## 配置生命周期

本服务启动时校验本地配置并绑定独立快照。修改配置后重启本服务。Clockwork 从数据库恢复已有任务，修改已有任务目标请使用 `/task groups`。
