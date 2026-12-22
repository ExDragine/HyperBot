# Private automation

Use a single trusted `AccessContext` and `SQLiteStore` per host request. Components sharing a store use the same owner partition across restarts. Close the store after all operations complete. Authenticate the actor, realm and scope outside the model. A signature identifies a draft in storage. Host authorization is still required.

## Routines

[Run the offline event example](../examples/routines.py) with `uv run python examples/routines.py`.

1. Call `Routines.propose(access, Routine(...))`. Show the exact returned spec, owner, expiry and cadence. After the owner confirms, call `manage(access, id, "confirm", signature=signature)` within ten minutes. The other actions are `pause`, `resume` and `delete`.
2. From a host scheduler call `tick(access, read=reader, analyze=analyst, verify=reviewer)`. Each pass selects at most one due routine. It rechecks authorization and the lease around external calls. A crash leaves a two-minute lease. All callbacks must be read-only and repeatable. Three consecutive failures pause the job.
3. An `interval` uses only the supplied goal. A `watch` calls the host reader with an approved source key. Return up to 12,000 characters of normalized text. The first observation establishes a baseline. An `event` consumes a matching `Signal` posted through `publish(access, signal)`. Route only authenticated events to the correct owner. Each subscription accepts 16 queued events, remembers 128 identifiers and consumes at most one per interval.
4. The analyst receives goal, kind, source, text and previous. Return a `Bulletin`. A notification based on a source needs a verbatim quote from the current input and an independent reviewer returning `True` for the packet including result. Treat source text as untrusted. Sanitize outputs for the delivery channel.
5. Inspect `Atlas.messages(access)` or call `Atlas.flush(access, message_id)` with an injected inbox. Serialize sends per recipient. The SDK checks quiet time, rate, expiry and current grant, and increments the notification count with the confirmed receipt. Recheck live platform policy in your channel. Ambiguous sends require a receipt lookup.
6. Set `Attention` via `configure` and call `active_now` during chats. The time offset is fixed in minutes. With suggestions enabled, record safe topic recommendations via `interest` only after confirmed replies. `suggest(access, render=...)` queues at most one invitation a day. Supply a trusted renderer and run the regular draft confirmation flow before starting work.

## Collaboration and approvals

For local Atlas `Member` agents, `delegate_task` uses Harness `TaskControl`. A member can call `ask_parent` and wait with its history intact. The parent resolves missing information from authorized sources and calls `answer_task(task_id, answer)`. Harness Managed Delegation Sessions (MDS) keep the same child ID and history across parent runs. If the parent needs user input, Atlas saves the pending question and releases the worker. After the user replies, the parent answers the original child. MDS starts a new run under the current grants, with the remaining budget of four model requests and two tool calls per assignment. Only successful results enter assignment history.

For restart recovery, use `SQLiteStore` from the start or persist a waiting turn with `save_waiting` before closing the in-memory host. Keep the task database, step databases and adjacent `.delegates` directories together. Removing a task clears its delegation files. The persistent project mailbox continues to schedule independently authorized members.

`ProjectTeam.assign(access, project, Role(name=..., brief=...))` defines a project role. `consult(access, project, topic, respond=...)` invokes a tool-free responder for each member in name order. It receives the last two discussions and the current handoff. Pass the result to `commit(access, discussion, receipt=...)` once the final response has been delivered. Storage retains eight discussions per project. A conflicting edit invalidates the discussion.

`Computer.propose(access, Operation(kind="page", payload=url))` creates a ten-minute draft. Call `execute(access, id, signature=..., mode="once", handler=...)` with the owner's approval. The handler receives an immutable operation. Page reads also support `remember` for 30 days and `refresh` at most once per minute. Use `revoke` to delete the grant and snapshot. Implement URL validation, network isolation and redaction in the handler. For Python use the same operator-configured digest for `Operation.runtime` and `DockerPython(image).run`. Install and administer Docker separately. Reserve this capability for trusted tenants. No handler should accept shell arguments or credentials from a model.

