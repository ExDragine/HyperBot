"""Observe provider attempts without forwarding child usage into parent limits."""

from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal

from pydantic_ai.models.wrapper import WrapperModel


class TaskMeter:
    """One turn's deltas, merged into the leased task on return or suspension."""

    def __init__(self):
        self.roles = {}

    def model(self, role, model):
        if model is None:
            return None
        return _MeteredModel(model, self.roles.setdefault(role, {}))

    def commit(self, counts):
        for role, delta in self.roles.items():
            if not delta:
                continue
            for target in (
                counts.setdefault("model_roles", {}).setdefault(role, {}),
                counts.setdefault("model_totals", {}),
            ):
                for key, value in delta.items():
                    if key == "known_usd":
                        target[key] = str(Decimal(target.get(key, "0")) + value)
                    else:
                        target[key] = target.get(key, 0) + value


class _MeteredModel(WrapperModel):
    def __init__(self, model, counts):
        super().__init__(model)
        self._counts = counts

    @contextmanager
    def _attempt(self):
        counts = self._counts
        counts["attempts"] = counts.get("attempts", 0) + 1
        try:
            yield
        except BaseException:
            counts["interrupted"] = counts.get("interrupted", 0) + 1
            raise

    def _record(self, usage, response=None):
        counts = self._counts
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            counts[key] = counts.get(key, 0) + getattr(usage, key)
        if usage.unmeasured_requests:
            counts["unmeasured"] = counts.get("unmeasured", 0) + 1
        price = usage.cost
        if price is None and not usage.unmeasured_requests and response is not None:
            try:
                price = response.cost().total_price
            except (LookupError, ValueError, ArithmeticError):
                pass
            else:
                counts["estimated"] = counts.get("estimated", 0) + 1
        if price is None:
            counts["unpriced"] = counts.get("unpriced", 0) + 1
        else:
            counts["known_usd"] = counts.get("known_usd", Decimal(0)) + Decimal(str(price))

    async def request(self, messages, model_settings, model_request_parameters):
        with self._attempt():
            response = await super().request(messages, model_settings, model_request_parameters)
            self._record(response.usage, response)
            return response

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        with self._attempt():
            async with super().request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                try:
                    yield stream
                except BaseException:
                    self._record(stream.usage)
                    raise
                else:
                    self._record(stream.usage, stream.get())
