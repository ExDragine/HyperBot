from core.capabilities.declarations import ToolFailure, tool
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext
from core.infrastructure.configs import get_provider_profile
from core.providers.deepseek.balance import fetch_balance


def _format_balance(data: object) -> str:
    if not isinstance(data, dict):
        raise ValueError("响应不是 JSON 对象")

    available = "可用" if data.get("is_available") else "不可用"
    balance_infos = data.get("balance_infos")
    if not isinstance(balance_infos, list):
        raise ValueError("响应缺少 balance_infos 数组")
    if not balance_infos:
        return f"DeepSeek API 余额：{available}\n余额明细：无"

    lines = [f"DeepSeek API 余额：{available}"]
    for item in balance_infos:
        if not isinstance(item, dict):
            raise ValueError("balance_infos 包含非对象条目")
        currency = item.get("currency", "UNKNOWN")
        total = item.get("total_balance", "0")
        granted = item.get("granted_balance", "0")
        topped_up = item.get("topped_up_balance", "0")
        lines.append(f"- {currency} 总余额 {total}，赠金 {granted}，充值 {topped_up}")
    return "\n".join(lines)


@tool
async def get_deepseek_api_balance(context: AgentContext = EMPTY_CONTEXT) -> str:
    """仅在机器人超级用户私聊中查询 DeepSeek API 账户余额。"""
    from core.application.qq.qq_turn import service_tool_allowed, turn_for_chat

    if not service_tool_allowed("get_deepseek_api_balance", context, turn_for_chat(context.group_id)):
        return ToolFailure("仅限机器人超级用户在私聊中查询服务余额。")
    profile = get_provider_profile("deepseek")
    api_key = str(profile.get("api_key", "")).strip()
    if not api_key:
        return ToolFailure("未配置 DeepSeek API Key：请在 env.toml 的 [providers.deepseek].api_key 中填写。")

    try:
        return _format_balance(await fetch_balance(str(profile.get("base_url", "")), api_key))
    except Exception as e:
        return ToolFailure(f"获取 DeepSeek API 余额失败: {e}", cause=e)