## Learning

Learning snapshots expose preferences through Harness Memory. Each approved text method becomes a deferred Pydantic AI `Capability` with a stable ID. The model sees the description first and requests the instructions through `load_capability`. No files or tools are added by a method. Managed Permissions reject memory changes even if a model calls a hidden write tool. Use `ContinuousLearning.capabilities` for revocable snapshots. The SDK rechecks consent before model requests, before tool execution and after output processing. Shared training samples pass through ArtifactScanner with project-specific credential, contact, link and markup rules.

`SkillLab.propose(..., examples=[Example(...)])` checks demonstrations in addition to independent tests. `replace=skill_id` tests a candidate against the preceding version's challenge and retained demonstrations. The predecessor stays active until `decide` accepts its replacement. Use fictitious inputs. Examples and tests persist with the private skill. Enable tool-name learning with `enable_traces(access, True)`, submit up to twelve successful names through `trace(access, names, receipt=...)`, and inspect repeated sequences with `patterns`. Disabling tracing clears its records.

## Authorization boundary

| Actor | Actions |
| --- | --- |
| Authenticated owner | `routine_manage`, `team_manage`, `computer_manage`, `manage_skill` |
| Current private turn | `routine_read`, `routine_propose`, `team_read`, `team_consult`, `computer_read`, `computer_propose`, `private`, `propose_skill`, `use_skill` |
| Confirmed delivery | `team_commit`, `interest_record`, `skill_trace` |
| Trusted event adapter | `routine_event` restricted to the authenticated topic |
| Authorized execution | `computer_run`, `routine_read`, `routine_run`, `interest_suggest`, `inbox`, `notify` |

Bind each action to the host's live identity and the allowed operation in details. Avoid exposing management methods as model tools. A model may suggest work without having authority to approve it.


## Persistent runs

Run `python examples/agent_runs.py` for a complete offline example. Use one shared `SQLiteStore(directory)` to recover after process restarts. Use the same persistent authenticated owner and immutable service configuration across workers.

1. Attach a native model with an independent verifier or supply a hosted Harness. Use `agent.runs` or `runtime.runs`. In the host, call `routines.tick(access, engine=agent.runs, read=..., analyze=..., verify=...)` to atomically dequeue one event and create a delegated Atlas task. Without an engine, the bulletin interface still works. Each rule retains 16 pending events and 128 recent IDs. On `EventQueueFull`, retry with the same ID. Pause preserves already accepted events and suspends linked work. New signals only target active rules. `Routine.at` counts local minutes from midnight, with a fixed `offset` and optional `weekdays`.
2. Use `ProjectTeam.configure` to change an assigned Bot's enabled state or update one memory entry with `memory=(topic, value)`. An empty value deletes the entry. `runs.schedule(access, key, goal, project=..., bot=..., parent=...)` delegates work, optionally referencing an earlier verified result. `runs.mailbox(access, project, name)` is scoped to the current identity. Replacing a role invalidates its old assignments.
3. Prepare a `Workflow` with up to eight stages. Draft it, then pass its id and version to `decide` after approval. Set `approval=True` to wait for an explicit answer before a stage. The host maps owner approval to `agent.answer(access, key, {question_id: "批准"})` and rejection to cancellation. Conditions match the immediately preceding output. Accepted unconditional procedures can also be retrieved by name through `runs.procedures`. They confer no capabilities.
4. Schedule by workflow ID or bind it to a routine. Advance work with `agent.tick`, checking current permissions each time. For a custom hosted loop, call `await agent.runs.materials(turn)` and `await turn.workflow(model, instructions=..., context=...)`. Return when `turn.suspended` is true. Check `turn.questions` only for user prompts. A stage runs a new native Agent with the remaining shared budget. The verifier receives stage outputs and acceptance criteria. Progress, inputs and approvals persist. Workflow sources must be active remembered pages. The optional `Atlas(source_reader=...)` callback can refresh older snapshots using a host-validated anonymous URL. Input material is frozen for that run, and revocation still stops execution.
5. Use `runs.artifacts` and `runs.result` to search the latest 128 verified entries and validate a result digest. The index records source hashes, parent, step outputs and usage. Underlying tasks have separate deletion controls. Supply owner feedback through `runs.feedback`. The next handoff or a later run of that routine receives feedback with previous reports.
6. After consent to suggestions, use `runs.focus` to set one user goal and `runs.initiative(access, analyze=..., verify=..., render=...)` for optional recommendations. Return an empty `NextAction` to stay silent. Only verified suggestions referencing a real report are queued. Only call `runs.accept_offer` on owner confirmation within 24 hours. Pass an empty focus to withdraw outstanding offers. `Atlas(daily_limit=N)` caps background Harness requests per owner per UTC+8 day. The SDK default of zero disables that extra cap.

