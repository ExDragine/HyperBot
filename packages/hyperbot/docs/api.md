# Python API

Use async context managers for services. Session binding is synchronous. Operations that read or change storage are asynchronous. Timestamps use Unix seconds. The public types live in hyperbot.core and the three subpackages. Protocol implementations may use async functions or ordinary functions where a callback is requested.

## Access and extension points

Create Identity with realm_id and actor_id, then AccessContext with identity, scope_id and optional expires_at and credential. Never accept these fields from a model. The authorization callback receives the access context, an action and a details dictionary. Missing or non-True authorization denies access.

| Action group | Examples of requested actions |
| --- | --- |
| Execution | run, schedule, submit, grant, claim, execute, execute_grant, assess, delegate, read, candidate |
| Control | inspect, list, pause, resume, renew_budget, answer, cancel, remove, revoke |
| Follow-up | follow, follow_grant, follow_run, observe, inbox, notify |
| Learning | private, history, share, review, trial, inspect_skill, release, attest |
| Review and delivery | audit, evidence, deliver |

Use a strict allowlist. The host must bind delegated grants to the exact task, request signature and expiration. Returning True unconditionally is suitable only for synthetic examples. Denied, Conflict, Stale and Unconfirmed represent authorization, incompatible operations, stale versions and uncertain effects.

## Sessions

For an actor's private transcript, bind `chat = atlas.session(access, thread="default")`. The account, scope, actor and thread determine its stable ID. Read and write authorization receives `session.read` and `session.write` with the thread name. Deletion requires `session.delete`. Check these in your authorization callback. Treat the backend and the access context as trusted server objects.

