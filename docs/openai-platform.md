# OpenAI 媒体和平台接口

通过 `[providers.openai]` 配置官方 API 密钥。OpenAI 语音和平台操作使用官方端点。绘图另外支持已有的兼容网关。

## 主 Agent 的原生工具

将 `[models].advanced_model_provider` 指向使用 `api_mode = "responses"` 的官方 OpenAI profile。主 Agent 按 GPT 型号的能力绑定网页搜索、工具检索、图像生成和代码解释器。原生绘图与 `get_paint` 共用媒体权限和每用户请求额度。模型调用期间会预留一次绘图额度，普通文字回复会释放这次预留。关闭绘图使用 `[features].paint_enabled = false`，关闭代码解释器使用对应 provider 的 `native_code_interpreter = false`。

要让某个群或私聊检索知识库，在该 profile 中填写已建好的向量库 ID。例如下面的配置仅向群 123 开放群资料，向用户 456 的私聊开放个人资料。

```toml
[providers.openai.file_search_vector_stores]
group-123 = ["vs_example_group"]
dm-456 = ["vs_example_private"]
```

原生绘图结果通过 QQ 图片投递。代码解释器在最终答案中引用本轮容器文件时，机器人会下载附件，每轮最多 4 个、合计 20 MB。向量检索使用配置的知识库，群文件上传仍使用 HyperBot 的会话附件存储。[OpenAI 内置工具](https://developers.openai.com/api/docs/guides/tools) · [文件检索](https://developers.openai.com/api/docs/guides/tools-file-search) · [代码解释器](https://developers.openai.com/api/docs/guides/tools-code-interpreter)

## QQ 语音

在 `env.toml` 中按需开启转写或合成。

```toml
[speech_recognition]
enabled = true
backend = "openai"
credentials_profile = "openai"
model = "gpt-transcribe"

[speech_synthesis]
enabled = true
backend = "openai"
credentials_profile = "openai"
model = "gpt-realtime-2.1-mini"
voice_id = "marin"
```

QQ 语音的 WAV、Ogg 和 SILK 输入会在验证大小及音频时长后送往 Audio Transcriptions。合成走 Realtime WebSocket，等待完整音频，再转换为 QQ SILK。系统会在语音前发送「AI 合成语音」提示。省略 `backend` 时沿用 DeepSeek。OpenAI 后端默认使用上述模型和音色，也可显式配置旧版 `gpt-4o-mini-tts` 与 `alloy`，旧接口计划在 2027 年 1 月 6 日停用。

[OpenAI 文件转写](https://developers.openai.com/api/docs/guides/speech-to-text) · [OpenAI 语音合成](https://developers.openai.com/api/docs/guides/text-to-speech)

## QQ 绘图

将 `[models].paint_model` 设为 `gpt-image-2.6-flare` 或 `gpt-image-2.6-sunburst`，并将 `paint_model_provider` 指向官方 profile。用户可直接在聊天里要求指定格式或标注编辑，由 `get_paint` 传入 `options`。普通绘图和 `/paint` 默认发送 PNG。

| 选项 | 用法 |
| --- | --- |
| `output_format` | PNG、JPEG、WebP、GIF、SVG。SVG 只支持生成。GIF 通过 Milky 图片消息发送，私聊用 `send_private_message`，群聊用 `send_group_message`。SVG 以 QQ 文件发送。 |
| `complexity` | GPT-Image-2.6 可设为 `low`、`medium` 或 `high`，与 `paint_quality` 分开控制。 |
| `frame_count`、`frame_duration_ms` | GIF 帧数 2–16，单帧时长 20–2000 毫秒。 |
| `use_markup` | GPT-Image-2.5/2.6 编辑时，将最后一张参考图作为标注层。标注层应与第一张原图同尺寸，并包含透明区域。 |

[OpenAI 图像生成与编辑](https://developers.openai.com/api/docs/guides/image-generation)

独立绘图和视频客户端会关闭生成、编辑请求的 SDK 自动重试和 HTTP 重定向。请将兼容网关的 `base_url` 配置为最终地址。提交后遇到超时、断连或缺少结果时，服务端可能已经受理。`get_paint` 和 `get_video` 会停止本轮执行，避免模型再次提交。权限、限流和参数校验仍会返回具体提示。

主模型已预留原生绘图额度时，若整次 Responses 请求断连、超时或结果不明，也会阻止这次模型请求自动重发，并保留本次预留。服务端明确拒绝、限流或余额不足会释放预留，继续适用模型错误策略。未挂载绘图的请求沿用原有模型重试规则。

视频编辑仅在网关明确返回 404、405 或 501 时改用 `/videos` 提交。任务提交成功后，状态轮询和内容下载可按 SDK 默认策略重试，轮询仍受 `video_poll_timeout_seconds` 限制。

## 平台操作

在仓库根目录调用运维命令。若使用自定义官方 profile，在子命令前加 `--profile <名称>`。文本可用 `--text` 传入，结构化或含文件引用的 Responses 输入可用 `--json <路径>` 传入。成功结果输出到标准输出，可交给下游脚本处理。

```sh
uv run --locked python -m scripts.openai_platform --help
uv run --locked python -m scripts.openai_platform conversation-create
uv run --locked python -m scripts.openai_platform respond --model gpt-6.2-sol --conversation-id CONVERSATION_ID --text '概括当前对话'
uv run --locked python -m scripts.openai_platform background-start --model gpt-6.2-sol --completion-window 2h --json input.json
uv run --locked python -m scripts.openai_platform response-get RESPONSE_ID
uv run --locked python -m scripts.openai_platform batch-upload requests.jsonl
uv run --locked python -m scripts.openai_platform batch-create INPUT_FILE_ID --endpoint /v1/responses
uv run --locked python -m scripts.openai_platform batch-get BATCH_ID
uv run --locked python -m scripts.openai_platform batch-download OUTPUT_FILE_ID > results.jsonl
uv run --locked python -m scripts.openai_platform embed --text '用于检索的文字'
uv run --locked python -m scripts.openai_platform moderate --json moderation-input.json
```

命令还支持查看和删除会话、分页读取会话项，以及取消后台响应和批处理。批处理创建失败后可复用上传返回的文件 ID。后台响应凭响应 ID 查询，有时限的任务也可选择 `8h`；标准请求默认使用 `soonest`。Python 调用方可使用 `async with openai_platform(profile_name)`，通过返回的客户端执行同一组操作。

`respond` 和 `background-start` 支持 `--tools-json tools.json`，文件内容为 Responses API 的 `tools` 数组。例如 `[{"type":"shell","environment":{"type":"container_auto"}}]` 会启用 OpenAI 托管 Shell。Python 调用方可向这两个方法传入 `tools=[...]`。命令返回完整的 API 输出，使用 Computer Use、Apply Patch 或需审批的 MCP 时由调用方处理动作和后续响应。[托管 Shell](https://developers.openai.com/api/docs/guides/tools-shell)

平台命令仅发送显式提供的数据。使用云端会话时，OpenAI 会保留会话项。后台任务会为执行和结果查询临时保存数据。QQ 聊天记录继续由应用的 SQLite 会话管理。

[会话状态](https://developers.openai.com/api/docs/guides/conversation-state) · [后台模式](https://developers.openai.com/api/docs/guides/background) · [Batch](https://developers.openai.com/api/docs/guides/batch) · [Embeddings](https://developers.openai.com/api/docs/guides/embeddings) · [Moderation](https://developers.openai.com/api/docs/guides/moderation)
