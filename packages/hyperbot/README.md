# HyperBot SDK

An embeddable Python 3.11+ SDK for durable agent tasks, consent-based learning and independent evidence review. Model runs use Pydantic AI Slim and Pydantic AI Harness with Pydantic 2. No bot framework, Node process or model account is required.

Use `from hyperbot import Atlas, GroupAgent`. Atlas handles individual tasks and explicit work requested by GroupAgent. The `HyperBot` runtime coordinates Atlas with learning, independent review and delivery. The QQ application that embeds this SDK is called **HyperBot QQ**.

## Install

From the SDK directory, run `pip install .` or install the local wheel. The base install includes Pydantic Evals for independent workflow replays. Install `pip install ".[apps]"` for the optional Harness GitHub and Google Workspace readers. Add other optional dependencies with `pip install ".[openai]"`, `pip install ".[postgres]"` or `pip install ".[all]"`. Public registry publication is pending.

Install `pip install ".[advanced]"` for Monty code execution, workflow coordination, prompt injection detection and sandboxed skill evaluations. See [advanced runs and SkillLab](docs/api.md#advanced-runs-and-skilllab). The SDK enables these capabilities only when requested by the host.

See [persistent automation](docs/automation.md#persistent-runs) and the [offline two-role example](examples/agent_runs.py) for resumable workflows, scheduled events, report handoff, and explicit approval.

## Long-term goals

Use `atlas.goals` with a durable Atlas store. The host authorizes `goal_read` and `goal_manage` separately from task inspection, submission and delegation. Use `GoalPlan` and `GoalReview` from `hyperbot.goals` as Pydantic AI structured outputs. The review callback receives the goal and a mapping of linked task IDs to tasks. Keep the model input limited to the necessary evidence.

```python
from hyperbot.goals import GoalPlan, Milestone

goals = atlas.goals
plan = GoalPlan(milestones=[Milestone(name="Release", criterion="Owner verifies the release notes")])
draft = await goals.draft(access, "Release notes", plan)
# On explicit owner confirmation
await goals.manage(access, draft.id, "confirm")
review, offer = await goals.review(access, draft.id, evaluate)
```

Show the proposal to the owner. Only after approval call `goals.execute(access, draft.id, offer.id)`. This atomically consumes the offer and links one unscoped background task. The host must restrict that runner to offline processing. Alternatively use `goals.link(access, draft.id, task_id)`. Fetch current evidence through `goals.view`. Record explicit owner acceptance with `goals.accept(access, draft.id, 1, task_id)`, then confirm final completion with `goals.manage(access, draft.id, "complete")`. See the [executable tests](tests/test_goals.py).

### Recurring goal reviews

For an active goal, set a per-owner calendar and let the host call `atlas.goals.tick` from its existing poll loop. A fixed offset is in minutes from UTC. Omit `weekday` for daily reviews.

```python
from hyperbot.goals import ReviewSchedule

await goals.schedule(access, draft.id, ReviewSchedule(at=9 * 60, weekday=0, offset=480))
# In the worker, evaluate returns GoalReview and render returns an owner-facing string.
await goals.tick(access, evaluate, render)
```

The worker needs `goal_read`, `goal_review` and inspection of linked tasks. It does not need permission to grant work. One pass leases at most one due goal. The SDK checks the snapshot again before persisting the report, next calendar time and rate-limited Atlas notification together. Deliver through the normal inbox. Reports never accept milestones or enqueue execution. On owner request, `goals.review(access, key, evaluate, reuse=True)` can issue a short-lived proposal from an unchanged scheduled report under 24 hours old. Disable with `goals.schedule(access, key, None)`.

### Event-driven plans

Call `await goals.watch(access, key, [])` on owner opt-in to track linked tasks and milestone acceptance. Pass exact topics such as `["hook.ci"]` to also receive authenticated signals through `Routines.publish` in the same owner store. Use `await goals.update(access, key, event_id, text)` for an explicit owner update. Pass `None` to `watch` to clear pending events and stop watching.

Use the same `goals.tick` loop. For watched goals, have the evaluator return `GoalReplan` from `hyperbot.goals` as a Pydantic AI structured output. Include `goal.events`, the last report's adjustment and bounded evidence from the linked tasks. Only when `goal.can_ignore` is true may the evaluator return an irrelevant adjustment with empty steps and candidates. The SDK coalesces events for 30 seconds, enforces a 15-minute cooldown between event reviews and rechecks pending event IDs before committing.

Each adjustment uses Pydantic AI Harness `PlanItem` steps with pending or blocked status and dependencies on earlier steps. Candidates reference one-based steps. Display the saved goal revision and candidate numbers from `goal.latest(tasks)`. On explicit selection, `await goals.choose(access, key, revision, number)` returns an offline offer for inspection. Only a separate approval may call `goals.execute`. Incoming changes invalidate previews. See [the restart and concurrent update tests](tests/test_goals.py).

### Portfolio scheduling

`await atlas.portfolio.view(access)` ranks active goals even without an execution grant. The score combines owner weights, time to deadline, risk, waiting time, estimated candidate impact and today's usage. Positive quotas apply only to the exact milestones displayed at approval. A zero quota keeps a goal advisory.

```python
from hyperbot.portfolio import Allocation, PortfolioPolicy

policy = PortfolioPolicy(
    allocations=[
        Allocation(goal_id=prototype_id, weight=5, daily_tasks=2),
        Allocation(goal_id=report_id, weight=3, daily_tasks=1),
    ],
    days=7,
    daily_tasks=2,
    daily_requests=8,
    requests_per_task=4,
)
binding, goals = await atlas.portfolio.preview(access, policy)
# Display the complete policy and current criteria. Only after explicit owner approval
await atlas.portfolio.configure(access, policy, expected=binding)
```

Keep `portfolio_manage` restricted to the owner's approved call. To revoke, preview and configure with `None`. Run `portfolio.maintain` before executing queued work and `portfolio.dispatch` after `goals.tick`. The worker needs `goal_dispatch_check` for cleanup and `goal_dispatch` for a matching owner, goal and live grant. Permit `submit` and `grant` only for that dispatch's task ID. Use a Pydantic AI Harness with an isolated offline runner. The SDK constrains native `UsageLimits` and charges requests in the same transaction as the durable Harness counter. Review and verification calls have separate budgets.

The dispatcher rechecks ranking, evidence and capacity under the owner write lock. Automatic tasks default to offline work, use the economy route and expire no later than the plan or grant. Withdrawal fences running tasks and leaves manual tasks intact. See [portfolio tests](tests/test_portfolio.py).

### Scoped goal tools

Use `Allocation(resources=GoalResources(...))` from `hyperbot.goal_events` to specify exact `pages`, `read_files`, `write_files`, `read_apps` and `post_apps`. App grants require a host-resolved mapping from each alias to its configuration fingerprint. Supply it as `bindings=` to both `preview` and `configure`, resolving it again when the owner confirms. Keep credentials outside the policy.

The reviewer receives `goal.resources`. A `Candidate(kind="tool", resources=...)` must request a nonempty subset. Use a hosted Harness and install only the tools and resources in `turn.row["automatic"]["resources"]`. The derived `AgentRun.scopes` alone cannot authorize a general workspace, web or connector runner. Recheck the lease and connector fingerprint before dispatch. Use `turn.perform` with an external or destructive `ActionPolicy` for writes. Pydantic AI pauses with `ApprovalRequired` and Atlas resumes the exact call through `DeferredToolResults`. Keep the owner preview intact and collect the decision from a trusted channel. Recent portfolio entries include operation receipts. Treat `uncertain` as requiring reconciliation. See the [QQ implementation](../../plugins/agent/private_goal_execution.py) and [host tests](../../test/plugins/agent_private_test.py).

### Learning from goal outcomes

Atlas derives goal-local statistics from up to 24 current task records. The calculation uses observed outcomes, acceptance, explicit feedback and the Harness request meter. It never invokes a model or retries an action to measure quality. Use `goal.insights` as untrusted context for your existing structured review. Filter free-text notes before including them in a model prompt. The QQ host uses the Harness `ArtifactScanner`.

```python
from hyperbot.goal_learning import GoalFeedback

goal, tasks = await atlas.goals.view(access, goal_id)
rating = GoalFeedback(rating="unhelpful", note="Check the source dates first")
# Preview the exact linked task and feedback, then obtain the owner's approval.
await atlas.goals.feedback(access, goal_id, task_id, rating, expected=goal.snapshot(tasks))
goal, tasks = await atlas.goals.view(access, goal_id)
print(goal.insights.get("strategies", {}))
```

Pass `None` to clear a rating. Use `goals.adapt(access, goal_id, False, expected=...)` to suspend adaptation without losing feedback. The reviewer may set `Candidate.strategy` and mark subsequent candidates with `alternative=True` only when interchangeable with the first option. Atlas compares alternatives within the same step and impact, preserving owner decisions and write approvals. The host records actual reads in the task history using `turn.record`. No credit is given for merely granting access to a resource. Submission caps are still enforced through the existing durable counters and Pydantic AI `UsageLimits`.

### Reusing verified methods across goals

`atlas.goal_skills` groups owner-endorsed, verified tasks by strategy and observed tool order. It uses the existing `hyperbot.learning.skills.Method` schema, artifact scanner and matcher. Provide separate structured callbacks for composition and source verification. The latter returns a `hyperbot.goal_skills.SkillCheck` with a verdict and three synthetic target descriptions. Only that check sees masked excerpts of the original outcomes. Pydantic Evals checks matching, exclusions and missing tool capabilities without replaying any calls.

```python
book = atlas.goal_skills
catalog = await book.catalog(access)
# Choose 1–4 task IDs from one pattern with the owner.
draft = await book.propose(access, task_ids, compose=compose_method, verify=check_method)
binding, preview = await book.preview(access, draft["id"])
if await owner_approves(preview):
    await book.decide(access, draft["id"], activate=True, expected=binding)
```

Use a fresh preview and `activate=False` for removal. Drafts and active methods share the owner's transaction with tasks. Changes to source feedback, deleted evidence and source opt-out invalidate dependent skills. Separate counts under `catalog["skills"][i]["transfers"]` track outcomes in other goals. A transfer cannot become another training example.

The reviewer receives applicable methods in `goal.skills`. It can set `Candidate.skill_id` on a matching strategy and resource subset. Use a hosted Harness for bound tasks. Resolve `await hyperbot.goal_skills.execution_method(turn)` and enforce the next step through both Pydantic AI `Tool.prepare` and the execution handler. Record `goal_op` in task history only after a successful operation. The Harness passes the method in `acceptance` to the verifier and checks the full tool order before completion. Keep the normal target grant, request limits and per-write approvals in force. See the [host implementation](../../plugins/agent/private_goal_execution.py) and [SDK tests](tests/test_goal_skills.py).

## Group conversations

[GroupAgent](docs/groups.md) routes questions to your existing Pydantic AI agent with a public channel profile, memory and topic context. Opt into owner-bound Atlas tasks for explicit work. Try the [offline two-member example](examples/group_agent.py).

## Inline foreground chat

For a hosted Harness, give each turn a fresh `InlineChatStore(access.owner)` from `hyperbot.atlas.inline` and call `await atlas.run_chat(access, request_id, objective)`. This skips the scheduled task queue while retaining execution guards, budgets and candidate verification. The snapshot is local to one event loop. Call `save_waiting` before discarding the store if a suspended turn needs to survive a restart. Use the same runtime configuration to resume it from durable storage.

## Run an offline task

```python
import asyncio
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from hyperbot import AccessContext, Atlas, Identity


async def calculate(messages, info):
    return ModelResponse(parts=[TextPart(str(6 * 7))])


async def main():
    access = AccessContext(
        identity=Identity(realm_id="local", actor_id="reader"),
        scope_id="demo",
    )
    async with Atlas(
        authorize=lambda who, action, details: who == access,
        model=FunctionModel(calculate),
        verifier=lambda candidate: candidate["result"] == "42",
    ) as agent:
        await agent.submit(access, "job-1", "Compute 6 times 7")
        task = await agent.drain(access, "job-1")
        print(task.result)


asyncio.run(main())
```

This example uses a trusted local identity and synthetic inputs. A production host must authenticate each principal and enforce action-specific grants. Keep external operations idempotent and pass only authorized, sanitized input. Never send an unchecked draft.

For a complete offline run, use `uv run python examples/full_runtime.py`. It wires `HyperBot.from_models` to a local task model, an independent verifier and reviewer, a learning model, an evidence reader and a simulated delivery channel. For a provider-backed run, see the [OpenAI-compatible factory](examples/openai_compatible.py). The main model needs tool support.

## Choose an integration

| Entry point | Use | Example |
| --- | --- | --- |
| Atlas | Plan, ask, delegate, persist and resume work | [Delegation](examples/multi_agent.py), [background tasks](examples/background_task.py) |
| ChatSession | Continue a Pydantic AI conversation, stage a candidate and reopen SQLite | [Sessions](examples/sessions.py), [storage and access](docs/api.md#sessions) |
| GroupAgent | Answer channel questions and start explicit Atlas tasks | [Group conversations](examples/group_agent.py) |
| ContinuousLearning | Recall preferences and evaluate reusable methods | [Skill lifecycle](examples/skill_lifecycle.py) |
| ResearchSupervisor | Verify evidence and bind approval to the exact output | [Evidence digest](examples/supervised_research.py) |
| HyperBot | Coordinate execution, one repair and optional delivery | [Full runtime](examples/full_runtime.py) |
| Pydantic AI host | Add read-only preferences, skills and an output guardrail per run | [Harness integration](examples/host_harness.py) |
| Routines | Approve recurring work, watch a source or ingest a trusted event | [Offline event to inbox](examples/routines.py) |
| ProjectTeam, Computer | Persist project notes, approve exact page reads and disposable Python jobs | [Host contracts](docs/automation.md) |
| Library, Experiments | Version documents and datasets, evaluate workflows and roll back | [Private work products](examples/library.py) |
| ActionPolicy, DockerSession | Check task scopes and run approved commands in an isolated environment | [Approval and host requirements](docs/automation.md) |
| Existing host | Keep the existing agent and delivery channel | [Host integration](examples/existing_agent.py) |

Use SQLiteStore with a dedicated directory for restart recovery. In-memory storage is the default. Data is unencrypted. The caller owns externally supplied stores and must close them. Automatic learning, shared releases and external delivery require explicit configuration.

See the [API guide](docs/api.md), [Chinese design guide](docs/design.md) and [migration matrix](docs/parity.md).

## Development

```sh
uv sync --locked --all-extras
uv run --no-sync pytest
uv run --no-sync ruff check .
uv run --no-sync ty check src
uv build --no-sources
uv run --no-sync python scripts/check_dist.py
```

Set HYPERBOT_TEST_DSN only for a dedicated PostgreSQL test database. The distribution check installs the wheel and source archive in separate temporary environments and runs the examples.
