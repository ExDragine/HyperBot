"""Resolve persisted handler identifiers only in the scheduler host."""

import importlib

from core.contracts.tasks import DeliveryLease, TaskClaim, TaskRunResult
from core.infrastructure.configs import RuntimeConfig, config_scope, current_config


class HandlerDispatcher:
    def __init__(self, lease: DeliveryLease, config: RuntimeConfig | None = None):
        self.config = config or current_config()
        self.lease = lease

    def _load_handler(self, module_name: str, function_name: str):
        return getattr(importlib.import_module(module_name), function_name)

    async def __call__(self, claim: TaskClaim) -> TaskRunResult:
        with config_scope(self.config):
            return await self._dispatch(claim)

    async def _dispatch(self, claim: TaskClaim) -> TaskRunResult:
        handler = self._load_handler(claim.handler_module, claim.handler_function)
        if not claim.is_agent:
            if claim.handler_module in {"plugins.clockwork.task_handlers", "core.adapters.news.scheduler"}:
                return await handler(job_id=claim.job_id, group_ids=claim.groups)
            return await handler(job_id=claim.job_id)
        return await handler(
            job_id=claim.job_id, claim_token=claim.token, bot_user_id=claim.bot_user_id,
            manager=self.lease, metadata=claim.metadata,
        )
