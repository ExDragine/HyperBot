"""QQ Agent plugin; pure message components can be imported without registration."""

if globals().get("__plugin__") is not None:
    from nonebot import get_driver, require

    from core.bootstrap.services import configure_milky
    from core.infrastructure.http_client import register_http_shutdown

    configure_milky()
    register_http_shutdown(get_driver())
    require("nonebot_plugin_alconna")
    require("nonebot_plugin_apscheduler")

    from . import handlers as handlers
