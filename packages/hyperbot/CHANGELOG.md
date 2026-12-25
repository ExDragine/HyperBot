# Changelog

## 0.1.0

Added opt-in tiered compaction for long Atlas turns and a configurable reviewer input limit. Review timeouts and provider context errors now have distinct verdict codes.

Concurrent portfolio dispatches return without scheduling another task when the owner's slot was taken during goal authorization.

Atlas sessions use Pydantic AI conversations and scoped native stores. GroupAgent sessions project the current public topic into a native conversation. Existing host-managed delivery records and group state remain compatible.

The task engine is `Atlas`. Import it from `hyperbot` and its task types from `hyperbot.atlas.models`. The package no longer exports aliases for the former engine name.

GroupAgent answers questions through native Pydantic AI capabilities by default. Group hosts can request explicit tasks, forward public supplements and verify delivery. Keyword matches no longer start tasks.

Plan changes now use scoped Harness hooks and plan approvals use PlanMode deferred requests. Learning uses Permissions for read-only preferences and deferred Capability instances for text methods. Shared learning samples use ArtifactScanner with additional project rules.

Added owner-scoped Routines, quiet hours, suggested subscriptions, project handoffs, exact-action approvals and an optional Docker Python runner. SkillLab can test demonstrations, check replacement candidates against predecessor tests and learn tool-name patterns with consent.

The optional advanced profile adds Monty code and workflow execution, peers, advisor calls, model routing, guarded planning, budgets, work logs, recovery and tool checks. SkillLab generates and evaluates owner-approved private text transformations.

Added hosted Harness runs with native host tools and middleware, resumable questions, write reservations across restarts and individual notification delivery.

Initial local distribution of the Python task, learning, review and orchestration APIs. Model execution uses Pydantic AI and Harness for planning, goal verification, read-only learning context, delegation and output guardrails. Ordinary Python callbacks remain supported. Includes SQLite storage, optional PostgreSQL learning storage, OpenAI-compatible callbacks and offline examples. Storage starts at schema version 1. No migration of JavaScript databases is provided.
