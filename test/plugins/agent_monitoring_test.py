# ruff: noqa: S101
"""Exercise real Logfire spans without using developer credentials or remote exporters."""

import os
from unittest.mock import Mock

import logfire
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.usage import RequestUsage

from core.capabilities.tool_registry import tool
from core.runtime import monitoring
from core.runtime.execution import managed_agent_turn
from test.integration.scripted_model import answer, exercise, scripted_model


@pytest.fixture
async def request_log(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("LOGFIRE_", "HYPERBOT_LOGFIRE_", "OTEL_")):
            monkeypatch.delenv(key)
    log = Mock()
    monkeypatch.setattr(monitoring, "logger", log)
    try:
        yield log
    finally:
        await monitoring.stop_monitoring()


async def test_default_monitoring_tracks_model_and_tools_without_content(monkeypatch, request_log):
    exporter = InMemorySpanExporter()
    configure = logfire.configure

    def capture(**options):
        options["additional_span_processors"].append(SimpleSpanProcessor(exporter))
        return configure(**options)

    setup = Mock(side_effect=capture)
    monkeypatch.setattr(logfire, "configure", setup)
    monitoring.start_monitoring()
    monitoring.start_monitoring()
    setup.assert_called_once()
    assert setup.call_args.kwargs["send_to_logfire"] == "if-token-present"

    @tool
    async def lookup(query: str) -> str:
        """Look up a value."""
        return "private-tool-result"

    @managed_agent_turn
    async def turn(user_id):
        response = answer("private-answer")
        response.usage = RequestUsage(input_tokens=26, output_tokens=9)
        model = scripted_model(
            [
                answer(tool_calls=[{"name": "lookup", "args": {"query": "private-argument"}, "id": "lookup-1"}]),
                response,
            ]
        )
        await exercise(model, [lookup], prompt="private-question")
        return {"should_reply": True}

    result = await turn("private-user")
    assert result["status"] == "success", result
    assert result["usage"]["model_calls"] == 2
    assert result["usage"]["tool_calls"] == 1

    def fail(*_):
        raise ValueError("private-error-body")

    with pytest.raises(ValueError, match="private-error-body"):
        await Agent(scripted_model([fail])).run("private-prompt")
    spans = exporter.get_finished_spans()
    requests = [s for s in spans if s.attributes.get("gen_ai.operation.name") == "chat"]
    assert len(requests) == request_log.info.call_count == 3
    assert requests[0].attributes["hyperbot.run_id"] == requests[1].attributes["hyperbot.run_id"] == result["run_id"]
    assert requests[1].attributes["gen_ai.usage.input_tokens"] == 26
    assert requests[1].attributes["gen_ai.usage.output_tokens"] == 9
    assert requests[2].status.status_code == StatusCode.ERROR
    assert "hyperbot.run_id" not in requests[2].attributes
    assert any(s.attributes.get("gen_ai.tool.name") == "lookup" for s in spans)
    assert all("private-" not in s.to_json() for s in spans)
    assert "private-" not in str(request_log.mock_calls)
    assert "error" in request_log.info.call_args.args

    class RejectBeforeDispatch(AbstractCapability):
        async def wrap_model_request(self, ctx, *, request_context, handler):
            raise RuntimeError("guard rejected request")

    with pytest.raises(RuntimeError, match="guard rejected request"):
        await Agent(scripted_model([]), capabilities=[RejectBeforeDispatch()]).run("blocked")
    assert request_log.info.call_count == 3

    await monitoring.stop_monitoring()
    await Agent(scripted_model([answer("done")])).run("no tracking")
    assert request_log.info.call_count == 3


def test_opt_out_and_bad_configuration_never_block_startup(monkeypatch, request_log):
    configure = Mock(side_effect=ValueError("private-config-value"))
    monkeypatch.setattr(logfire, "configure", configure)
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "false")
    monitoring.start_monitoring()
    configure.assert_not_called()
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "true")
    monitoring.start_monitoring()
    request_log.warning.assert_called_once()
    assert "private-config-value" not in str(request_log.mock_calls)


def test_partial_initialization_releases_exporters(monkeypatch, request_log):
    client = Mock()
    client.instrument_pydantic_ai.side_effect = RuntimeError("private-setup")
    client.shutdown.side_effect = RuntimeError("private-shutdown")
    monkeypatch.setattr(logfire, "configure", Mock(return_value=client))
    monitoring.start_monitoring()
    client.shutdown.assert_called_once()
    assert request_log.warning.call_count == 2
    assert "private-" not in str(request_log.mock_calls)
