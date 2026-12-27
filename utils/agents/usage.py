"""Per-turn model and tool usage, without storing prompts, tool arguments or user IDs."""

import copy
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from pydantic_ai import messages as pai
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import RequestUsage

from .context_tokens import context_breakdown, native_inputs
from .pricing import normalize_cache, prepare_usage

_TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens",
    "cache_write_tokens", "uncached_input_tokens", "reasoning_tokens",
)


def _counts() -> dict[str, int]:
    return dict.fromkeys((*_TOKEN_FIELDS, "estimated_usd_nano", "unpriced_calls", "model_calls", "model_requests", "model_retries", "model_errors", "usage_reported_calls"), 0)


@dataclass(slots=True)
class ModelAttempts:
    """Count actual provider attempts for the current agent run."""

    limit: int | None = None
    step: int = 0
    _last_step: int | None = None
    _used: int = 0

    def check(self) -> None:
        if self.limit is not None and self._used >= self.limit:
            raise UsageLimitExceeded(f"Model attempt limit reached ({self.limit})")

    @property
    def remaining(self) -> int | None:
        return None if self.limit is None else max(0, self.limit - self._used)

    @property
    def last(self) -> bool:
        """Whether dispatching now would consume the last provider attempt."""
        return self.limit is not None and self._used + 1 == self.limit

    def start(self) -> bool:
        """Reserve one provider call and return whether this is a retry of the same step."""
        self.check()
        self._used += 1
        retry = self._last_step == self.step
        self._last_step = self.step
        return retry


class MeteredModel(WrapperModel):
    """Measure actual dispatches, including retries, for the model chosen by the SDK."""

    def __init__(self, model, component, attempts: ModelAttempts):
        super().__init__(model)
        self.component = component
        self.attempts = attempts

    @staticmethod
    def _estimate_inputs(messages, params):
        instructions = (
            [part.content for part in params.instruction_parts] if params.instruction_parts is not None
            else next((m.instructions for m in reversed(messages) if isinstance(m, pai.ModelRequest) and m.instructions), None)
        )
        inputs = list(native_inputs(messages))
        if instructions:
            inputs.insert(0, {"role": "system", "content": instructions})
        return inputs, [*params.function_tools, *params.output_tools]

    def _measure(self, inputs, tools):
        return native_model_call(self.component, self.model_name, inputs, tools, retry=self.attempts.start())

    async def request(self, messages, model_settings, model_request_parameters):
        inputs, tools = self._estimate_inputs(messages, model_request_parameters)
        return await self.send(messages, model_settings, model_request_parameters, inputs, tools)

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        with self._measure(*self._estimate_inputs(messages, model_request_parameters)) as finish:
            async with super().request_stream(messages, model_settings, model_request_parameters, run_context) as stream:
                yield stream
            finish(prepare_usage(stream.get()))

    async def send(self, messages, settings, params, inputs, tools):
        with self._measure(inputs, tools) as finish:
            response = await super().request(messages, settings, params)
            finish(prepare_usage(response))
            return response


