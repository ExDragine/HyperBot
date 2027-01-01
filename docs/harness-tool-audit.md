# Pydantic AI 工具迁移审查

基线为 `3873105`，对应 [Pydantic AI Slim 2.83.0](../uv.lock#L2490) 和 [Harness 0.83.0](../uv.lock#L2468)。清单保留基线待迁移的 126 个工具，链接指向当前实现。

**本轮已迁移 A 组 10 个领域查询和 B1 组 9 个 QQ 查询。** 加上原有 4 个和新增的 [Monty 计算工具](../tools/monty.py)，目前 131 个常规工具中有 24 个直接使用 SDK `Tool`，107 个沿用 `ToolSpec`。B2 和 B3 的 14 个资源与账号查询可继续评估，先核对其数据可见范围。

| 分组 | 数量 | 实施状态与后续条件 |
| --- | ---: | --- |
| [A 直接迁移](#a-直接迁移) | 10 | 已迁移 3 个本地资料查询、7 个网络查询，均不需要注入身份。 |
| [B 接入可信上下文](#b-接入可信上下文) | 23 | 已迁移 9 个会话或群资料查询，保留 3 个资源查询、11 个群聊禁用的账号或私聊查询。 |
| [C 先明确执行策略](#c-先明确执行策略) | 7 | 保留原声明。服务余额与手动 OCR 已收紧权限，其余涉及随机结果、附件恢复或正文落盘。 |
| [D 保留工件回执](#d-保留工件回执) | 28 | 22 个领域工具、1 个任务快照、2 个浏览器工具、3 个生成工具。媒体已统一返回中性工件，继续保留本地可信回执。 |
| [E 保留执行审查](#e-保留执行审查) | 58 | 56 个平台写操作和 2 个敏感读取。包括 5 个先生成工件、轮末才投递的发送工具。 |
| 合计 | **126** | 按建议互斥分组，每个函数只列一次。 |

## 审查口径

- 从[工具发现逻辑](../tools/__init__.py#L59)出发，逐项比对函数签名、返回分支、服务调用、[Provider 注册](../core/providers/deepseek/tools/__init__.py#L9)与技能的 `metadata.include_tools`。基线中 35 个源文件有 126 个 `@tool` 异步函数。主工具 90 个（含 Provider 2 个），领域技能 34 个，受限浏览器工具 2 个。实际每轮公开的是其中的子集。
- 已直接声明为 [`LocalQuery`](../core/capabilities/tool_registry.py#L94) 的 [`comet_information`、`comet_list`](../skills/astronomy/tools/comet.py#L42)、[`get_available_china_radar_areas`](../skills/weather-hazards/tools/radar.py#L34) 和 [`get_weekly_quota`](../tools/adapter.py#L55) 不计入 126 个。MCP、Harness 内置工具、运行时附加的 `skip_reply` 和供应商托管工具也不计入。
- 这 126 个工具中有 93 个返回文本，33 个返回 `ToolResult`（D 组 28 个和 E 组 5 个）。基线中 40 个符合只读分类。目前手动 OCR 已移出，[只读规则](../tools/__init__.py#L198)覆盖其中 39 个。是否公开、允许执行和重试仍由当轮权限与预算决定。
- 下表第二列列出当前函数对模型公开的业务参数，省略默认值和类型。每个工具名均链接到对应实现。文中的“群聊禁用”只描述 QQ 前台过滤规则，不代表其他入口自动获权。

### 两种原生能力

[函数工具](https://pydantic.dev/docs/ai/tools-toolsets/tools/)由应用执行。现有 [`bind_local_tool`](../core/runtime/pydantic_tools.py#L161) 已将 `ToolSpec` 转为 SDK `Tool`，由 [`FunctionToolset`](https://pydantic.dev/docs/ai/tools-toolsets/toolsets/) 校验与调用。此处的迁移收益是去掉签名反射、动态参数注入和逐轮包装。业务函数、权限与投递逻辑仍由 HyperBot 持有。

[供应商原生工具](https://pydantic.dev/docs/ai/tools-toolsets/native-tools/)由模型供应商提供。按当前的[托管映射](../core/runtime/pydantic_messages.py#L96)，以下 3 个本地工具有明显功能重叠，均应保留原有入口。

| 本地入口 | SDK 能力 | 保留本地实现的原因 |
| --- | --- | --- |
| `deepseek_web_search` | `WebSearchTool` | [DeepSeek 路由](../core/providers/deepseek/agent_web.py#L100)在托管搜索生效时去掉同名本地定义。降级后仍需要独立搜索、来源和停止信号。 |
| `deepseek_web_fetch` | `WebFetchTool` | 托管读取名为 `deepseek_read_url`。本地抓取另有结构化正文、截断、文件路径和无正文错误语义。 |
| `get_paint` | `ImageGenerationTool` | [托管绘图](../core/providers/openai/hosted_tools.py#L73)受模型和路由限制。本地入口还处理编辑原图、独立绘图配置与 QQ 工件，两条路径共用权限和限流。 |

QQ 聊天记录使用本地数据库或 Milky，不能交给供应商的向量库文件检索。截图与录屏还要求明确意图和实际媒体，网页正文抓取无法提供这些回执。

## A 直接迁移

这 10 个工具均已按[彗星工具](../skills/astronomy/tools/comet.py#L42)的方式注册。保留普通异步函数，移除该函数的 `@tool`，在模块内仅创建一个 `LocalQuery(函数)`。扫描器遍历模块中的所有值，同名注册会触发冲突。技能名称、原有说明和加载顺序不变。

### A1 本地资料查询（3）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`list_iching_hexagrams`](../skills/divination/tools/iching.py#L167) | `filter_type` | 读本地卦象索引。保留默认 `all`、纯卦 `eight` 和五行 `element` 三条路径，其他字符串沿用全量列表。 |
| [`get_hexagram_detail`](../skills/divination/tools/iching.py#L210) | `hexagram_name` | 按卦名或序号字符串查本地详情。区分索引不可用、查无此卦和详情加载失败。 |
| [`list_tarot_spreads`](../skills/divination/tools/tarot.py#L278) | 无 | 读牌阵定义，列出名称与牌数。此入口没有抽牌行为，数据缺失仍返回 `ToolFailure`。 |

### A2 外部数据查询（7）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`mars_weather`](../skills/space-weather/tools/mars_weather.py#L7) | 无 | 只读 NASA 天气响应的 `descriptions`。保留 HTTP 状态检查和带异常原因的失败回执。 |
| [`get_china_earthquake`](../skills/weather-hazards/tools/earthquake.py#L12) | 无 | 按北京时间向前查 30 天，震级参数 3 到 10，最多取 7 条。空结果和异常响应分别处理。 |
| [`get_usgs_significant_earthquakes`](../skills/weather-hazards/tools/earthquake.py#L62) | 无 | 读取过去一个月的重大地震，按时间倒序、转北京时间。保留缺字段的降级文本。 |
| [`get_launches`](../skills/astronomy/tools/rocket.py#L10) | `days` | 默认 7 天。按 UTC 范围请求，按北京时间显示。非 200 状态通过 `ToolHTTPError` 交给现有退避逻辑。 |
| [`solar_flare`](../skills/space-weather/tools/space_weather.py#L12) | 无 | 只输出 X 级耀斑。说明写近 7 天，代码把起点设在 3 天前。先对齐口径，迁移时避免顺带改变日期范围。 |
| [`realtime_solarwind`](../skills/space-weather/tools/space_weather.py#L42) | 无 | 一次调用依次请求磁场、等离子体和行星 K 指数。末次请求失败时，整函数重试会重读前两项。 |
| [`soho_realtime_solarwind`](../skills/space-weather/tools/space_weather.py#L77) | 无 | 读取文本末行并按年积日解析时间。末尾空行会使字段不足，需覆盖空行和缺列，异常保持脱敏。 |

后 4 个函数已补 `-> str`，失败时保留 [`ToolFailure`](../core/capabilities/tool_registry.py#L67) 及其异常原因。3 个太阳活动查询直接解析响应，状态码检查和解析容错可独立评估。

## B 接入可信上下文

这 23 个函数都使用 [`input_error_text`](../core/application/qq/milky_tools.py#L89) 将确定的输入错误转换为失败回执。B1 已按[周额度查询](../tools/adapter.py#L46)的方式接入 SDK。`LocalQuery.with_context` 复用原函数名称和说明，SDK 直接从入口签名读取业务参数。首参 `RunContext[AgentContext]` 由 SDK 提供，身份从 `ctx.deps` 读取。业务函数仍能独立调用。以[群资料查询](../tools/milky_system.py#L98)为例。

```python
@LocalQuery.with_context(get_group_info)
async def _get_group_info(ctx: RunContext[AgentContext], group_id: int | None = None, no_cache: bool = False) -> str:
    return await get_group_info(group_id=group_id, no_cache=no_cache, context=ctx.deps)
```

迁移后仍按[平台能力](../tools/__init__.py#L151)和[当轮工具快照](../core/runtime/cognitive.py#L213)筛选。群聊先执行[会话过滤](../core/application/qq/group_turn.py#L78)，再对[校验后的参数](../core/runtime/pydantic_runtime.py#L373)检查群号、会话目标和场景。函数内部有明确群号时，`require_group_id` 只做解析，不能单独承担这层检查。

### B1 已迁移的会话与群资料（9）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`get_recent_conversation`](../tools/memory.py#L145) | `limit`、`content_max_chars` | 从绑定的机器人和会话查库，最多 100 条。保留正文截断和附件编号，模型不能传入查询主体。 |
| [`search_messages`](../tools/memory.py#L193) | `query`、`target_user_id`、`target_user_name`、`message_id`、`start_date`、`end_date`、`role`、`sort`、`limit`、`offset`、`content_max_chars` | 保留机器人与会话范围、日期边界、FTS 排序和分页上限。目标用户是筛选条件，不授予跨会话检索权。 |
| [`get_history_messages`](../tools/memory.py#L299) | `start_message_seq`、`limit` | 由当前会话推导 `friend` 或 `group` 和目标，平台查询最多 30 条。保留群撤回过滤和下一页序号。 |
| [`get_group_info`](../tools/milky_system.py#L82) | `group_id`、`no_cache` | 群号可缺省。保留当前群回填与 `no_cache` 透传，群聊拒绝指定其他群。 |
| [`get_group_member_list`](../tools/milky_system.py#L103) | `group_id`、`no_cache` | 保留群范围和刷新开关。继续按现有字段投影成员列表，避免把原始平台对象传给模型。 |
| [`get_group_member_info`](../tools/milky_system.py#L126) | `user_id`、`group_id`、`no_cache` | 保留必填成员号及群号检查。查询结果供展示，管理操作仍需另行实时复核请求者身份。 |
| [`get_group_announcements`](../tools/milky_group.py#L304) | `group_id` | 保留群号解析和公告格式化。无原生工具检索时，继续按 `qq-group` 技能开放。 |
| [`get_group_essence_messages`](../tools/milky_group.py#L365) | `page_index`、`page_size`、`group_id` | 保留从 0 开始的页码、负页码拒绝和每页 1 至 100 条限制，沿用 `qq-group` 加载时机。 |
| [`get_group_files`](../tools/milky_file.py#L160) | `parent_folder_id`、`group_id` | 保留父目录参数、群范围和文件列表格式。目录查询不附带上传、移动或下载权限。 |

### B2 文件链接与转发内容（3）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`get_group_file_download_url`](../tools/milky_file.py#L145) | `file_id`、`group_id` | 以群号和文件 ID 请求临时链接，群聊仍需比对当前群。保留字符串回执，避免新增链接日志。 |
| [`get_resource_temp_url`](../tools/milky_message.py#L196) | `resource_id` | 仅向绑定的机器人传入资源 ID。函数没有独立的会话归属校验，迁移前确认资源来源和临时链接暴露范围。 |
| [`get_forwarded_messages`](../tools/milky_message.py#L206) | `forward_id` | 按合并转发 ID 读取并格式化。函数未将 ID 与当前会话重新比对，需核对来源、撤回和内容范围。 |

### B3 群聊禁用的账号与私聊查询（11）

[群聊过滤规则](../core/application/qq/group_turn.py#L17)按账号名单以及名称中的 `private`、`friend` 排除这些工具，即使点名也不开放。保留模型工具名，避免改名使过滤失效。现有私聊可见性也不能当作账号所有者授权。

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`get_private_file_download_url`](../tools/milky_file.py#L105) | `file_id`、`file_hash`、`user_id`、`is_self_send` | 保留文件 ID、哈希、好友号回填和 `is_self_send` 方向。响应含临时下载链接。 |
| [`get_friend_requests`](../tools/milky_friend.py#L53) | `limit`、`is_filtered` | 按数量和过滤标志读取好友申请。结果含申请信息，审批操作继续独立审查。 |
| [`get_group_notifications`](../tools/milky_group.py#L486) | `start_notification_seq`、`is_filtered`、`limit` | 按序号和过滤标志翻页，保留下一页序号。通知可能涉及其他群。 |
| [`get_login_info`](../tools/milky_system.py#L19) | 无 | 展示当前机器人 UIN 和昵称，沿用会话绑定账号及字段白名单。 |
| [`get_impl_info`](../tools/milky_system.py#L27) | 无 | 读取绑定机器人的实现和版本信息。保留输出字段范围，避免扩大环境信息披露。 |
| [`get_user_profile`](../tools/milky_system.py#L38) | `user_id` | 按显式用户号查资料。仅保留已有的资料字段和调用范围。 |
| [`get_friend_list`](../tools/milky_system.py#L49) | `no_cache` | 保留 `no_cache` 与现有好友、备注等字段。涉及整份通讯录，保持群聊不可见。 |
| [`get_friend_info`](../tools/milky_system.py#L60) | `user_id`、`no_cache` | 指定好友号及可选刷新开关，不能用好友号替代操作者身份。 |
| [`get_group_list`](../tools/milky_system.py#L72) | `no_cache` | 列出当前机器人加入的群，包含其他群和备注。保留账号隔离及刷新开关。 |
| [`get_peer_pins`](../tools/milky_system.py#L152) | 无 | 分别格式化好友和群的置顶会话。禁止与修改置顶的工具共享权限。 |
| [`get_custom_face_url_list`](../tools/milky_system.py#L215) | 无 | 保留表情 URL 列表和空结果文本。链接只在原有会话范围返回。 |

## C 先明确执行策略

这 7 个工具的返回值可以走文本通道。当前 6 个仍按只读查询处理，手动 OCR 已禁用自动传输重试。是否允许未点名调用和重复执行须逐项判断。

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`iching_divination`](../skills/divination/tools/iching.py#L34) | `method`、`question`、`year`、`month`、`day`、`hour`、`num1`、`num2` | 投币使用随机数，时间法可取当前时间，数字法缺参时也会随机补值。可沿用文本声明，但先约定同一请求的结果复用方式。 |
| [`tarot_reading`](../skills/divination/tools/tarot.py#L178) | `spread_type`、`question`、`card_count` | 抽取牌面和正逆位都含随机性。不能把读牌阵的策略照搬到抽牌，需区分用户要求重抽与系统恢复。 |
| [`get_message`](../tools/milky_message.py#L123) | `message_scene`、`message_seq`、`peer_id`、`include_attachments`、`attachment_index` | 默认查询文本，`include_attachments=true` 可下载并保存附件。保留会话、撤回、附件索引和挂载检查，按分支处理重试。 |
| [`deepseek_web_search`](../tools/deepseek_search.py#L20) | `query`、`count`、`need_content`、`ori_question` | 摘要查询可优先拆出。`need_content=true` 可能写入长正文，保留 `Annotated` 约束、原始排名、`stop_search` 及托管调用的重试分工。 |
| [`deepseek_web_fetch`](../tools/deepseek_search.py#L51) | `url` | 正文超过预览预算时写入 `web-search/`。先明确群聊和定时任务可否暂存，保留 URL 校验、截断及保存失败标记。 |
| [`get_deepseek_api_balance`](../core/providers/deepseek/tools/balance.py#L32) | 无 | 查询服务账号余额。已限制为绑定机器人账号的超级用户 QQ 前台私聊。声明中注入 `context`，模型无可填参数。 |
| [`deepseek_ocr`](../core/providers/deepseek/tools/ocr.py#L21) | `file_path`、`purpose` | 仅绑定的前台私聊和点名群聊可以上传。运行时注入 `context` 和 `workspace`，先查两处文件权限，保留 `purpose` 校验。 |

### 已修复的服务权限与剩余边界

1. **余额与文件外发。** [两个 Provider 工具](../core/providers/deepseek/tools/__init__.py#L14)在[当轮筛选](../core/runtime/entry_policy.py#L68)与实际执行前复用[身份检查](../core/application/qq/qq_turn.py#L27)。未点名群聊、定时任务和无绑定请求均无法使用。余额另需私聊和超级用户身份。
2. **文件读取边界。** [手动 OCR](../core/providers/deepseek/tools/ocr.py#L21)先核实会话挂载，再通过本轮 SDK [Workspace](https://pydantic.dev/docs/ai/api/pydantic-ai/workspaces/) 读取文件。群附件中的旧 `SOUL.md`、技能目录和已屏蔽的撤回路径不可上传。自动附件解析配置不变。
3. **只读工作区与业务写入。** [网页结果截断](../core/providers/deepseek/web.py#L187)时直接写入工作区，独立于 Harness 的 `FileSystem(read_only=True)`。[历史附件恢复](../core/adapters/milky/historical_attachments.py#L88)也可能暂存文件并更新索引。建议把临时缓存的写权限、生命周期与重试单独定义。定时任务有联网权限，但未必有读取 `content_path` 的文件工具。
4. **同一请求重做可能得到其他结果。** [周易起卦](../skills/divination/tools/_iching_reader.py#L100)和[塔罗抽牌](../skills/divination/tools/tarot.py#L75)依赖随机性或时钟。当前重试器只对符合条件的瞬时失败重试，未发现必然重抽。若需要恢复，应优先消费已完成的结果。

## D 保留工件回执

这 28 个工具和 E1 中的 5 个待发送工具均返回 [`ToolResult`](../core/capabilities/tool_registry.py#L87)。即使某个分支只返回文字，成功时仍可能附带媒体或任务快照。[`LocalQuery` 的执行分支](../core/runtime/pydantic_tools.py#L101)要求返回字符串，直接套用会报错。改用普通 SDK `Tool` 也会绕过当前本地回执及异常处理。

**表中 † 标出已消除隐式只读授权的 9 个工具。** 原来 `space_weather` 的 7 个工具、`radar` 的 1 个工具和任务快照依赖返回类型检查才能排除。现在[领域查询名单](../tools/__init__.py#L31)逐项限定技能、模块和函数，[任务快照](../core/capabilities/tool_registry.py#L32)单独登记。即使改成文本声明，这 9 个也不会自动获得只读调用权限。`LocalQuery` 在注册时还会拒绝返回 schema 不为字符串的函数。

### D1 只构造图片链接（8）

媒体工具已通过 [media_artifact](../core/runtime/artifacts.py) 构造中性工件，由 [QQ 投递端](../core/adapters/milky/bindings/qq.py) 转换成平台消息。若继续迁移原生工具声明，这组适合先行。建议先用单图的 `aurora_live`，再用多图的 `geospace` 检查顺序。URL 工件在交给投递端前并未确认可下载。

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`aurora_live`](../skills/space-weather/tools/aurora.py#L11) | 无 | 固定极光图 URL。用作单图试点，保留失败分支并以 QQ 回执判断是否送达。 |
| [`geospace`](../skills/space-weather/tools/space_weather.py#L124) † | 无 | 按速度、密度、压力顺序生成 3 张图，核对多图顺序及每张只投递一次。 |
| [`solar_image`](../skills/space-weather/tools/space_weather.py#L159) † | `imageType` | 产品代码映射到图像 URL。保留参数名 `imageType` 及未知产品的失败提示。当前缺类型注解。 |
| [`goes_suvi`](../skills/space-weather/tools/space_weather.py#L213) † | `type` | `094` 与兼容参数 `94` 统一使用 [NOAA 的 `094` 目录](https://services.swpc.noaa.gov/products/animations/)。不传参数默认 `304`，拒绝显式空值和无效波段。 |
| [`planets_weather`](../skills/space-weather/tools/space_weather.py#L297) † | `planet` | 静态行星数据配图片链接。未命中时只有文本。参数 `planet` 缺类型注解。 |
| [`get_fy4b_satellite_image`](../skills/weather-hazards/tools/satellite.py#L24) | `product` | 按 `china` 或 `sandwich` 映射到图像 URL，保留 `Literal` 枚举及图像说明。 |
| [`get_himawari_satellite_image`](../skills/weather-hazards/tools/satellite.py#L138) | 无 | 固定可见光合成图 URL。只生成待发送图片，构造成功和下载、投递成功分别记录。 |
| [`get_wind_map`](../skills/weather-hazards/tools/wind_map.py#L6) | `name` | 保留风切图、涡旋图的中英文别名及 GIF 链接，非法名称走失败回执。 |

### D2 需要取数或渲染的领域工具（14）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`station_location`](../skills/astronomy/tools/heavens_above.py#L7) | `name` | 按站名查表再下载图片。`name` 缺类型注解，未知站名会触发键错误，应与空响应分别处理。 |
| [`ens_normal`](../skills/ens-weather/tools/ens_normal.py#L365) | `scenario`、`location`、`queries`、`no_video`、`time`、`lon`、`lat`、`zoom` | 单地点或批量查询可返回文字、截图、视频。保留批量输入校验、部分成功、媒体顺序与 `no_video` 语义。 |
| [`ens_professional`](../skills/ens-weather/tools/ens_professional.py#L270) | `p1`、`p2`、`p3`、`p4`、`p5`、`p6`、`p7`、`p8`、`p9`、`p10`、`bio_annot` | 原消息 `vep` 前缀在发现与执行时双重检查。保留参数位置、缓存命中和图像或视频分支。 |
| [`get_nrc_eggs_details`](../skills/nrc-game/tools/NRCeggs_details.py#L163) | `zj`、`zl` | 按直径和重量检索。区分无匹配、数据失败及渲染失败后仅返回文本。 |
| [`get_nrc_eggs_groups`](../skills/nrc-game/tools/NRCeggs_groups.py#L226) | `action`、`name1`、`name2` | 比较两只精灵或查找匹配对象。保留第二名称条件、图片生成和纯文本回退。 |
| [`get_nrc_event_calendar`](../skills/nrc-game/tools/NRCevent_calendar.py#L22) | 无 | 浏览器导航后下载日历图片。保留页面关闭、结构变化及缺图时的失败处理。 |
| [`get_nrc_merchant_current`](../skills/nrc-game/tools/NRCmerchant_current.py#L219) | 无 | 多来源回退后渲染商品列表。区分无数据与渲染失败，后者仍可发送摘要。 |
| [`noaa_enlil_predict`](../skills/space-weather/tools/space_weather.py#L141) † | 无 | 解析远端目录再按 UTC 拼接图片 URL。目录过短或结构变化需安全失败，不能拼出无效回执。 |
| [`sunspot`](../skills/space-weather/tools/space_weather.py#L231) † | `source` | SOHO、SDO 直接取图，ASO-S 先 POST 查询再下载。保留来源枚举，单独评估各分支重试。 |
| [`swpc_page`](../skills/space-weather/tools/space_weather.py#L265) † | 无 | 启动浏览器并截取区域。需要处理导航、等待、元素缺失和资源释放，不纳入普通 HTTP 查询重试。 |
| [`get_static_china_radar`](../skills/weather-hazards/tools/radar.py#L38) † | `area` | 按地区找雷达图。区分无图、服务失败和成功链接，不能与已迁移的地区列表共用返回类型。 |
| [`get_fy4b_cloud_map`](../skills/weather-hazards/tools/satellite.py#L46) | `area`、`t` | 按区域和时段下载视频字节，保留空内容拒绝、时间参数和视频类型。 |
| [`get_fy4b_geos_cloud_map`](../skills/weather-hazards/tools/satellite.py#L105) | `fn`、`t` | 按全地球产品和时段下载视频。保留非法产品、空视频和网络异常的不同提示。 |
| [`get_typhoon_info`](../skills/weather-hazards/tools/typhoon.py#L414) | `typhoon_name`、`overlay` | 名称筛选与雷达或云图叠加后可能返回多图。保留无活动台风、无匹配和渲染失败分支。 |

### D3 特殊回执、浏览器与生成服务（6）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`list_my_scheduled_tasks`](../tools/scheduled_task.py#L150) † | `include_archived` | 按发言者查本人任务，返回正文及 `tasks` 快照。空列表也有快照，保留归档过滤、卡片绑定和纯文本回退。 |
| [`webpage_screenshot`](../tools/webpage_screenshot.py#L19) | `url`、`width`、`height`、`full_page`、`selector`、`wait_until`、`timeout`、`ready_timeout` | 受截图意图门控。视觉模型可收到图文内容，QQ 另有一份待投递图片。保留选择器与超时设置。 |
| [`webpage_recording`](../tools/webpage_recording.py#L16) | `url`、`duration`、`width`、`height`、`wait_until`、`timeout`、`ready_timeout` | 受录屏意图门控。正常返回视频，页面加载超时可回退到当前截图，避免自动重复录制。 |
| [`get_paint`](../tools/paint.py#L22) | `prompt`、`mode`、`options` | 同时依赖身份与当轮图片，保留媒体权限、用户限流、编辑原图和参数检查。提交后结果不明须停止。 |
| [`get_video`](../tools/video.py#L36) | `prompt`、`input_type` | 同时依赖身份与当轮图像或视频，保留输入类型、用户限流、权限及二进制或 URL 回执，防止重复提交。 |
| [`get_speech`](../tools/speech.py#L21) | `text` | 按身份检查权限和限流。保留 SILK 音频、OpenAI 分支的 AI 合成标签，以及合成失败时的文字回退提示。 |

[任务卡片](../core/infrastructure/rendering/task_list_reply.py#L46)只消费本轮成功查询的快照。[浏览器意图判断](../core/runtime/cognitive.py#L359)在创建当轮工具集前完成。绘图和视频还依赖 `turn.state` 中的媒体，不应把可变状态或模型可控字段当作授权身份。

### 工件如何继续迁移

1. 继续让 SDK 生成函数 schema。为宿主明确注册的工件工具增加与 `LocalQuery` 平级的原生声明。在 [`LocalFunctionToolset.call_tool`](../core/runtime/pydantic_tools.py#L125) 中让它复用 `_run_local(..., text_only=False)`。同步更新[群聊本地参数判定](../core/runtime/entry_policy.py#L92)，沿用验证后的参数。工件能力不会自动授予只读权限。
2. 仍由宿主把 `ToolResult` 转成 [`ToolReturn`](https://pydantic.dev/docs/ai/tools-toolsets/tools-advanced/) 的模型内容和 `metadata=LocalResult(...)`，只封装一次。[`_feedback`](../core/runtime/pydantic_messages.py#L125)校验本地回执类型，[步骤持久化](../core/runtime/qq_tasks.py#L41)移除投递元数据。普通字典、MCP 返回值、相似名称或自报标签均不能触发发送。
3. 可在任务快照上评估 [`ToolKind` 与类型化元数据](https://pydantic.dev/docs/ai/tools-toolsets/tools-advanced/#typed-tool-parts)，用于校验数据结构。类型校验无法证明数据来自本地可信工具，不能据此放宽投递来源检查。

## E 保留执行审查

[`REVIEWED_TOOLS`](../core/capabilities/tool_registry.py#L50)的 58 项都不适用 `LocalQuery`。当前[群聊与受限定时入口](../core/runtime/entry_policy.py#L68)会剔除这些工具。[前台私聊](../core/runtime/entry_policy.py#L185)对当轮实际注册的项目启用 [`ToolCallJudge` 和 `Permissions`](../core/runtime/harness_controls.py#L224)，判定不确定时拦截，判定器无法构建时拒绝对应操作。工具内部仍需验证账号、管理员、所有者或任务归属。

有些群管理函数还要求请求者具有当前群身份。普通私聊缺少这份群上下文。以下清单记录函数的行为与检查条件，不表示当前聊天入口都可执行。将来若改为直接声明 SDK `Tool`，应延续判定、确定失败与执行结果不明的区分，不能因改名、超时或恢复而自动重做操作。

### E1 发送、撤回和已读（15）

前 5 个工具返回待投递的工件，后 10 个直接调用平台。前者的工具成功表示工件已创建，最终仍以平台确认送达为准。

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`send_image`](../tools/adapter.py#L61) | `source` | 构造待投递图片。校验 URL、虚拟挂载与禁用路径，保留失败时无工件的语义。 |
| [`send_audio`](../tools/adapter.py#L76) | `source` | 构造待投递音频。保持音频与语音入口差异，禁止从模型传入本机任意路径。 |
| [`send_voice`](../tools/adapter.py#L89) | `source` | 构造待投递语音。媒体规范化会把 `voice` 归为 `audio`，需核对最终 QQ 消息形态。 |
| [`send_video`](../tools/adapter.py#L102) | `source` | 构造待投递视频。保留来源限制和轮末串行投递，避免重复发送生成工具的工件。 |
| [`send_emoji`](../tools/adapter.py#L117) | `emoji_id` | 非空表情 ID 由可信 `AgentArtifact` 保留，在 QQ 适配端构造表情消息，按原有顺序投递。 |
| [`send_file`](../tools/adapter.py#L140) | `path_or_url`、`name` | 直接上传到当前私聊或群聊，保留文件名清理、虚拟路径限制和平台文件 ID。上传结果不明不能重试。 |
| [`send_at`](../tools/adapter.py#L196) | `user_id`、`group_id` | 立即向指定群提及成员。检查目标群与成员，保留平台消息序号。 |
| [`send_at_all`](../tools/adapter.py#L214) | `group_id` | 全员提及，执行前实时复核请求者的本群管理权限。禁止自动重发。 |
| [`send_text_with_at`](../tools/adapter.py#L232) | `user_id`、`text`、`group_id` | 提及和正文组成一次平台发送。保留成员、群号和同一条消息的回执。 |
| [`send_plain_text`](../tools/milky_message.py#L55) | `text`、`file_title` | 目标由会话决定。校验空白和目标 ID，超过 1000 字符转 TXT 上传，避免最终答复重复投递。 |
| [`send_private_message`](../tools/milky_message.py#L85) | `message_text`、`user_id`、`file_title` | 指定好友或回填用户号。短文发消息，长文上传文件，分别记录消息序号或文件 ID。 |
| [`send_group_message`](../tools/milky_message.py#L104) | `message_text`、`group_id`、`file_title` | 指定或回填群号。保留即时发送与长文上传分支，避免与最终群回复重复。 |
| [`recall_private_message`](../tools/milky_message.py#L217) | `message_seq`、`user_id` | 指定私聊和消息序号发起撤回。结果不明时先查平台状态。 |
| [`recall_group_message`](../tools/milky_message.py#L234) | `message_seq`、`group_id` | 指定群和消息序号发起撤回。保留目标校验及平台权限错误处理。 |
| [`mark_message_as_read`](../tools/milky_message.py#L251) | `message_scene`、`message_seq`、`peer_id` | 根据场景、会话和消息序号推进已读位置。会改变平台状态。 |

**表情投递已接通。** [`send_emoji`](../tools/adapter.py#L117) 在本地成功回执中放入专用的表情 ID。[转换器](../core/runtime/artifacts.py#L103)只认可类型化工件，[QQ 发送端](../core/adapters/milky/bindings/qq.py#L563)创建 `UniMessage.emoji`。普通字典、模型内容块和 MCP 回执不能创建待发表情。见[混合媒体与伪造回执用例](../test/integration/media_tool_chain_runtime_test.py#L145)。

### E2 文件和目录写入（9）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`upload_private_file`](../tools/milky_file.py#L54) | `file_uri`、`file_name`、`user_id` | 解析来源、文件名和接收者后上传，保留绑定账号和返回文件 ID。 |
| [`upload_group_file`](../tools/milky_file.py#L76) | `file_uri`、`file_name`、`parent_folder_id`、`group_id` | 按群号及可选父目录上传。当前经群号解析，不能假定已经过下列管理操作的实时复核。 |
| [`persist_group_file`](../tools/milky_file.py#L127) | `file_id`、`group_id` | 实时复核后将群文件转存为永久文件。保留文件 ID 与持久化结果。 |
| [`move_group_file`](../tools/milky_file.py#L184) | `file_id`、`parent_folder_id`、`target_folder_id`、`group_id` | 复核群管理员及源目录、目标目录参数。结果不明时先确认现有位置。 |
| [`rename_group_file`](../tools/milky_file.py#L210) | `file_id`、`new_file_name`、`parent_folder_id`、`group_id` | 复核群管理员，按文件 ID、父目录和新名称修改，保留平台拒绝提示。 |
| [`delete_group_file`](../tools/milky_file.py#L236) | `file_id`、`group_id` | 复核群管理员后删除指定文件。不可根据超时推断未删除。 |
| [`create_group_folder`](../tools/milky_file.py#L253) | `folder_name`、`group_id` | 复核群管理员后建目录，保留新目录 ID，防止重复创建。 |
| [`rename_group_folder`](../tools/milky_file.py#L270) | `folder_id`、`new_folder_name`、`group_id` | 复核群管理员，使用目录 ID 和新名称，保留目标范围。 |
| [`delete_group_folder`](../tools/milky_file.py#L293) | `folder_id`、`group_id` | 复核群管理员后删除指定目录。失败不明时禁止再次删除。 |

### E3 好友、账号操作与敏感读取（11）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`send_friend_nudge`](../tools/milky_friend.py#L9) | `user_id`、`is_self` | 按好友号和 `is_self` 发起一次戳一戳。重复调用会产生额外通知。 |
| [`send_profile_like`](../tools/milky_friend.py#L26) | `user_id`、`count` | 按好友号和次数执行点赞，重复发送可能增加次数。 |
| [`delete_friend`](../tools/milky_friend.py#L39) | `user_id` | 超级用户校验后删除指定好友。需保留真实身份检查和拒绝分支。 |
| [`accept_friend_request`](../tools/milky_friend.py#L70) | `initiator_uid`、`is_filtered` | 超级用户按发起者 UID 和过滤标志同意申请。不得与独立事件收件箱重复执行。 |
| [`reject_friend_request`](../tools/milky_friend.py#L85) | `initiator_uid`、`is_filtered`、`reason` | 超级用户按 UID、过滤标志和理由拒绝申请。结果未知时先核对申请状态。 |
| [`set_peer_pin`](../tools/milky_system.py#L162) | `message_scene`、`peer_id`、`is_pinned` | 超级用户限定。保留会话类型、会话 ID 及置顶或取消置顶的方向。 |
| [`set_avatar`](../tools/milky_system.py#L177) | `image_uri` | 超级用户限定。保留图片来源解析、挂载和禁用路径检查，以及更换账号头像的写入边界。 |
| [`set_nickname`](../tools/milky_system.py#L191) | `new_nickname` | 超级用户限定。操作绑定的机器人账号，不能从模型参数选择操作者。 |
| [`set_bio`](../tools/milky_system.py#L203) | `new_bio` | 超级用户限定。实际修改机器人个性签名，需保留审核和平台返回值。 |
| [`get_cookies`](../tools/milky_system.py#L225) | `domain` | 敏感读取。超级用户校验后按域获取凭据，禁止扩大可见范围或让返回值进入新增日志。 |
| [`get_csrf_token`](../tools/milky_system.py#L236) | 无 | 敏感读取。超级用户校验后读取令牌，不进普通查询、自动重试或额外记录路径。 |

### E4 群管理与互动（18）

下表的“实时复核”指 [`require_admin_group`](../tools/milky_group.py#L33) 比对上下文群号和角色，再绕过缓存查询请求者当前角色。群消息回应和戳一戳按普通互动处理，入群邀请按超级用户身份处理。

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`set_group_name`](../tools/milky_group.py#L136) | `new_group_name`、`group_id` | 实时复核后修改指定群名，群号必须与可信上下文一致。 |
| [`set_group_avatar`](../tools/milky_group.py#L154) | `image_uri`、`group_id` | 实时复核后解析图片来源并更换群头像，保留虚拟路径限制。 |
| [`set_group_member_card`](../tools/milky_group.py#L172) | `user_id`、`card`、`group_id` | 实时复核后按成员号改群名片，保留空值等原有参数语义。 |
| [`set_group_member_special_title`](../tools/milky_group.py#L192) | `user_id`、`special_title`、`group_id` | 实时复核后设置指定成员的专属头衔，平台最终裁定是否允许。 |
| [`set_group_member_admin`](../tools/milky_group.py#L216) | `user_id`、`is_set`、`group_id` | 实时复核后授予或撤销成员管理权限，保留 `is_set` 方向和目标成员。 |
| [`set_group_member_mute`](../tools/milky_group.py#L237) | `user_id`、`duration`、`group_id` | 实时复核后设置成员禁言时长。负数拒绝，保留零时长的解除语义。 |
| [`set_group_whole_mute`](../tools/milky_group.py#L261) | `is_mute`、`group_id` | 实时复核后开启或关闭全群禁言。影响全群，不能在超时后盲目重试。 |
| [`kick_group_member`](../tools/milky_group.py#L280) | `user_id`、`reject_add_request`、`group_id` | 实时复核后移除成员。保留是否拒绝再次加群的独立选项。 |
| [`send_group_announcement`](../tools/milky_group.py#L324) | `content`、`image_uri`、`group_id` | 实时复核后发布正文及可选图片，避免重复公告。 |
| [`delete_group_announcement`](../tools/milky_group.py#L348) | `announcement_id`、`group_id` | 实时复核后按公告 ID 删除，保持群范围及结果不明时停止的规则。 |
| [`set_group_essence_message`](../tools/milky_group.py#L400) | `message_seq`、`is_set`、`group_id` | 实时复核后按消息序号设置或移除精华。读取精华的权限不能用于修改。 |
| [`quit_group`](../tools/milky_group.py#L421) | `group_id` | 实时复核后执行退群，影响机器人后续访问和投递，不能自动重放。 |
| [`send_group_message_reaction`](../tools/milky_group.py#L437) | `message_seq`、`reaction`、`reaction_type`、`is_add`、`group_id` | 按群号、消息序号和 `face` 或 `emoji` 添加或移除回应。属于即时平台写入。 |
| [`send_group_nudge`](../tools/milky_group.py#L469) | `user_id`、`group_id` | 按群号和成员号发起戳一戳。与好友戳一戳分开限定目标。 |
| [`accept_group_request`](../tools/milky_group.py#L509) | `notification_seq`、`notification_type`、`group_id`、`is_filtered` | 实时复核后按通知序号、请求类型和过滤标志同意入群。保留类型归一化。 |
| [`reject_group_request`](../tools/milky_group.py#L540) | `notification_seq`、`notification_type`、`group_id`、`is_filtered`、`reason` | 实时复核后拒绝入群，保留通知类型、过滤标志及拒绝理由，防止重复处置。 |
| [`accept_group_invitation`](../tools/milky_group.py#L574) | `group_id`、`invitation_seq` | 由超级用户确认机器人入群邀请，保留群号及邀请序号校验路径。 |
| [`reject_group_invitation`](../tools/milky_group.py#L589) | `group_id`、`invitation_seq` | 由超级用户拒绝机器人入群邀请。与成员申请的管理权限分开处理。 |

### E5 提醒与自动任务（5）

| 工具与实现 | 业务参数 | 审查要点 |
| --- | --- | --- |
| [`create_reminder`](../tools/reminder.py#L24) | `reminder_text`、`remind_time`、`private` | 按北京时间解析未来时间，依据会话和 `private` 选择目标。复用单次任务登记，不能生成重复提醒。 |
| [`create_scheduled_task`](../tools/scheduled_task.py#L117) | `name`、`prompt`、`trigger_type`、`trigger_args`、`target_type`、`target_id` | 绑定任务所有者和机器人，校验目标、触发器并登记。仅任务 ID 碰撞可按已有规则换号，提交结果不明时不能重建。 |
| [`cancel_my_scheduled_task`](../tools/scheduled_task.py#L195) | `job_id` | 先查本人管理权，取消执行归档。保留历史记录与失败回执。 |
| [`pause_my_scheduled_task`](../tools/scheduled_task.py#L201) | `job_id` | 先查本人管理权再停用任务，保持暂停与归档状态的区别。 |
| [`resume_my_scheduled_task`](../tools/scheduled_task.py#L207) | `job_id` | 先查本人管理权再启用原任务，不新建任务或重复登记。 |

## 迁移验收建议

本轮完成静态源码和声明核对。以下用例为回归验证入口，未实际执行。

| 检查点 | 对应实现或现有用例 | 应观察到的结果 |
| --- | --- | --- |
| 注册和参数 | [注册清单](../test/integration/native_only_test.py#L62)、[Provider 契约](../test/integration/pydantic_providers_test.py#L173) | 比较原函数和 SDK 入口的参数、默认值、必填项与文档串。模型 schema 中不出现 `ctx`、`context`、`state`、`workspace`、`tool_call_id`。 |
| 旧调用路径 | [历史查询](../test/tools/message_summary_test.py#L260)、[独立搜索](../test/tools/deepseek_search_test.py#L301) | 保留普通 Python 入口并独立检查 SDK 的 `Tool.tool_def`。重试和回执验证经工具集执行，直接调用原生函数会跳过宿主包装。 |
| 会话与技能 | [技能清单用例](../test/integration/skill_tools_runtime_test.py#L48)、[技能组装](../core/runtime/harness_skills.py#L97)、[辅助代理](../core/runtime/pydantic_auxiliary.py#L65) | 私聊、点名群聊、未点名群聊、定时任务、日报分别比对实际工具名单。保留原生工具检索开关、固定加载、按需加载及续答时重新授权。文档子代理不继承业务工具。 |
| 授权与错误 | [只读判定用例](../test/tools/basic_info_tools_test.py#L359)、[本地参数错误处理](../core/runtime/pydantic_tools.py#L45)、[异常分类](../core/runtime/tool_errors.py#L143) | 同名替换对象不自动获权。保留串行执行、`max_retries=2` 和 `hyperbot_local` 标记。参数纠错与传输重试分别计量。只有授权的只读请求遇到合格瞬时错误且预算足够时才追加至多两次尝试。 |
| 工件和恢复 | [可信回执投影](../core/runtime/pydantic_messages.py#L125)、[QQ 任务恢复](../core/runtime/qq_tasks.py#L41)、[投递规范](message_flow.md) | 空结果、失败、取消、压缩、续答和结果未知分别核对业务调用次数、最终媒体数与送达记录。普通工具字典不能触发发送，恢复不得重放已送工件或结果不明的操作。 |

[SDK 工具注解](https://pydantic.dev/docs/ai/api/pydantic-ai/tools/)可表达行为意图，是否授权由注册对象和会话共同决定。保留 [Harness Skills](https://pydantic.dev/docs/ai/harness/skills/) 的加载生命周期，以及 [ReportToolErrors](https://pydantic.dev/docs/ai/harness/report-tool-errors/) 只转换指定异常的机制。不要为了批量迁移而使用默认跳过参数校验的 `Tool.from_schema`，也不要让通用异常捕获把平台结果不明转换成模型可重试的错误。
