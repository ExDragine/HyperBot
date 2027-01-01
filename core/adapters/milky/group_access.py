"""Group policy shared by QQ ingress and system broadcasts."""
from core.infrastructure.configs import RuntimeConfig


def agent_group_allowed(config: RuntimeConfig, group_id: int) -> bool:
    denied = config.AGENT_BLACKLIST_GROUP_LIST
    if group_id in denied or str(group_id) in denied:
        return False
    return not group_id or not config.AGENT_WHITELIST_MODE or group_id in config.AGENT_WHITELIST_GROUP_LIST
