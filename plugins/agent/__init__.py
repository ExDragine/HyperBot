"""QQ Agent plugin; pure message components can be imported without registration."""

if globals().get("__plugin__") is not None:
    from nonebot import get_app, get_driver, require

    require("nonebot_plugin_alconna")
    require("nonebot_plugin_apscheduler")

    from . import handlers as handlers

    @get_driver().on_startup
    async def mount_private_events():
        from .private_events import router

        get_app().include_router(router)
