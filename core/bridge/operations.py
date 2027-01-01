"""Worker-only ACP extensions for non-conversational operations."""

import asyncio
from uuid import uuid4

from pydantic_core import to_jsonable_python

from core.application.event_policy import EventRule
from core.application.platform_event import InboundEvent
from core.decision.llm import LLMDecisionProvider
from core.infrastructure.configs import current_config
from core.infrastructure.weekly_budget import WeeklyBudget
from core.runtime.assistant import assistant_agent
from core.runtime.entry_policy import clear_group_memory, contains_private_credentials
from core.runtime.event_agent import propose_event_action

_releases = {}


def _models(config):
    from core.infrastructure.configs import get_provider_profile
    from models import get_model_display_name

    def display(model, profile):
        try:
            adapter = get_provider_profile(profile, config=config).get("type", "")
        except ValueError:
            adapter = ""
        return get_model_display_name(adapter, model)
    return {
        "advanced": display(config.ADVAN_MODEL, config.ADVAN_MODEL_PROVIDER),
        "basic": display(config.BASIC_MODEL, config.BASIC_MODEL_PROVIDER),
    }


async def run_operation(method, data):
    snapshot = current_config()
    if method == "model/info":
        return _models(snapshot)
    if method == "model/assistant":
        text = await assistant_agent(data["system"], data["prompt"])
        return {"text": text}
    if method == "model/decision":
        decision = await LLMDecisionProvider(config=snapshot).decide(data["state"], data["questions"])
        return to_jsonable_python(decision)
    if method == "model/event":
        action = await propose_event_action(
            InboundEvent.model_validate(data["event"]), EventRule.model_validate(data["rule"]), tuple(data["actions"]),
        )
        return {"action": action}
    if method == "qq/clear_group_memory":
        await clear_group_memory(data["bot"], data["group"])
        return {}
    if method == "qq/credentials":
        return {"flagged": contains_private_credentials(data["prompt"])}
    return await _quota(method, data, snapshot)


async def _quota(method, data, config):
    if method == "quota/limit":
        return {"limit": config.QQ_WEEKLY_USD_LIMIT}
    if method in {"quota/remaining", "quota/claim"} and not config.QQ_WEEKLY_USD_LIMIT:
        return {"remaining": None} if method == "quota/remaining" else {}
    if method == "quota/remaining":
        return {"remaining": str(await WeeklyBudget(data["user"], config.QQ_WEEKLY_USD_LIMIT).remaining())}
    if method == "quota/claim":
        claim = await WeeklyBudget(data["user"], config.QQ_WEEKLY_USD_LIMIT).claim_warning()
        if not claim:
            return {}
        token = uuid4().hex
        _releases[token] = claim.release
        asyncio.get_running_loop().call_later(1800, _releases.pop, token, None)
        return {"token": token, "remaining": str(claim.remaining), "limit": str(claim.limit)}
    if method == "quota/release":
        await _releases.pop(data["token"])()
        return {}
    raise ValueError("Unknown operation")
