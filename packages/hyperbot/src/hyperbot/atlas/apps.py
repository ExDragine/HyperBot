"""Invoke one operator-bound read through a native Harness toolset, never the whole service."""

from typing import Literal

from pydantic import Field, JsonValue
from pydantic_ai import RunContext

from ..core import Denied, Model, canonical


class NativeRead(Model):
    service: Literal["github", "gmail", "calendar"]
    tool: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    arguments: dict[str, JsonValue] = Field(default_factory=dict)

    def capability(self, token):
        if not token or not token.strip() or token == "oauth":
            raise Denied("missing service token")
        if self.service == "github":
            from pydantic_ai_harness.github import GitHub

            return GitHub(auth=token, read_only=True, include_instructions=False)
        from pydantic_ai_harness.google_workspace import GoogleWorkspace

        return GoogleWorkspace(
            services=[self.service], auth=token, read_only=True, include_instructions=False
        )

    async def read(self, ctx: RunContext, token: str, *, check):
        """Call only a readOnlyHint tool with the bound arguments. Recheck consent after discovery."""
        await check()
        cap = self.capability(token)
        prepared = await cap.get_toolset().for_run(ctx)
        async with prepared:
            tools = await prepared.for_run_step(ctx)
            target = (await tools.get_tools(ctx)).get(self.tool)
            if target is None:
                raise Denied("read tool unavailable")
            args = target.args_validator.validate_python(self.arguments)
            await check()
            value = await tools.call_tool(self.tool, args, ctx, target)
        await check()
        text = value if isinstance(value, str) else canonical(value)
        if len(text) > 12000 or token in text:
            raise Denied("unsafe service response")
        return text
