const DashboardPage = {
    template: `
        <div class="space-y-6">
            <h1 class="text-2xl font-bold text-gray-800">系统总览</h1>


            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
                <div class="bg-white rounded-lg shadow p-6">
                    <div class="flex items-center justify-between">
                        <div>
                            <p class="text-sm text-gray-500">运行时间</p>
                            <p class="text-2xl font-bold text-gray-800 mt-1">{{ formatUptime(overview.uptime_seconds) }}</p>
                        </div>
                        <div class="text-4xl">⏱️</div>
                    </div>
                </div>

                <div class="bg-white rounded-lg shadow p-6">
                    <div class="flex items-center justify-between">
                        <div>
                            <p class="text-sm text-gray-500">消息总数</p>
                            <p class="text-2xl font-bold text-gray-800 mt-1">{{ overview.database?.message_count || 0 }}</p>
                        </div>
                        <div class="text-4xl">💬</div>
                    </div>
                </div>

                <div class="bg-white rounded-lg shadow p-6">
                    <div class="flex items-center justify-between">
                        <div>
                            <p class="text-sm text-gray-500">用户数</p>
                            <p class="text-2xl font-bold text-gray-800 mt-1">{{ overview.database?.user_count || 0 }}</p>
                        </div>
                        <div class="text-4xl">👥</div>
                    </div>
                </div>

                <div class="bg-white rounded-lg shadow p-6">
                    <div class="flex items-center justify-between">
                        <div>
                            <p class="text-sm text-gray-500">定时任务</p>
                            <p class="text-2xl font-bold text-gray-800 mt-1">{{ overview.database?.task_count || 0 }}</p>
                        </div>
                        <div class="text-4xl">⏰</div>
                    </div>
                </div>
            </div>

            <div class="bg-white rounded-lg shadow p-6">
                <h2 class="text-lg font-semibold text-gray-800">Agent 用量</h2>
                <p class="text-xs text-gray-500 mt-1 mb-4">本次启动以来已结束任务的累计统计，含主模型和本地子代理；重启后重新计数。</p>
                <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
                    <div>
                        <p class="text-sm text-gray-500">任务 / 达到预算上限</p>
                        <p class="text-xl font-semibold">{{ overview.agent_usage?.runs || 0 }} / {{ overview.agent_usage?.budget_exceeded_runs || 0 }}</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">模型 / 工具调用</p>
                        <p class="text-xl font-semibold">{{ overview.agent_usage?.model_calls || 0 }} / {{ overview.agent_usage?.tool_calls || 0 }}</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">输入 / 输出 token</p>
                        <p class="text-xl font-semibold">{{ overview.agent_usage?.input_tokens || 0 }} / {{ overview.agent_usage?.output_tokens || 0 }}</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">缓存命中 / 写入 token</p>
                        <p class="text-xl font-semibold">{{ overview.agent_usage?.cache_read_tokens || 0 }} / {{ overview.agent_usage?.cache_write_tokens || 0 }}</p>
                    </div>
                </div>
                <p class="text-sm text-gray-600 mt-3">
                    已计价费用（美元）{{ ((overview.agent_usage?.estimated_usd_nano || 0) / 1e9).toFixed(6) }}
                    · 普通输入 {{ overview.agent_usage?.uncached_input_tokens || 0 }}
                    · 推理 {{ overview.agent_usage?.reasoning_tokens || 0 }} token
                </p>
                <p v-if="overview.agent_usage?.unpriced_calls" class="text-sm text-amber-700 mt-3">
                    有 {{ overview.agent_usage.unpriced_calls }} 次调用未定价，未计入以上金额。
                </p>
                <p v-if="overview.agent_usage?.usage_missing_calls" class="text-sm text-amber-700 mt-3">
                    有 {{ overview.agent_usage.usage_missing_calls }} 次模型调用未返回用量，token 统计可能不完整。
                </p>
                <details v-if="overview.agent_usage?.last_calls?.length" class="mt-4">
                    <summary class="cursor-pointer text-sm font-medium text-gray-700">最近一次任务的上下文用量</summary>
                    <p class="my-2 text-xs text-gray-500">每行代表一次模型调用。分项为估算值，输入与缓存来自供应商，缓存已包含在输入中。横线表示无数据。</p>
                    <div class="overflow-x-auto">
                        <table class="w-full text-right text-sm whitespace-nowrap">
                            <thead class="text-gray-600">
                                <tr><th v-for="label in ['调用', '模型', '系统', '工具声明', '历史', '技能', '当前输入', '工具结果', '助手', '输入', '缓存读取', '缓存写入', '输出', '估算费用（美元）']"
                                        :key="label" class="p-2">{{ label }}</th></tr>
                            </thead>
                            <tbody>
                                <tr v-for="(call, index) in overview.agent_usage.last_calls" :key="index" class="border-t">
                                    <td class="p-2">{{ index + 1 }} · {{ call.component }}</td>
                                    <td class="p-2">{{ call.model }}</td>
                                    <td v-for="key in ['system', 'tools', 'history', 'skills', 'current', 'tool_results', 'assistant']"
                                        :key="key" class="p-2">{{ call.estimated?.[key] ?? '—' }}</td>
                                    <td class="p-2 font-medium">{{ call.input_tokens ?? '—' }}</td>
                                    <td class="p-2">{{ call.cache_read_tokens ?? '—' }}</td>
                                    <td class="p-2">{{ call.cache_write_tokens ?? '—' }}</td>
                                    <td class="p-2">{{ call.output_tokens ?? '—' }}</td>
                                    <td class="p-2">{{ call.estimated_usd_nano == null ? '—' : (call.estimated_usd_nano / 1e9).toFixed(6) }}</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>
                </details>
            </div>

            <div v-if="overview.agent_sessions" class="bg-white rounded-lg shadow p-6">
                <h2 class="text-lg font-semibold text-gray-800 mb-2">QQ 会话</h2>
                <p class="text-xs text-gray-500 mb-4">聊天轮次保存在数据库中。以下统计为当前进程累计值。</p>
                <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
                    <div>
                        <p class="text-sm text-gray-500">续接 / 已开始</p>
                        <p class="text-xl font-semibold">{{ overview.agent_sessions.continued || 0 }} / {{ overview.agent_sessions.started || 0 }}</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">平均排队时间</p>
                        <p class="text-xl font-semibold">{{ Math.round((overview.agent_sessions.queue_ms || 0) / (overview.agent_sessions.started || 1)) }} ms</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">每轮平均读取上下文</p>
                        <p class="text-xl font-semibold">{{ Math.round((overview.agent_sessions.context_chars || 0) / (overview.agent_sessions.started || 1)) }} 字符</p>
                    </div>
                    <div>
                        <p class="text-sm text-gray-500">失败 / 投递结果不明</p>
                        <p class="text-xl font-semibold">{{ overview.agent_sessions.failed || 0 }} / {{ overview.agent_sessions.unknown || 0 }}</p>
                    </div>
                </div>
            </div>


            <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <div class="bg-white rounded-lg shadow p-6">
                    <h2 class="text-lg font-semibold text-gray-800 mb-4">模型配置</h2>
                    <div class="space-y-3">
                        <div class="flex justify-between">
                            <span class="text-gray-600">基础模型</span>
                            <span class="font-mono text-sm">{{ overview.models?.basic_model }}</span>
                        </div>
                        <div class="flex justify-between">
                            <span class="text-gray-600">高级模型</span>
                            <span class="font-mono text-sm">{{ overview.models?.advan_model }}</span>
                        </div>
                        <div class="flex justify-between">
                            <span class="text-gray-600">绘图模型</span>
                            <span class="font-mono text-sm">{{ overview.models?.paint_model }}</span>
                        </div>
                    </div>
                </div>

                <div class="bg-white rounded-lg shadow p-6">
                    <h2 class="text-lg font-semibold text-gray-800 mb-4">功能状态</h2>
                    <div class="space-y-3">
                        <div class="flex justify-between items-center">
                            <span class="text-gray-600">Agent 模块</span>
                            <span :class="overview.features?.agent_module_enabled ? 'bg-green-100 text-green-800' : 'bg-gray-100 text-gray-800'"
                                  class="px-2 py-1 rounded text-sm">
                                {{ overview.features?.agent_module_enabled ? '已启用' : '已禁用' }}
                            </span>
                        </div>
                        <div class="flex justify-between items-center">
                            <span class="text-gray-600">绘图模块</span>
                            <span :class="overview.features?.paint_module_enabled ? 'bg-green-100 text-green-800' : 'bg-gray-100 text-gray-800'"
                                  class="px-2 py-1 rounded text-sm">
                                {{ overview.features?.paint_module_enabled ? '已启用' : '已禁用' }}
                            </span>
                        </div>
                        <div class="flex justify-between">
                            <span class="text-gray-600">Agent 能力</span>
                            <span class="font-medium">{{ overview.features?.agent_capability }}</span>
                        </div>
                    </div>
                </div>
            </div>


            <div class="bg-white rounded-lg shadow p-6">
                <h2 class="text-lg font-semibold text-gray-800 mb-4">系统资源</h2>
                <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
                    <div>
                        <div class="flex justify-between mb-2">
                            <span class="text-gray-600">内存使用</span>
                            <span class="font-medium">{{ system.memory?.percent }}%</span>
                        </div>
                        <div class="w-full bg-gray-200 rounded-full h-2">
                            <div :style="{width: system.memory?.percent + '%'}"
                                 class="bg-blue-500 h-2 rounded-full transition-all"></div>
                        </div>
                        <p class="text-xs text-gray-500 mt-1">
                            {{ system.memory?.used_mb }} MB / {{ system.memory?.total_mb }} MB
                        </p>
                    </div>

                    <div>
                        <div class="flex justify-between mb-2">
                            <span class="text-gray-600">磁盘使用</span>
                            <span class="font-medium">{{ system.disk?.percent }}%</span>
                        </div>
                        <div class="w-full bg-gray-200 rounded-full h-2">
                            <div :style="{width: system.disk?.percent + '%'}"
                                 class="bg-green-500 h-2 rounded-full transition-all"></div>
                        </div>
                        <p class="text-xs text-gray-500 mt-1">
                            {{ system.disk?.used_gb }} GB / {{ system.disk?.total_gb }} GB
                        </p>
                    </div>

                    <div>
                        <p class="text-gray-600 mb-2">进程内存</p>
                        <p class="text-2xl font-bold text-gray-800">{{ system.memory?.process_mb }} MB</p>
                        <p class="text-xs text-gray-500 mt-1">
                            Python {{ system.python_version }}
                        </p>
                    </div>
                </div>
            </div>
        </div>
    `,
    setup() {
        const { ref, onMounted, onUnmounted } = Vue;
        const overview = ref({});
        const system = ref({});
        let interval = null;

        const fetchData = async () => {
            try {
                const [overviewData, systemData] = await Promise.all([
                    ApiClient.get('/status/overview'),
                    ApiClient.get('/status/system')
                ]);
                overview.value = overviewData;
                system.value = systemData;
            } catch (err) {
                showToast('加载数据失败: ' + err.message, 'error');
            }
        };

        const formatUptime = (seconds) => {
            if (!seconds) return '0秒';
            const days = Math.floor(seconds / 86400);
            const hours = Math.floor((seconds % 86400) / 3600);
            const mins = Math.floor((seconds % 3600) / 60);
            const parts = [];
            if (days > 0) parts.push(`${days}天`);
            if (hours > 0) parts.push(`${hours}小时`);
            if (mins > 0) parts.push(`${mins}分钟`);
            return parts.join(' ') || '少于1分钟';
        };

        onMounted(() => {
            fetchData();
            interval = setInterval(fetchData, 30000);
        });

        onUnmounted(() => {
            if (interval) clearInterval(interval);
        });

        return { overview, system, formatUptime };
    }
};
