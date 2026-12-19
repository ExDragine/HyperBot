"""Run bounded serial evaluations. Never promote a partial report."""

from pydantic_evals import Dataset

from ..core import Denied


async def evaluate_cases(name, cases, solve, evaluator, *, time_limit=None):
    dataset = Dataset(name=name, cases=cases, evaluators=[evaluator])
    report = await dataset.evaluate(solve, progress=False, max_concurrency=1, task_timeout=time_limit)
    if len(report.cases) != len(cases) or any(
        len(case.assertions) != 1 or case.evaluator_failures for case in report.cases
    ):
        raise Denied("evaluation incomplete")
    return [(case, next(iter(case.assertions.values())).value is True) for case in report.cases]