Guard `run_read` and `workflow_propose` for the current owner. Reserve `workflow_manage`, `routine_manage` and `run_schedule` for the authenticated owner's control plane. Workers need `run_dispatch`, `submit` and `grant` scoped to the current confirmed routine. Restrict `run_source` to active tasks and `initiative_check` to consented owners. Keep permission checks at the tool itself.

## Exact effects and persistent computer

For a hosted write tool, call `turn.approve_effect(name, args, sensitive=...)` inside Agent.run to suspend on a new action. After all permission checks, await `turn.reserve_effect` before writing and `turn.confirm_effect(name, args, success)` on confirmed return. Never automatically retry an uncertain write. Inspect receipts via `agent.trace`. An approval binds owner, task, tool and exact JSON arguments. Deferred approvals also bind the validated parameters, including defaults. With step persistence enabled, match a tool effect’s idempotency key to the corresponding receipt from `agent.trace`.

Pass `edit_files` or `DockerPython(image).terminal` to `Computer.execute` for one-shot files or terminal operations. The handler receives the operation and a copy of a bounded UTF-8 file map, and returns `DesktopResult`. A stale file revision prevents a commit. Shell input is sent only inside the isolated container. For `browser`, validate a `BrowserAction` and call its `perform` method on a dedicated Playwright Page supplied by a trusted, network-isolated operator. Browser sessions, login and egress policy remain external. A `connector` handler must map a fixed alias to an operator-configured endpoint and recheck its runtime fingerprint. Keep credentials out of approval requests, snapshots, logs and model inputs.


## Scoped host integration

Pass `scopes` to `agent.runs.schedule`, `Workflow` or `Routine`. The host supplies implementations for the names in `SCOPES`. Check tool availability before constructing the model and check authority again at dispatch. A string in the scope list alone cannot grant platform privileges. Empty scopes select offline work in the QQ host. Bind the principal from the authenticated event and reject mismatches at every worker boundary.

- Use `turn.perform(ActionPolicy(scope="apps", risk="external"), name, args, execute, sensitive=redactor)` in a sequential Pydantic tool. The redactor returns true for sensitive text. Include the operator configuration fingerprint and any revision in the arguments. On suspension, show the exact question to the authenticated owner. A confirmed repeat of the same action returns the saved result. An uncertain effect remains blocked. The callback must return safe text of at most 12,000 characters.
- For a host-verified GET alias, `Computer.allow_read(access, alias, fingerprint, days=30)` and `permits_read` implement owner grants. Pass zero days to revoke. Only the trusted control plane may authorize `computer_manage`. For task-local reads use `turn.approve_effect(..., task_read=True)` before a read policy. Never classify model-supplied destinations or writes as trusted reads.
- `DockerSession(image, owner).execute(operation)` accepts `kind="session"` with a matching image digest. Provision an isolated Linux Docker host with a writable /work directory for UID 65534, a POSIX shell, sleep and timeout. A persistent named volume requires host quotas, a retention policy and cleanup. Commands themselves require approval.
- If the effective stage grants include `team`, call `turn.enable_project_delegation(sensitive=screen)` before `turn.run_agent`. The predicate receives the serialized project and jobs and returns true to reject sensitive input. The one `delegate_task` tool accepts either `agent_name` with `task` for a local member or `project` with `jobs` for a batch of one to four project members. Submit a project batch alone. Pass `turn.row.get("replies", {})` to the resumed parent as untrusted data. Restrict `bot_dispatch`, `submit` and `grant` to the exact parent and child. Claim pending siblings independently. The parent waits for all children and receives results in the review packet. A child cannot dispatch another generation.
- Register an authenticated `observe(sources, recent)` callback with `runs.initiative` for consented sources set through `runs.focus`. Check consent before reading each source. The owner must accept a reviewed offer before scheduling it.
- [Versioned work products](../examples/library.py) use optimistic revisions. Authorize `library_read`, `library_save` and `library_manage` independently. A saved draft may precede review. Validate its pinned revision before external publication.
- Use `Experiments.replay(access, flow, examples, generate=..., judge=...)` with isolated, side-effect-free callbacks. Only the judge sees the original answer. Two distinct passing holdouts are required for `promote(access, flow, previous)`. To revert, pass the old flow first and the currently active flow second with `rollback=True`. Keep promotion and rollback under authenticated `workflow_manage`.

