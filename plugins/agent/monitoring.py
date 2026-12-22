"""Process-wide Pydantic AI request monitoring for the QQ host."""

import asyncio
import os
from typing import TYPE_CHECKING

from nonebot import logger
from opentelemetry.context import Context
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor
from opentelemetry.trace import StatusCode

from utils.agents.execution import current_run_id

if TYPE_CHECKING:
    from logfire import Logfire

_client: Logfire | None = None


class _RequestLog(SpanProcessor):
    """Correlate native spans with Dashboard runs and log one summary per request."""

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        if run_id := current_run_id.get():
            span.set_attribute("hyperbot.run_id", run_id)

    def on_end(self, span: ReadableSpan) -> None:
        attrs = span.attributes or {}
        # Pydantic AI opens the span before guards run and adds the model at dispatch.
        # A loop or budget guard can reject the step without sending a request.
        if attrs.get("gen_ai.operation.name") != "chat" or "gen_ai.request.model" not in attrs:
            return
        if span.start_time is None or span.end_time is None:
            return
        logger.info(
            "Logfire run_id={} provider={} model={} status={} duration_ms={:.1f} input_tokens={} output_tokens={} "
            "cache_read_tokens={} cache_write_tokens={}",
            attrs.get("hyperbot.run_id", "-"),
            attrs.get("gen_ai.provider.name", "-"),
            attrs["gen_ai.request.model"],
            "error" if span.status.status_code == StatusCode.ERROR else "ok",
            (span.end_time - span.start_time) / 1_000_000,
            attrs.get("gen_ai.usage.input_tokens", "-"),
            attrs.get("gen_ai.usage.output_tokens", "-"),
            attrs.get("gen_ai.usage.cache_read.input_tokens", "-"),
            attrs.get("gen_ai.usage.cache_creation.input_tokens", "-"),
        )


def start_monitoring() -> None:
    global _client
    enabled = os.getenv("HYPERBOT_LOGFIRE_ENABLED", "true").strip().lower()
    if _client is not None or enabled in {"0", "false", "no", "off"}:
        return
    client = None
    try:
        import logfire

        client = logfire.configure(
            local=True,
            service_name=os.getenv("LOGFIRE_SERVICE_NAME") or "hyperbot-qq",
            send_to_logfire=None if os.getenv("LOGFIRE_SEND_TO_LOGFIRE") else "if-token-present",
            console=False,
            additional_span_processors=[_RequestLog()],
            add_baggage_to_attributes=False,
        )
        client.instrument_pydantic_ai(
            include_content=False,
            include_binary_content=False,
            include_model_request_parameters=False,
            include_message_history=False,
        )
        _client = client
    except Exception as exc:
        # Configuration errors can contain the token or other environment values.
        logger.warning("Logfire 请求监控初始化失败，继续运行 ({})", type(exc).__name__)
        if client is not None:
            _shutdown(client)


def _shutdown(client: Logfire) -> None:
    try:
        if not client.shutdown(timeout_millis=3000):
            logger.warning("Logfire 等待上报超时")
    except Exception as exc:
        logger.warning("Logfire 关闭失败 ({})", type(exc).__name__)


async def stop_monitoring() -> None:
    global _client
    if _client is None:
        return
    from pydantic_ai import Agent

    client, _client = _client, None
    Agent.instrument_all(False)
    await asyncio.to_thread(_shutdown, client)