- `await chat.run(agent, prompt, usage_limits=limits)` loads a [native conversation](https://pydantic.dev/docs/ai/core-concepts/persistence/), calls the supplied Pydantic AI agent, then saves its result. The returned result contains cumulative usage. A limit passed to this method applies to one turn, including the default request limit. Native deferred requests survive a save. Resume through `chat.run(agent, deferred_tool_results=...)` after checking the current user's authorization.
- For review before delivery, pass `commit=False`. Call `await chat.save(result)` once the host approves the complete transcript. Discarding the candidate leaves the old revision intact. A concurrent writer raises `pydantic_ai.conversation_store.ConversationConflict`. Reconcile the delivery with the host before doing more work. The SDK never retries an external effect on conflict.
- `await chat.load()` returns the current `Conversation` or an empty one. `await chat.fork("draft")` creates another thread in the same owner scope. `await chat.delete()` removes the selected thread. For model-driven recall, include `chat.search_capability()` in `Agent(capabilities=[...])`. The native search source checks read access and only searches the bound thread. Agents can also use Harness [compaction](https://pydantic.dev/docs/ai/harness/compaction/).
- `SQLiteStore()` uses an in-memory conversation store. `SQLiteStore(directory)` lazily opens Harness SQLite in `conversations.sqlite`. Pass `conversation_store=` to supply a different [native backend](https://pydantic.dev/docs/ai/harness/conversation-store/). Saving full results can persist tool inputs, outputs and attachments. Keep store access private. See the [offline example](../examples/sessions.py).

Hosts with a delivery ledger can build a fresh `Conversation` with `chat.key.project(approved_messages)` and pass it to `Agent.run(conversation=...)`. Supply only authorized user messages and delivered text. Keep confirmation, recall and deduplication in the host transaction. No secondary store is opened. `SessionWindow` limits the model input to complete turns after reservations for current input, tools and instructions. For shared channels use [GroupAgent.session](groups.md), which projects public contributions and keeps permissions per speaker.

## Native Harness runs

`Atlas(model=..., review_model=..., authorize=...)` accepts a Pydantic AI Model instance, a provider-qualified model name with its dependencies installed, or a `PydanticAIModel` adapter. A trusted `verifier` function can replace `review_model`. Use a model that supports function tools. Pass `members={"checker": Member(model, "Check calculations")}` to enable native delegation. Members get the delegated text and independent limits. They can [ask the parent for missing input](automation.md#collaboration-and-approvals) during the same run. Keep sensitive data out of task descriptions and answers.

One tick runs `Agent.run` until completion, a user question, interruption or budget exhaustion. Use `answer` with all requested IDs and tick again. `trace` exposes the plan and `harness_usage`. Request and tool counts cover the main agent across restarts. Token counts describe the last completed main run. Independent reviews and delegated runs have separate budgets. Configure `request_limit` and `tool_limit` on Atlas. Changes to model identity or limits invalidate queued work. Bump `model_version` when the same name points to different logic.

`ContinuousLearning(model=...)` binds independent extraction, composition and evaluation calls. `await learning.capabilities(access, text, task_id)` selects read-only Memory and deferred, instruction-only method capabilities for an existing agent. It does not capture the turn. Create fresh capabilities for each run and keep `begin` and `finish` around confirmed delivery if automatic learning is enabled.

`ResearchSupervisor(model=...)` uses isolated structured review. Pass `capabilities=[session.output_guardrail()]` to a non-streaming `Agent.run`. The guard calls `review_candidate` with one authorized repair per objective revision and raises `OutputBlocked` on refusal in enforce mode. Shadow mode allows text through for observation. Always use `submit_once` or `commit` to deliver with a current permit. The guard cannot intercept side effects performed by host tools.

## Advanced runs and SkillLab

Install the `advanced` extra. Pass `advanced=AdvancedHarness()` to `Atlas(model=...)` or `Atlas(harness=...)` to add bounded Monty code, tool budgets, spend reporting, final-request guidance, context compaction, work logs, step snapshots and injection checks. A host can pass `sandbox_reads` with explicitly authorized tool names. Keep writes and approvals outside that list. The host retains responsibility for any file or network access offered by tools.

Set `AdvancedHarness(tiered_compaction=True)` to remeasure after each compaction tier. The target is 70% of the supplied input window, or 42,000 tokens if unknown. A provider overflow triggers more aggressive clearing of repeatable reads before the SDK retries. If the only eligible return is a successful text read over 4,096 characters, its history copy keeps the first and last 1,024 characters with a truncation marker. Only add repeatable, non-sensitive queries to `compact_reads`.

Supply `AdvancedHarness(basic=basic_model, expert=expert_model, decision=decision_model, judged_tools=("send",))` with Pydantic AI model instances for advisor calls, peer messaging, dynamic workflows, model routing and a pre-execution judge. The router chooses the model for each workflow agent. The main model remains under host control. Offline tasks receive no workflow members, advisors or extra sandbox reads. Consider the independent cost of each sub-run. A caller can set per-run `token_limit` and `usd_limit`. A currency budget requires a priced model.

For a hosted turn, pass `context={"plan_first": True}` to submit for a read-only planning pass. Only submit the answer `{"hyperbot_plan_approval": "批准"}` after authenticated user approval of the plan. Cancel on refusal. The host must disable any provider-managed side effects during planning. The task log and persistent step database may contain sensitive data. Restrict access to the store. Recovery rebuilds the agent and exposes checkpoint information and log retrieval. External writes still require idempotency at the destination.

`SkillLab` accepts the same storage and authorization as the other components. Implement `private`, `propose_skill`, `manage_skill` and `use_skill` grants. Call `propose(access, goal, compose=..., challenge=..., verify=...)`. The independent challenge callback returns a `Challenge` with normal, boundary and invalid cases. The composer returns a `Program` with a `Method` and a pure `solve(text)` function. See `hyperbot.learning.lab` for the schemas. Monty runs each case in isolation. Pydantic Evals checks exact output before the verifier sees the proposal. Call `decide(access, key, True)` on owner approval. Use `recall` to match approved skills, `run` to execute one and `decide(access, key, False)` to remove it. Automatic proposals also require `configure(access, True)`. These private programs never grant host tool access or publish to the shared catalog.

## Host callbacks and task management

Use `Atlas(harness=run, verifier=verify, authorize=authorize)` when the host supplies model routing, workspace, tools and middleware. The async callback receives a HarnessTurn. Call `await turn.run_agent(model, prompt, instructions=..., deps=..., tools=..., toolsets=..., capabilities=..., workspace=...)` once. The SDK installs Planning, ask_user and budget checks. Return None when `turn.questions` is populated. Otherwise return the exact candidate string that the independent verifier should check. Register allowed subagent names in `members` and supply the corresponding SubAgents capability. Use a separate restricted callback for delegated offline work.

By default, `await atlas.resume(access, task_id)` keeps the remaining budget. Pass `expected_revision=task.revision` to reject a stale continuation without renewing that budget. For an explicit owner command to continue a paused or blocked hosted chat or ordinary background task, pass `renewal_id=command_id, expected_revision=task.revision`. This requires both `resume` and `renew_budget` authorization. Bind the latter to the authenticated command, task and owner. The guard receives `task_id`, `revision` and `request_id=digest(access.owner, task_id, command_id)`. Reusing the same command or a stale revision raises a conflict. A task that failed with `step budget` can also use this explicit recovery path.

Each accepted command records the queued revision and cumulative counters in `trace()["budget_rounds"]` in the same transaction as the resume. The main agent receives one full request and tool allowance. Unused capacity expires. `Task.calls` and `harness_usage` stay cumulative. Existing checkpoints, effect reservations, daily limits, expiry and verification still apply. Answers and automatic retries never start a new round.

For transient conversations, call `await agent.save_waiting(access, task_id, storage)` after a waiting tick to copy its checkpoint into durable storage. Resume with the same model version, limits and members. Before executing a host write tool, call `await turn.reserve_effect(name, arguments)` with its JSON arguments. A later attempt after suspension rejects the same name and argument digest. The host still owns authorization and external idempotency. Use `flush(access, message_id)` to hand off one eligible notification at a time.

`Atlas(planner=..., verifier=..., authorize=...)` accepts a planner returning a discriminated instruction. Supply executor instead for a one-shot text agent. The verifier receives a task snapshot with result and must return True. Model callbacks must not cause side effects.

| Instruction | Fields |
| --- | --- |
| plan | steps containing nonempty strings |
| advance | note for the next step |
| ask | questions with id, question and optional options |
| read | tool, arguments, reason |
| delegate | jobs with member and task |
| blocked | reason |
| finish | result |

Use submit(access, request_id, objective), tick for one step or drain for bounded work. Set delegated=True and deadline for offline work. Use start to poll the same authenticated scope. The task object exposes status, revision, calls, steps, notes, questions, answers, history and result. Use list, get, trace, answer, pause, resume, cancel, revoke and remove for management. notify accepts none, attention or all. Set delivery_at for a scheduled notice. messages, mark_read, locate and flush manage notifications.

report takes task_id, conversation_id, text and an optional decision. Default observe records decisions. In suggest mode map tool names to read-only functions accepting arguments and a stable key. Return key, status (succeeded or failed) and summary. Provide lookup(tool, key) for reconciliation. Callback members receive isolated task history and a stable key.

Use chat for common Chinese calendar expressions or preview for a structured once, deadline, review or watch rule. Confirm with conversation, draft id and signature. revise accepts pause, resume or withdraw. To reschedule, preview with replace and confirm the new draft. Supply observe snapshots with monotonic versions and call pulse from a trusted clock.

## Learning

`ContinuousLearning` exposes configure, begin, finish, turn, remember, recall, forget, personal, collect, suggestions, decide and revoke. turn expects a responder accepting task_id, text, preferences and skills in a dictionary and returning delivered text or bytes. The extractor returns a list of Signal objects or equivalent dictionaries with topic, value, quote, optional terms and opposed. Run collect explicitly or schedule it with start. Preview external history with preview before select_history.

Use feedback for exposure, adopt for actual use, attest with a different verified identity and an Assessment, and withdraw to revoke an assessment. Use refresh to recheck an external receipt. The SHA-256 refers to the original delivered bytes. share requires sanitized text and an explicit expiration. prepare generates a candidate from authorized sources or expert samples and runs held-out comparisons. begin_trial accepts a TrialPlan with participant owner digests. inspect_skill returns the proof, metrics and state. publish requires an independent publisher, the current proof, operation ID and explicit realm_wide=True. Use stop, rollback and reconcile as appropriate. See examples/skill_lifecycle.py for the full sequence.

## Review

`ResearchSupervisor.open(access, objective, catalog)` returns a session bound to one objective revision. A newer session takes ownership. Supply Rule records and trusted readers keyed by rule ID. Each reader receives the rule and returns a Fact with matching source, version and range. Only complete, non-simulated verified facts with a reference and summary qualify.

`ResearchSupervisor(review_input_limit=8192, count_tokens=counter)` sets a positive input limit for each complete reviewer packet. The default limits are 1,200 for initial and delta reviews and 2,400 for final review. Units are UTF-8 bytes unless a token counter is supplied. The candidate still has a separate 65,536-byte limit. Review timeouts and provider context errors return `REVIEW_TIMEOUT` and `REVIEW_CONTEXT_LIMIT` respectively. Neither grants a permit.

Session methods include collect, summarize, progress, check, commit, submit_once, publish, stream_simple and repair_once. A reviewer receives phase, objective, required, missing, catalog, facts and optionally candidate. Return passed, optional require and reason. Without a reviewer, research is restricted to a verbatim digest. Use sections to predefine independently deliverable parts. replay and benchmark_replay operate in isolated memory.

For a host journal, attach an object with seq and async read_events(start, end), an allowed callback, a trusted receipt resolver and a classify callback mapping reads to rule IDs. Call notice or sync when entries arrive. Use MemoryJournal for short tasks. Event names are batch, call, result, step-end, user-message, goal-change, milestone and turn-end. Pair call_id and call_seq with matching turn and step. Use guard_batch before dispatch and guarded for the actual effect. Shadow mode observes guarded calls and Harness text outputs. Explicit commit still enforces permits. Signed-in hosts must protect all other routes independently.

## Runtime and adapters

`HyperBot.from_models(model=..., review_model=..., authorize=..., learning_model=..., readers=...)` configures the native flow. Omit learning_model to disable learning. Use the constructor with separate module instances for custom policies and limits. `HyperBot.run` returns RunResult. Inspect execution, review, delivery, learning, candidate, receipt, questions, usage and reason separately. A ready result needs commit. For unconfirmed delivery repeat the original request with the same channel. The channel implements send(body, key) and lookup(key), returning Receipt or None for an unresolved lookup.

For durable jobs call bot.submit with access, request_id, objective, evidence and an absolute deadline. Supply a delivery provider at construction for automatic handoff. Poll with bot.tick or bot.drain using fresh access, or use bot.start and stop_polling. Use bot.cancel_job to cancel scheduled work. Inspect bot.jobs, answer or resume the underlying agent task when needed, then call bot.wake. Reuse the original request and task IDs for reconciliation.

The optional OpenAIModel uses Pydantic AI OpenAIChatModel over HTTPS Chat Completions and a credential callback. Its callback method supports assess, planner, verifier, reviewer, extractor, composer, predict and executor. It sends only the submitted data and prompt. An existing agent can be exposed through an executor function without installing a model provider.