class RunUsage:
    """Count model attempts in the active turn without retaining the transcript."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: dict[Any, tuple[tuple[str, str], dict]] = {}
        self._calls: list[dict] = []
        self._events: deque[dict] = deque(maxlen=128)
        self._models: dict[tuple[str, str], dict[str, int]] = {}
        self._tool_calls = 0
        self._tool_errors = 0

    def start_model(self, run_id, component, model, messages, tools, *, retry: bool = False):
        try:
            estimate = context_breakdown(messages, tools, model)
        except Exception:
            # Instrumentation must not interfere with provider-specific payloads or billing totals.
            estimate = None
        with self._lock:
            if run_id in self._pending:
                return None
            key = (component, model)
            call = {"component": component, "model": model, "estimated": estimate, "retry": retry,
                    "input_tokens": None, "cache_read_tokens": None}
            self._calls.append(call)
            self._pending[run_id] = (key, call)
            counts = self._models.setdefault(key, _counts())
            counts["model_calls"] += 1
            counts["model_retries" if retry else "model_requests"] += 1
            return estimate

    def event(self, kind, values):
        with self._lock:
            self._events.append({"kind": kind, **values})

    def finish_model(self, run_id, usage: RequestUsage | None, *, failed: bool) -> None:
        with self._lock:
            pending = self._pending.pop(run_id, None)
            if pending is None:
                return
            key, call = pending
            counts = self._models[key]
            counts["model_errors"] += int(failed)
            if usage is None or usage.unmeasured_requests:
                return
            counts["usage_reported_calls"] += 1
            normalize_cache(usage)
            counters = {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "uncached_input_tokens": max(0, usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens),
                "reasoning_tokens": usage.output_reasoning_tokens,
            }
            for field, value in counters.items():
                counts[field] += value
            call.update(counters)
            if usage.cost is None:
                counts["unpriced_calls"] += 1
            else:
                # Integer nanodollars keep Dashboard totals JSON-safe. Budgets use Decimal.
                call["estimated_usd_nano"] = round(usage.cost * 1_000_000_000)
                counts["estimated_usd_nano"] += call["estimated_usd_nano"]

    def record_harness_tool(self, success: bool) -> None:
        with self._lock:
            self._tool_calls += 1
            self._tool_errors += int(not success)

    def input_margin(self, model: str) -> float:
        """Use observed undercounts only for subsequent calls of this turn and model."""
        with self._lock:
            for call in reversed(self._calls):
                if call["component"] != "main" or call["model"] != model or not call["input_tokens"]:
                    continue
                estimate = sum((call["estimated"] or {}).values())
                if estimate:
                    return max(1.0, min(1.5, call["input_tokens"] / estimate))
        return 1.0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            totals = _counts()
            models = []
            for (component, model), counts in sorted(self._models.items()):
                models.append({"component": component, "model": model, **counts})
                for field in totals:
                    totals[field] += counts[field]
            return {
                **totals,
                "usage_missing_calls": totals["model_calls"] - totals["usage_reported_calls"],
                "tool_calls": self._tool_calls,
                "tool_errors": self._tool_errors,
                "models": models,
                "calls": copy.deepcopy(self._calls),
                "harness_events": copy.deepcopy(list(self._events)),
            }


_current_usage: ContextVar[RunUsage | None] = ContextVar("hyperbot_run_usage", default=None)


@contextmanager
def native_model_call(component, model_name, messages, tools, *, retry: bool = False):
    """Include real SDK attempts, even when a provider falls back without web tools."""
    collector = _current_usage.get()
    if collector is None:
        yield lambda _: None
        return
    identity = object()
    estimate = collector.start_model(identity, component, model_name, messages, tools, retry=retry)
    span = trace.get_current_span()
    if estimate and span.is_recording():
        span.set_attribute("hyperbot.estimated_input_tokens", sum(estimate.values()))
        span.set_attribute("hyperbot.estimated_tool_tokens", estimate["tools"])
    try:
        yield lambda usage: collector.finish_model(identity, usage, failed=False)
    except BaseException:
        collector.finish_model(identity, None, failed=True)
        raise


def record_harness_tool(success: bool) -> None:
    if collector := _current_usage.get():
        collector.record_harness_tool(success)


def record_harness_event(kind: str, values: dict) -> None:
    if collector := _current_usage.get():
        collector.event(kind, values)


def current_input_margin(model: str) -> float:
    collector = _current_usage.get()
    return collector.input_margin(model) if collector else 1.0


@contextmanager
def collect_run_usage():
    callback = RunUsage()
    token = _current_usage.set(callback)
    try:
        yield callback
    finally:
        _current_usage.reset(token)


class UsageRegistry:
    """Process-lifetime totals and a bounded recent-run list for Dashboard."""

    def __init__(self, recent_limit: int = 100) -> None:
        self._lock = threading.Lock()
        self._started_at = int(time.time())
        self._recent: deque[dict[str, Any]] = deque(maxlen=recent_limit)
        self._totals = {**_counts(), "tool_calls": 0, "tool_errors": 0, "usage_missing_calls": 0}
        self._runs = 0
        self._budget_exceeded_runs = 0

    def record(self, *, run_id: str, status: str, error_code: str | None, duration: float, usage: dict) -> None:
        with self._lock:
            self._runs += 1
            self._budget_exceeded_runs += int(error_code == "budget_exceeded")
            for field in self._totals:
                self._totals[field] += usage[field]
            self._recent.append({
                "run_id": run_id, "status": status, "error_code": error_code,
                "duration_seconds": round(duration, 3), "finished_at": int(time.time()), "usage": copy.deepcopy(usage),
            })

    def snapshot(self, *, include_recent: bool = True) -> dict[str, Any]:
        with self._lock:
            result = {
                "since": self._started_at, "runs": self._runs,
                "budget_exceeded_runs": self._budget_exceeded_runs, **self._totals,
            }
            result["last_calls"] = copy.deepcopy(self._recent[-1]["usage"].get("calls", [])) if self._recent else []
            if include_recent:
                result["recent_runs"] = copy.deepcopy(list(reversed(self._recent)))
            return result


usage_registry = UsageRegistry()
