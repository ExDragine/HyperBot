# ruff: noqa: S101

"""Shared stubs for the plugin tests.

Only stand-ins with a single, unambiguous meaning live here.  Fakes whose
behaviour differs per test (a send that raises, a no-op send, a recorded
delivery target) stay inline in the test that needs them so the difference
stays visible at the call site.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def scripted_acp():
    """Let offline model spies observe both ACP endpoints without spawning a child."""
    from acp.experimental.v2 import schema

    from core.bridge.client import AcpClient, AcpRuntime
    from core.bridge.wire import META
    from core.bridge.worker import HarnessAgent
    from plugins.agent.handlers import milky_services

    class ScriptedProcess(AcpClient):
        async def connection(self):
            if self.conn is None:
                self.conn = HarnessAgent()
                self.conn.on_connect(self.host)
                await self.conn.initialize(protocol_version=2, capabilities=schema.ClientCapabilities(field_meta={META: True}))
            return self.conn, self.host

    return AcpRuntime(milky_services, client=ScriptedProcess())


@pytest.fixture
def unimessage_text_sends(monkeypatch: pytest.MonkeyPatch):
    """Install a ``UniMessage`` stand-in that records the text it is asked to send.

    ``install(module)`` swaps ``module.UniMessage`` for a stub whose
    ``.text(value).send()`` appends ``value`` to the returned list, i.e. the
    user-visible output the toolbox tests assert on.
    """

    def install(module) -> list[str]:
        sent: list[str] = []

        class DummyMessage:
            def __init__(self, text: str) -> None:
                self.text = text

            async def send(self, *_args, **_kwargs) -> None:
                sent.append(self.text)

        class DummyUniMessage:
            @classmethod
            def text(cls, text: str) -> DummyMessage:
                return DummyMessage(text)

        monkeypatch.setattr(module, "UniMessage", DummyUniMessage)
        return sent

    return install


@pytest.fixture
def command_card_texts(monkeypatch):
    """Capture the actual A2UI pages emitted by a matcher, before Chromium opens."""
    from core.adapters.milky import command_cards

    sent = []

    async def capture(surface):
        assert any(node["component"] == "Card" for node in surface.message()["createSurface"]["components"])
        sent.append(surface.text())

    monkeypatch.setattr(command_cards, "send_card_page", capture)
    return sent
