# News plugin operations

The production path is:

Clockwork -> `core.adapters.news.scheduler` -> main Agent with the `daily-news` Skill -> DeepSeek server-side search and URL reading -> evidence validation -> `news.db` archive -> render -> per-target delivery.

For a chat request, the main Agent loads the `daily-news` Skill on demand and returns the briefing in the current conversation. The scheduler and `/news preview` pin the same Skill when invoking the main Agent. The application validates verbatim quotes against DeepSeek's server-side search snippets and uses page metadata to supplement publication dates.

The [editor and archive interfaces](../core/application/news/ports.py) keep provider and storage details outside the application. The [DeepSeek adapter](../core/adapters/news/deepseek.py) checks route support and extracts research evidence. The editor requests research and revisions through [PromptRuntime](../core/contracts/runtime.py).

## Configuration

Copy `news.toml.example` to `news.toml` when overrides are needed. Configure the main model with official DeepSeek Flash on Chat Completions, Responses, or Anthropic Messages, with hosted web tools enabled. The scheduler uses the main model, its profile, and its credentials. Existing news configuration files can still contain `sources` and the former dedicated-model options. [DeepSeek web tools](deepseek-web-search.md)

The archives require sources with a usable date inside the edition window and a snippet that supports the quote. Unsupported main model routes fail before generating an archived edition.

Each edition targets five stories in a single column. The first story leads. Legacy counts above five are capped at five. With fewer supported stories, the existing minimum still governs degraded delivery. The image and text fallback use the same ranking, including when rendering older two-section payloads.

## Draft validation

The research and revision requests carry `NewsPayload` as their output schema. The editor consumes `result.output` through `response.structured_response`. It never searches older replies or embedded JSON fragments for a draft. Research uses `TextOutput` to preserve the hosted search protocol. Revisions use the configured provider strategy, with `PromptedOutput` for JSON mode and `NativeOutput` for supported JSON schemas. Tool-based output and unsupported native schemas fall back to a single validated JSON document. Revisions have no local or hosted search tools.

The service owns `max_generation_attempts`. An invalid draft counts as one attempt. Valid search snippets stay available for the revision, including when the original answer is empty or malformed. A second research request is allowed only when no dated article qualifies. A provider content filter stops generation. The editor still verifies publication dates, source IDs and verbatim quotes before archiving.

## Delivery semantics

Each archived edition has a separate delivery record for each QQ group. Only one sender can claim a pending record. Clockwork reports failure if any requested target lacks a confirmed `sent` state.

- `sent` is terminal. Reusing the edition skips this target.
- `failed` means preparation failed before sending or Milky explicitly rejected the send. Only these targets can be requeued with `/news retry <group-id>`. Check older records against the QQ conversation first, since earlier versions also marked send timeouts as failed.
- `unknown` means QQ may already have received the report. Send timeouts, disconnections, cancellations and other unconfirmed sends enter this state. Automatic delivery and `/news retry` both skip the target. Check the QQ conversation before deciding whether to deliver a missing report manually.
- If the bot cannot save the receipt after QQ accepts the message, the record may remain `sending`. Once the lease expires, `/news status` marks unresolved sends as `unknown`. Neither state allows a retry.

## Recovery and retention

The generation lease and `generation_timeout` cover research and all editing attempts. Each source article may support only one story across both sections, including supplementary citations. If an Agent draft repeats a source, contains invalid evidence, or has too few supported stories, the editor receives the validation error and reuses the collected, dated evidence to produce a corrected draft. `max_generation_attempts` bounds the total number of drafts, including the initial Agent draft; it does not rerun searches on each editing attempt. Valid drafts are archived immediately. Too few dated sources, an exhausted draft budget, or a timeout marks the report failed, and the next invocation may recollect. Retention removes inactive reports and delivery rows after `retention_days`.

## Operator commands

```
/news latest
/news status
/news preview
/news retry <group-id>
```

The `/news preview` command uses a separate preview archive and does not deliver to subscribed groups.
