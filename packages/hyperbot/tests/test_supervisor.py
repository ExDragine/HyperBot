import pytest

from hyperbot import Conflict, Denied, ResearchSupervisor, Stale
from hyperbot.supervisor.models import gate_batch

rule = dict(id="count", source="db", version="v1", range="all")
goal = dict(id="test", text="how many?", requires=["count"])
fact = dict(source="db", version="v1", range="all", complete=True, status="verified", ref="r", summary="42")


@pytest.mark.parametrize(
    "change",
    [
        {"version": "v2"},
        {"range": "partial"},
        {"source": "other"},
        {"complete": False},
        {"simulated": True},
        {"status": "revoked"},
        {"ref": ""},
        {"summary": ""},
    ],
)
async def test_bad_fact(a, allow, change):
    async with ResearchSupervisor(authorize=allow, readers={"count": lambda _: fact | change}) as s:
        session = await s.open(a, goal, [rule])
        await session.collect()
        assert not (await session.check("42")).allowed
        assert (await session.progress())["missing"] == ["count"]


async def test_review(a, allow):
    async with ResearchSupervisor(authorize=allow, readers={"count": lambda _: fact}) as s:
        session = await s.open(a, goal, [rule])
        assert (await session.check("42")).code == "EVIDENCE_MISSING"
        await session.collect()
        text = await session.summarize()
        v = await session.check(text)
        assert v.allowed
        with pytest.raises(Denied):
            await session.commit("43", v.permit, "op")
        assert (await session.commit(text, v.permit, "op")).confirmed
        await session.append("goal-change", {})
        with pytest.raises(Denied):
            await session.commit(text, v.permit, "op2")
        newer = await s.open(a, goal | {"revision": 2}, [rule])
        with pytest.raises(Stale):
            await session.progress()
        assert (await newer.progress())["missing"] == ["count"]


@pytest.mark.parametrize("limit", [None, 8192])
async def test_review_input_override_checks_the_whole_packet_and_binds_exact_content(a, allow, limit):
    packets = []

    def reviewer(packet):
        packets.append(packet)
        return {"passed": True}

    async with ResearchSupervisor(
        authorize=allow,
        readers={"count": lambda _: fact},
        reviewer=reviewer,
        count_tokens=len,
        review_input_limit=limit,
    ) as host:
        session = await host.open(a, goal | {"text": "q" * 1500}, [rule])
        await session.collect()
        answer = "a" * 3200
        verdict = await session.check(answer)
        if limit is None:
            assert verdict.code == "INPUT_LIMIT" and not packets and not verdict.permit
            return
        assert verdict.allowed and [p["phase"] for p in packets] == ["initial", "final"]
        assert packets[-1]["candidate"]["text"] == answer
        assert packets[-1]["facts"]["count"]["summary"] == "42"
        with pytest.raises(Denied):
            await session.commit(answer[:-1], verdict.permit, "op")
        assert (await session.check(answer + "!")).code == "BUDGET_EXHAUSTED"


@pytest.mark.parametrize("limit", [False, 0, -1, 1.5])
def test_invalid_review_input_limits(limit):
    with pytest.raises(ValueError, match="review_input_limit"):
        ResearchSupervisor(review_input_limit=limit)


async def test_events(a, allow):
    async with ResearchSupervisor(authorize=allow) as s:
        x = await s.open(a, goal, [rule])
        seq = await x.append("call", dict(key="count", call_id="x"))
        assert (await x.check("42")).code == "EVIDENCE_PENDING"
        with pytest.raises(Conflict):
            await x.append("result", dict(call_id="x", call_seq=seq + 1, ok=True))
        await x.append("result", dict(call_id="x", call_seq=seq, ok=True), receipt=lambda *_: fact)
        assert (await x.check(await x.summarize())).allowed
        for kinds in (["read", "write"], ["report", "write"], ["bad"]):
            with pytest.raises(Conflict):
                gate_batch(kinds)


async def test_journal(a, allow):
    class Journal:
        rows = [
            dict(seq=0, type="call", data=dict(call_id="x")),
            dict(seq=1, type="result", data=dict(call_id="x", call_seq=0, ok=True)),
        ]
        seq = 2

        async def read_events(self, start, end):
            return self.rows[start:end]

    async with ResearchSupervisor(authorize=allow) as s:
        x = await s.open(a, goal, [rule])
        j = Journal()
        x.attach(j, allow, lambda *_: fact, classify=lambda _: "count")
        await x.sync()
        v = await x.check(await x.summarize())
        assert v.allowed
        j.rows[1]["data"]["ok"] = False
        with pytest.raises(Stale):
            await x.commit("42", v.permit, "op")


async def test_dependent_fact(a, allow):
    r2 = rule | {"id": "after", "depends_on": ["count"]}
    async with ResearchSupervisor(
        authorize=allow, readers={"count": lambda _: fact, "after": lambda _: fact}
    ) as s:
        x = await s.open(a, goal | {"requires": ["after"]}, [r2, rule])
        await x.collect()
        assert not (await x.progress())["missing"]
        s.readers["count"] = lambda _: fact | {"summary": "43"}
        await x.collect(["count"])
        assert (await x.progress())["missing"] == ["after"]


async def test_simple(a, allow):
    async with ResearchSupervisor(authorize=allow) as s:
        session = await s.open(a, dict(id="chat", text="hi", simple=True))
        sent = []
        await session.stream_simple(["hi"], sent.append)
        assert sent == ["hi"]
        assert (await session.check("hi")).allowed
        assert not (await session.check("hi", "write")).allowed


async def test_replay(a, allow):
    async with ResearchSupervisor(authorize=allow) as s:
        vals = await s.benchmark_replay(
            a,
            [
                dict(
                    expected=False,
                    input=dict(objective=goal, catalog=[rule], events=[], candidate="42", receipt=allow),
                )
            ],
        )
        assert vals["correct"] == 1
