# ruff: noqa: E402

"""Wolfx real-time earthquake feeds; the WebSocket service starts only under NoneBot."""

if globals().get("__plugin__") is not None:
    from nonebot import get_driver, logger, require

    require("nonebot_plugin_alconna")

    from .cenc_client import cenc_websocket_service
    from .cenc_handler import process_cenc_event

    driver = get_driver()

    async def handle_report(data, **kwargs):
        result = await process_cenc_event(data, **kwargs)
        if result.report is not None:
            try:
                from plugins.agent.private_routines import publish_cenc

                await publish_cenc(result.report)
            except Exception as exc:
                logger.warning("私聊地震事件入队失败: {}", type(exc).__name__)
        return result

    @driver.on_startup
    async def start_wolfx_service() -> None:
        if cenc_websocket_service.start(handle_report):
            logger.info("Wolfx CENC WebSocket 监听服务已启动")
        else:
            logger.debug("Wolfx CENC WebSocket 监听服务已在运行")

    @driver.on_shutdown
    async def stop_wolfx_service() -> None:
        await cenc_websocket_service.stop()
