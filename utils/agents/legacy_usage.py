"""Optional graph callbacks. Keep the LangChain tracing hook out of native turns."""

from contextlib import contextmanager
from contextvars import ContextVar

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.tool_call_limit import ToolCallLimitExceededError
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import ModelError
from langchain_core.tracers.context import register_configure_hook

from .usage import RunUsage

_COMPONENTS = {"main", "document", "assistant", "decision", "signal"}

_legacy_callback: ContextVar[BaseCallbackHandler | None] = ContextVar("legacy_callback", default=None)
register_configure_hook(_legacy_callback, inheritable=True)


def legacy_error_code(exc: Exception) -> str | None:
    if isinstance(exc, (ModelCallLimitExceededError, ToolCallLimitExceededError)):
        return "budget_exceeded"
    return type(exc).__name__ if isinstance(exc, ModelError) else None


def _usage(response):
    generations = getattr(response, "generations", None)
    message = getattr(generations[0][0], "message", None) if generations and generations[0] else None
    return getattr(message, "usage_metadata", None)


class ModelCallbacks(BaseCallbackHandler):
    """Forward calls from explicitly supplied graph models into a turn collector."""

    def __init__(self, collector: RunUsage):
        self.collector = collector

    def on_chat_model_start(self, serialized, messages, *, run_id, tags=None, metadata=None, **kwargs):
        metadata = metadata or {}
        serialized = serialized or {}
        model = str(metadata.get("ls_model_name") or serialized.get("name") or "unknown")
        component = next(
            (tag.removeprefix("frontier:") for tag in (tags or []) if tag.removeprefix("frontier:") in _COMPONENTS),
            "other",
        )
        params = kwargs.get("invocation_params") or {}
        self.collector.start_model(run_id, component, model, messages[0] if messages else [], params.get("tools"))

    def on_llm_end(self, response, *, run_id, **kwargs):
        self.collector.finish_model(run_id, _usage(response), failed=False)

    def on_llm_error(self, error, *, run_id, **kwargs):
        self.collector.finish_model(run_id, _usage(kwargs.get("response")), failed=True)


class RunUsageCallback(RunUsage, ModelCallbacks):
    def __init__(self):
        RunUsage.__init__(self)
        ModelCallbacks.__init__(self, self)
        self._tools = set()

    @contextmanager
    def activate(self):
        token = _legacy_callback.set(self)
        try:
            yield
        finally:
            _legacy_callback.reset(token)

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
        del serialized, input_str, kwargs
        with self._lock:
            if run_id not in self._tools:
                self._tools.add(run_id)
                self._tool_calls += 1

    def on_tool_end(self, output, *, run_id, **kwargs):
        with self._lock:
            if run_id in self._tools:
                self._tools.remove(run_id)
                self._tool_errors += int(getattr(output, "status", None) == "error")

    def on_tool_error(self, error, *, run_id, **kwargs):
        with self._lock:
            if run_id in self._tools:
                self._tools.remove(run_id)
                self._tool_errors += 1
