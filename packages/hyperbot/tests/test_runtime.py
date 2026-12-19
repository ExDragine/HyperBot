from types import SimpleNamespace

import pytest

from hyperbot import (
    Atlas,
    ContinuousLearning,
    Denied,
    HyperBot,
    Receipt,
    ResearchSupervisor,
    SQLiteStore,
)
from hyperbot.adapters.functions import FunctionDelivery
from hyperbot.adapters.openai import OpenAIModel

rule = dict(id="count", source="db", version="1", range="all")
fact = dict(source="db", version="1", range="all", complete=True, status="verified", ref="row", summary="42")


def runtime(db, reader, allow, channel=None):
    return HyperBot(
        storage=db,
        authorize=allow,
        agent=Atlas(executor=lambda _: "42", verifier=allow),
        supervisor=ResearchSupervisor(
            readers={"count": reader},
            reviewer=lambda packet: dict(
                passed=packet["phase"] != "final" or packet["candidate"]["text"] == "42"
            ),
        ),
        learning=ContinuousLearning(),
        delivery=channel,
    )


async def test_repair_and_delivery(a, allow):
    calls = []
    channel = FunctionDelivery(lambda text, key: Receipt(key=key, confirmed=True))
    async with runtime(None, lambda r: calls.append(r) or fact, allow) as bot:
        await bot.learning.configure(a, auto=True)
        result = await bot.run(access=a, request_id="one", objective="count", evidence=[rule])
        assert result.candidate == "42" and result.delivery == "ready"
        with pytest.raises(Denied):
            await bot.commit(a, result.model_copy(update={"candidate": "43"}), channel)
        final = await bot.commit(a, result, channel)
        assert final.delivery == "delivered" and final.learning == "recorded"
        assert len(calls) == 1


async def test_missing_once_across_restart(a, allow, tmp_path):
    calls = []
    for _ in range(2):
        async with SQLiteStore(tmp_path) as db, runtime(db, lambda r: calls.append(r) or None, allow) as bot:
            result = await bot.run(access=a, request_id="one", objective="count", evidence=[rule])
            assert (
                result.delivery == "paused"
                and result.candidate is None
                and result.review.missing == ["count"]
            )
    assert len(calls) == 1


async def test_unknown_delivery(a, allow, tmp_path):
    sent = []

    def lose(text, key):
        sent.append(key)
        raise TimeoutError

    channel = FunctionDelivery(lose, lambda key: Receipt(key=key, confirmed=True))
    for expected in ("unconfirmed", "delivered"):
        async with SQLiteStore(tmp_path) as db, runtime(db, lambda r: fact, allow, channel) as bot:
            result = await bot.run(access=a, request_id="one", objective="count", evidence=[rule])
            assert result.delivery == expected
    assert len(sent) == 1


async def test_background_restart(a, allow, tmp_path):
    import time

    sent = []
    channel = FunctionDelivery(lambda body, key: sent.append(body) or Receipt(key=key, confirmed=True))
    async with SQLiteStore(tmp_path) as db, runtime(db, lambda r: fact, allow, channel) as bot:
        key = await bot.submit(
            access=a, request_id="bg", objective="count", evidence=[rule], deadline=time.time() + 600
        )
        assert (await bot.jobs(a))[key]["state"] == "queued" and not sent
    async with SQLiteStore(tmp_path) as db, runtime(db, lambda r: fact, allow, channel) as bot:
        (result,) = await bot.drain(a)
        assert result.delivery == "delivered" and sent == ["42"]
        assert not await bot.drain(a)
        assert (await bot.jobs(a))[key]["state"] == "delivered"


async def test_job_revocation(a, allow):
    import time

    async with runtime(None, lambda r: fact, allow) as bot:
        key = await bot.submit(
            access=a, request_id="bg", objective="count", evidence=[rule], deadline=time.time() + 600
        )
        await bot.cancel_job(a, key)
        assert not await bot.drain(a)
        assert (await bot.jobs(a))[key]["state"] == "cancelled"


async def test_provider():
    import pytest

    pytest.importorskip("openai")

    class Fake:
        def __init__(self, **kw):
            assert kw["max_retries"] == 0
            self.base_url = "https://model.invalid/v1"
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def create(self, **kwargs):
            from openai.types.chat import ChatCompletion

            assert [m["role"] for m in kwargs["messages"]].count("user") == 1
            assert not isinstance(kwargs.get("tools"), list)
            return ChatCompletion.model_validate(
                dict(
                    id="test",
                    object="chat.completion",
                    created=0,
                    model="demo",
                    choices=[
                        dict(
                            index=0,
                            finish_reason="stop",
                            message=dict(role="assistant", content='{"passed":true}'),
                        )
                    ],
                )
            )

    adapter = OpenAIModel(
        model="demo", base_url="https://model.invalid/v1", api_key=lambda: "local", client_factory=Fake
    )
    assert await adapter.callback("verifier")({"result": "42"}) is True
