"""Pydantic AI models for independent roles. No ambient workspace or shared toolset."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any

from pydantic_ai import Agent, UsageLimits
from pydantic_ai.models import Model as AIModel

from ..atlas.models import Decision, Step
from ..core import Model, canonical
from ..learning.memory import Signal
from ..learning.skills import Method
from ..supervisor.models import Review


class Verification(Model):
    passed: bool


class Extraction(Model):
    signals: list[Signal]


class PlanResponse(Model):
    step: Step


SCHEMAS = {
    "planner": PlanResponse,
    "verifier": Verification,
    "extractor": Extraction,
    "composer": Method,
    "reviewer": Review,
    "assess": Decision,
}


def instructions(role: str) -> str:
    return json.loads(files("hyperbot").joinpath("prompts/roles.json").read_text(encoding="utf-8"))[role]


class PydanticAIModel:
    """Use a Pydantic AI model instance or provider-qualified name."""

    def __init__(self, model: AIModel | str, *, timeout: float = 30):
        self.model = model
        self.timeout = timeout

    @property
    def name(self):
        return self.model if isinstance(self.model, str) else self.model.model_name

    @asynccontextmanager
    async def open(self):
        yield self.model

    def output(self, schema):
        return schema or str

    async def generate(self, instruction: str, data: dict, schema: type[Model] | None = None) -> Any:
        # One independent inference per policy decision. Retry budgets belong to the caller.
        async with self.open() as model:
            agent = Agent(model, instructions=instruction, output_type=self.output(schema), retries=0)
            result = await agent.run(
                canonical(data),
                timeout=self.timeout,
                usage_limits=UsageLimits(request_limit=1, tool_calls_limit=0),
            )
            return result.output

    def callback(self, role: str):
        prompt = instructions(role)

        async def run(data):
            result = await self.generate(prompt, data, SCHEMAS.get(role))
            if role == "verifier":
                return result.passed
            if role == "extractor":
                return result.signals
            if role == "planner":
                return result.step
            return result

        return run


def as_model(model: Any) -> PydanticAIModel:
    return model if isinstance(model, PydanticAIModel) else PydanticAIModel(model)
