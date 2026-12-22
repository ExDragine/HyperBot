# HyperBot SDK

An embeddable Python 3.11+ SDK for durable agent tasks, consent-based learning and independent evidence review. Model runs use Pydantic AI Slim and Pydantic AI Harness with Pydantic 2. No bot framework, Node process or model account is required.

Use `from hyperbot import Atlas, GroupAgent`. Atlas handles individual tasks and explicit work requested by GroupAgent. The `HyperBot` runtime coordinates Atlas with learning, independent review and delivery. The QQ application that embeds this SDK is called **HyperBot QQ**.

## Install

From the SDK directory, run `pip install .` or install the local wheel. The base install includes Pydantic Evals for independent workflow replays. Install `pip install ".[apps]"` for the optional Harness GitHub and Google Workspace readers. Add other optional dependencies with `pip install ".[openai]"`, `pip install ".[postgres]"` or `pip install ".[all]"`. Public registry publication is pending.

Install `pip install ".[advanced]"` for Monty code execution, workflow coordination, prompt injection detection and sandboxed skill evaluations. See [advanced runs and SkillLab](docs/api.md#advanced-runs-and-skilllab). The SDK enables these capabilities only when requested by the host.

See [persistent automation](docs/automation.md#persistent-runs) and the [offline two-role example](examples/agent_runs.py) for resumable workflows, scheduled events, report handoff, and explicit approval.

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