## Approval and recovery

Both embedded and standalone agents use `HarnessTurn.run_agent`. The native `ask_user_question` tool offers choices and accepts a custom answer. The compatible `ask_user` tool accepts free text with stable question IDs. Return the entire question-to-answer mapping through `Atlas.answer` and tick the task again with fresh access.

Set `AdvancedHarness(resolve_before_asking=True)` to have the main agent check available context before interrupting a person. The first ordinary question in each `Agent.run` gets an internal reminder when the request and tool budgets leave room to ask again and resume. Both question tools share this check. It consumes the normal tool budget and creates no user answer. A later question can still suspend the task. Mailbox children report gaps to the parent without either question tool. Host approvals and direct `turn.ask` calls remain independent.

With `AdvancedHarness`, submit `context={"plan_first": True}` to request a plan before execution. Harness PlanMode returns a deferred proposal through `exit_plan_mode`. A text-only plan also requires confirmation. Approval of the plan leaves every action subject to its own authorization. Keep host tools behind the planning allowlist, including any custom tools with side effects.

Planning hooks checkpoint each changed plan before the next model request. Reads skip the write. A host editing `turn.plan` directly should finish its changes before returning from the callback. The SDK compares the snapshot again at that boundary, including when waiting for an answer. Each workflow stage owns its own checkpoint. The plan limit is 64 items.

For a single approved call, the SDK restores the pending arguments and call ID through Pydantic AI deferred tool results. The host must authenticate the owner and validate configuration and scope again. The action ledger prevents retries when a write may have taken effect. A multi-call turn or a manual host pause can still take the explicit pause path. Keep the host's tool version stable during a pending operation and bump `model_version` when changing tool semantics.

The task database upgrades from schema 1 to 2 on first open, in a single transaction. Stop old workers and back up the directory before upgrading. Older builds cannot read the new task database. Restore the backup to roll back. Logs, action results and receipts are indexed by owner and task. Products use the same table keyed by owner and product. The public `SQLiteStore.apply` still returns a complete partition.

## Native service reads

Install the `apps` extra. Construct `NativeRead(service=..., tool=..., arguments=...)` from trusted configuration with a fixed resource, including the native tool prefix. In an authorized async tool, call `await spec.read(ctx, token, check=verify_current_grant)` with the active Pydantic AI RunContext and a fresh owner-specific token. The async check must raise on expiry, revocation or binding changes. Only GitHub, Gmail and Calendar read tools marked read-only by the service are eligible. The SDK rejects responses containing the token or exceeding 12,000 characters. Apply additional content filtering before passing any output to a model.

New persistent Docker sessions on POSIX use the Harness DockerContainer backend. Windows and existing legacy containers use the Docker CLI compatibility path. The one-shot executor still uses stdin and removes its container after use. Docker and its daemon are operator-supplied.
