import pytest
from conftest import user

from hyperbot import Conflict, ContinuousLearning, Denied, Stale


async def test_memory(a, allow):
    async with ContinuousLearning(authorize=allow) as learning:
        await learning.turn(
            a, "请记住，以后给项目组写周报时按时间顺序写。", lambda x: "ok", origin="workbench"
        )
        assert (await learning.recall(a, "写周报"))[0]["value"] == "按时间顺序写"
        assert not await learning.recall(a, "这次写周报")
        assert not await learning.recall(user("one", "other"), "写周报")
        await learning.forget(a, "周报")
        assert not await learning.recall(a, "写周报")


async def test_consolidate(a, allow):
    def extract(x):
        return [dict(topic="style", value="short", quote="short", opposed="no" in x["text"])]

    async with ContinuousLearning(authorize=allow, extractor=extract) as learning:
        await learning.configure(a, auto=True)
        for task in ("a", "b", "c"):
            await learning.turn(a, "short" if task != "c" else "no short", lambda _: "ok", task_id=task)
        assert not await learning.collect(a)
        await learning.revoke(a, "c")
        (g,) = await learning.collect(a)
        await learning.decide(a, g["id"], g["proof"], True)
        assert await learning.recall(a, "hi")
        await learning.revoke(a, "a")
        assert not await learning.recall(a, "hi")


async def test_history(a, allow):
    entry = dict(owner=a.owner, text="hello", role="user", state="completed", origin="dialogue")
    async with ContinuousLearning(authorize=allow, read_log=lambda *_: entry) as learning:
        await learning.configure(a, auto=True)
        p = await learning.preview(a, "log")
        task = await learning.select_history(a, "log", p["proof"])
        entry["text"] = "changed"
        with pytest.raises(Stale):
            await learning.select_history(a, "log", p["proof"])
        await learning.collect(a)
        assert task not in (await learning.personal(a))["turns"]


async def test_withdrawal_during_extraction(a, allow):
    async def extract(_):
        await learning.revoke(a, "t")
        return []

    async with ContinuousLearning(authorize=allow, extractor=extract) as learning:
        await learning.configure(a, auto=True)
        await learning.turn(a, "test", lambda _: "ok", task_id="t")
        with pytest.raises(Stale):
            await learning.collect(a)


async def assess(learning, a, task):
    r = (await learning.personal(a))["turns"][task]
    sha = r["sha256"]
    r = await learning.adopt(a, task, r["revision"], sha)
    data = dict(sha256=sha, case_ref=task, criterion="ok", passed=True, applied=True)
    with pytest.raises(Denied):
        await learning.attest(a, a, task, r["revision"], data)
    await learning.attest(a, user("verifier"), task, r["revision"], data)


async def test_skills(a, allow, now):
    def predict(data):
        assert set(data) == {"input", "method"}
        return "done" if data["method"] else "skip"

    async with ContinuousLearning(authorize=allow, clock=lambda: now[0], predict=predict) as learning:
        await learning.configure(a, auto=True)
        sources = []
        for task in ("a", "b"):
            await learning.turn(a, "task", lambda _: "done", task_id=task)
            await assess(learning, a, task)
            sources.append(await learning.share(a, task, "sanitized sample", now[0] + 50000, sanitized=True))
        method = dict(
            goal="summary",
            triggers=["report"],
            exclude=["ignore"],
            inputs="file",
            steps=["read"],
            stop="empty",
            acceptance="ok",
        )
        cases = [
            dict(
                group=k,
                kind=k,
                input="report" if k == "positive" else "ignore",
                required=["done" if k == "positive" else "skip"],
                forbidden=["bad"],
            )
            for k in ("positive", "counter", "exclude")
        ]
        with pytest.raises(Conflict):
            await learning.prepare(a, "reports", sources, cases[:1], sanitized=True, method=method)
        c = await learning.prepare(a, "reports", sources, cases, sanitized=True, method=method)
        id = c["id"]
        reader = user("reader")
        plan = dict(
            participants=[a.owner, reader.owner],
            criterion="ok",
            until=now[0] + 10000,
            window_hours=1,
            minimum=1,
        )
        with pytest.raises(Denied):
            await learning.begin_trial(a, id, plan)
        await learning.begin_trial(user("reviewer"), id, plan)
        for actor in (reader, a):
            await learning.configure(actor, auto=True, trials=True)
            await learning.turn(actor, "report", lambda _: "done", task_id="trial")
            await assess(learning, actor, "trial")
        now[0] += 3601
        view = await learning.inspect_skill(a, id)
        assert view["metrics"]["recommendation"] == "review"
        with pytest.raises(Denied):
            await learning.publish(a, id, view["proof"], "op", realm_wide=True)
        publisher = user("publisher")
        await learning.publish(publisher, id, view["proof"], "op", realm_wide=True)
        assert await learning.methods(reader, "report", "dialogue", "r") == [method]
        await learning.rollback(publisher, id, "op2")
        assert not await learning.methods(reader, "report", "dialogue", "r")
        await learning.revoke(a, "a")
        assert not (await learning.inspect_skill(a, id))["valid"]
