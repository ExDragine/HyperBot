import asyncio

from _common import access, allow, user

from hyperbot import ContinuousLearning


async def main():
    now = [1000.0]
    async with ContinuousLearning(
        authorize=allow, clock=lambda: now[0], predict=lambda x: "done" if x["method"] else "skip"
    ) as lib:
        method = dict(
            goal="Build report",
            triggers=["report"],
            exclude=["ignore"],
            inputs="data",
            steps=["sum"],
            stop="missing data",
            acceptance="total matches",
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
        expert = [dict(group=n, text="Sum values and verify totals") for n in ("first", "second")]
        skill = await lib.prepare(access, "reports", [], cases, sanitized=True, method=method, expert=expert)
        people = [user("A"), user("B")]
        key = skill["id"]
        await lib.begin_trial(
            user("reviewer"),
            key,
            dict(
                participants=[a.owner for a in people],
                criterion="ok",
                until=7000.0,
                minimum=1,
                window_hours=1,
            ),
        )
        for person in people:
            await lib.configure(person, auto=True, trials=True)
            await lib.turn(person, "report", lambda _: "done", task_id="run")
            r = (await lib.personal(person))["turns"]["run"]
            r = await lib.adopt(person, "run", r["revision"], r["sha256"])
            await lib.attest(
                person,
                user("verifier"),
                "run",
                r["revision"],
                dict(sha256=r["sha256"], case_ref="case", criterion="ok", passed=True, applied=True),
            )
        now[0] += 3601
        snapshot = await lib.inspect_skill(user("publisher"), key)
        print(snapshot["metrics"])
        await lib.publish(user("publisher"), key, snapshot["proof"], "publish-1", realm_wide=True)
        await lib.rollback(user("publisher"), key, "rollback-1")


asyncio.run(main())
