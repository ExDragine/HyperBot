# SQLite 与本地文件

Bot 和 Harness 使用隔离的 SQLite 数据库和本地目录，跨进程通过 ACP 交换业务消息。

## 选择目录

从仓库根目录启动。Bot 在 `.env` 设置 `HYPERBOT_STATE_DIR=state/bot`，本地 Harness 由 `env.toml` 的 `[harness].state_dir` 指定，默认 `state/harness`。表中最后一列供旧布局迁移时核对。

| 数据 | 所有者 | 新版模板 | 历史布局 |
| --- | --- | --- | --- |
| 消息、索引、会话、平台事件、调度 | Bot | `state/bot/hyperbot.db` | `hyperbot.db` |
| 日报、投递状态 | Bot | `state/bot/news.db` | `news.db` |
| QQ 附件 | Bot | `state/bot/sandbox/memory/` | `cache/sandbox/memory/` |
| 额度和用量回执 | Harness | `state/harness/budget.db` | `cache/budget.db` |
| 私聊笔记、工作区、Harness 文件 | Harness | `state/harness/sandbox/` | `cache/sandbox/` |
| 群笔记、任务恢复数据 | Harness | `state/harness/hyperbot/groups/`、`state/harness/harness-tasks/` | `cache/hyperbot/groups/`、`cache/harness-tasks/` |

`HYPERBOT_DB_DIR`、`HYPERBOT_NEWS_DB`、`HARNESS_BUDGET_DB` 可分别指定已有消息库目录、日报库文件和额度库文件。消息库目录中只有 `frontier.db` 时继续使用它。Compose 持久化 `/app/state` 和 `/app/cache`。旧布局和容器中的 cache 目录含持久数据，不能整体清空。

**已有数据不要直接切换目录。** 改变路径会指向另一套数据。旧附件索引可能包含绝对路径，恢复时要还原原来的部署路径和目录结构。跨主机迁移前在副本上核对实际文件和索引。旧单进程部署另见[拆分迁移步骤](deployment.md)。

## 升级

1. 暂停接收请求，等待投递结算，停止两端，分别备份。保留原有配置和证书。
2. 在项目根目录运行 `uv sync --locked --no-dev`，本地仅启动 Bot，远端另行启动。
3. Bot 启动时在 SQLite 写事务中运行 Alembic。首个版本接管兼容的未标记表，后续版本新增附件清理队列和待确认记录。已有消息 ID、会话、任务、索引与附件路径不重写。迁移后再次核对消息、任务、事件收件箱和清理队列等表。已标记升级的库缺少必要表、列、主键或消息去重等唯一索引时，启动会终止，见[旧库说明](database-identity-migration.md)。回滚请使用升级前的完整备份。
4. 验证历史检索、附件、定时任务、续答和周额度。日报和额度库独立初始化，SDK 负责自己的任务记录格式。

## 备份与恢复

在项目根目录执行。将路径换成实际位置。先停止写入，跨文件一致性依赖停机。脚本仅需 Python 标准库。输出目录必须不存在，并且在源目录以外。

```sh
python scripts/storage.py backup bot state/bot ../bot-snapshot
python scripts/storage.py restore bot ../bot-snapshot ../bot-restore
python scripts/storage.py backup harness state/harness ../harness-snapshot
python scripts/storage.py restore harness ../harness-snapshot ../harness-restore
```

旧布局用 `python scripts/storage.py backup bot . ../bot-snapshot --legacy`，Harness 同理。恢复时自动读取布局。工具仅收集表中约定的数据库与持久目录。若新版目录中出现另一端的数据库、路径与布局选项不一致，或仅剩 SQLite 辅助文件而主库缺失，备份会报错。没有数据库文件的目录无法仅靠共享的目录名称识别角色，请核对备份清单。**自定义库名、外置数据库和独立挂载的文件必须另行备份**，不会从环境变量自动发现。不要把凭据放入工作区。配置、证书和密钥单独保管。备份含私人消息、附件和记忆，请限制访问。

数据库通过 SQLite 备份接口读取已提交的 WAL 数据。恢复前检查文件清单、SHA-256、数据库完整性和外键。仅从可信快照恢复。先检查恢复副本，再停机切换回原路径。脚本不会覆盖现有目录或自动修改运行配置。

## 事务与故障处理

- 消息、会话、事件、日报和额度通过 SQLAlchemy 异步连接和 aiosqlite 访问文件库。启动迁移、部分调度写入和文件事务仍使用同步接口。附件写入与清理在独立线程完成，测试用内存库复用原连接。
- 附件过期时，索引删除和 `attachment_gc` 入队一起提交。删除文件前再检查引用和路径，兼容同一文件的相对路径和绝对路径。删除失败保留待办，下次清理重试。只对受管的媒体目录执行删除。
- QQ 确认正文送达后，持久轮次先记录 `pending_confirmations`。同一 ACP 会话确认超时只重试一次相同回执。Harness 拒绝冲突回执，成功后 Bot 清除待办。断线后保留未决记录供核对，不跨连接重放工具或 QQ 发送。
- 在停机副本上查询 `SELECT trigger_id, created_at_ms, success FROM pending_confirmations ORDER BY created_at_ms`，按触发 ID 与 `qq_session_turns`、平台回执及任务记录核对。记录存在只说明确认流程未完成，不能据此判定 QQ 发送失败。平台发送与本地提交无法构成同一个事务，进程异常退出时仍可能出现 `unknown`。
