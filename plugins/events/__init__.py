"""Milky request event inbox; plain imports do not register matchers."""

if globals().get("__plugin__") is not None:
    from nonebot import get_driver

    from core.infrastructure.http_client import register_http_shutdown

    register_http_shutdown(get_driver())
    from . import runtime as runtime
