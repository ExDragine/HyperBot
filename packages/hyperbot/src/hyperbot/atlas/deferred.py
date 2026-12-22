"""Bridge one deferred model call to the authenticated host's durable questions."""

from dataclasses import replace

from pydantic_ai import Conversation, DeferredToolRequests, DeferredToolResults
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai_harness.ask_user import (
    AskUserAnswer,
    AskUserRequest,
    AskUserResponse,
    ask_user_result,
)
from pydantic_ai_harness.permissions import approval_metadata
from pydantic_ai_harness.plan_mode import plan_approval_requests

from ..core import Denied, check_payload, digest
from .models import Question

QUESTION_TOOLS = frozenset({"ask_user", "ask_user_question"})
RESOLVE_FIRST = (
    "Resolve missing details yourself before asking a person, including in the final text. "
    "Check the objective, previous answers, conversation, attachments and existing results first. "
    "Use relevant permitted read-only tools if necessary. Make low-risk, reversible choices and state "
    "material assumptions. Never infer consent, identity, secrets, private facts or consequential targets. "
    "Give delegates the minimum relevant context. If they report a gap, fill it yourself and respond "
    "with answer_task for a pending task_question, or finish the work yourself. Do not forward their question verbatim. "
    "Only if an essential user-only decision or input remains, ask one focused question on its own. "
    "Use ask_user for text or ask_user_question for choices. Required approvals are separate."
)
REPORT_TO_PARENT = (
    "You are an internal delegate. Work with the supplied material and permitted tools. "
    "If blocked, return your supported findings, the exact missing input and why it matters to the parent. "
    "Do not ask the user directly or invent an answer. You cannot grant approval."
)
REVIEW_QUESTION = (
    "尚未向用户提问，没有收到用户答复。请先核对目标、已有补答和材料，必要时用已授权的只读工具查证。"
    "低风险细节可合理推断并说明假设。子任务缺少资料时，先查证并用 answer_task 答复等待中的子代理，或自行完成。"
    "不得推断授权或编造事实。仅当关键输入仍须用户提供时，单独调用提问工具，只问决定下一步的内容。"
)


def room_to_review(ctx) -> bool:
    """Keep a slot for a real question and its eventual resumption."""
    limits = ctx.usage_limits
    if limits:
        try:
            limits.check_before_request(replace(ctx.usage, requests=ctx.usage.requests + 1))
            limits.check_before_tool_call(replace(ctx.usage, tool_calls=ctx.usage.tool_calls + 2))
        except UsageLimitExceeded:
            return False
    return True


def suspend(turn, result: DeferredToolRequests):
    calls = [*result.calls, *result.approvals]
    if len(calls) != 1:
        raise Denied("one deferred operation per step")
    call = calls[0]
    kind = result.kind(call.tool_call_id)
    if turn.children and call.tool_name == "delegate_task" and kind == "external":
        if (
            not turn.team_batch
            or (result.metadata.get(call.tool_call_id) or {}).get("batch") != turn.team_batch
        ):
            raise Denied("invalid team handoff")
        # A project batch is consumed by the durable queue. The next authorized
        # run reads the verified replies, never a synthetic user answer.
        return
    if kind == "external" and turn.external_delay is not None and turn.external_result:
        turn.pending = dict(
            name=call.tool_name,
            args=call.args_as_dict(),
            id=call.tool_call_id,
            keys=[],
            approval=False,
            external=True,
        )
        check_payload(turn.a, turn.pending)
        return
    if plans := plan_approval_requests(result):
        if not turn.planning or call.tool_name != "exit_plan_mode":
            raise Denied("unexpected plan approval")
        # The owner approves a plan, not a deferred write. Rebuild the next
        # run with freshly authorized tools instead of replaying exit_plan_mode.
        turn.request_approval(plans[0].summary)
        return
    if call.tool_name == "ask_user_question":
        questions = [
            Question(
                id="choice_" + digest(call.tool_call_id, i)[:16],
                question=q.header + " · " + q.question,
                options=[o.label for o in q.options],
            )
            for i, q in enumerate(AskUserRequest.from_tool_call(call).questions)
        ]
    else:
        meta = result.metadata.get(call.tool_call_id) or {}
        questions = [Question.model_validate(item) for item in meta.get("hyperbot_questions", [])]
    keys = [q.id for q in questions]
    approval = kind == "approval"
    if (
        not keys
        or len(keys) + len(turn.task.answers) > 16
        or set(keys).intersection(turn.task.answers)
        or (approval and (len(keys) != 1 or not keys[0].startswith("action_")))
        or (not approval and kind != "question")
        or (
            not approval
            and call.tool_name not in QUESTION_TOOLS
            and call.tool_name not in turn.question_handlers
        )
    ):
        raise Denied("unknown deferred request")
    turn.questions = [q.model_dump() for q in questions]
    turn.pending = {
        "name": call.tool_name,
        "args": call.args_as_dict(),
        "id": call.tool_call_id,
        "keys": keys,
        "approval": approval,
    }
    if approval and call.tool_call_id in result.validated_args:
        # Bind defaulted and normalized values too, without persisting a second
        # copy of the tool input or replaying stale, prevalidated arguments.
        turn.pending["validated_hash"] = digest(call.tool_name, result.validated_args[call.tool_call_id])
    check_payload(turn.a, [turn.questions, turn.pending])


async def resume(turn, prompt, conversation: Conversation) -> tuple[Conversation, DeferredToolResults | None]:
    """Only reconstruct the pending call. Do not replay stale instructions, credentials or other calls."""
    row = turn.row.get("deferred")
    if not row:
        return conversation, None
    call = ToolCallPart(row["name"], row["args"], tool_call_id=row["id"])
    answers = {key: turn.task.answers[key] for key in row["keys"]}
    pending = (
        DeferredToolRequests(approvals=[call]) if row["approval"] else DeferredToolRequests(calls=[call])
    )
    if row.get("external"):
        if not turn.external_result:
            raise Denied("external tool no longer available")
        await turn.check()
        value = await turn.external_result(call)
        await turn.check()
        results = pending.build_results(calls={call.tool_call_id: value})
    elif row["approval"]:
        (key,) = answers
        if key not in turn.row.get("approved_actions", {}) or answers[key] != "批准":
            raise Denied("missing owner approval")
        results = pending.build_results(
            approvals={call.tool_call_id: True}, metadata={call.tool_call_id: approval_metadata("person")}
        )
    else:
        if call.tool_name == "ask_user":
            value = answers
        elif call.tool_name == "ask_user_question":
            value = choice_result(call, list(answers.values()))
        elif handler := turn.question_handlers.get(call.tool_name):
            await turn.check()
            value = await handler(turn, call.args_as_dict(), answers)
        else:
            raise Denied("interaction no longer available")
        results = pending.build_results(
            calls={call.tool_call_id: value}, answered_by={call.tool_call_id: "person"}
        )
    messages = [
        *conversation.messages,
        ModelRequest(parts=[UserPromptPart(prompt)]),
        ModelResponse(parts=[call]),
    ]
    return replace(conversation, messages=messages, deferred_tool_requests=pending), results


def choice_result(call, values):
    request = AskUserRequest.from_tool_call(call)
    answers = []
    for q, value in zip(request.questions, values, strict=True):
        selected = (
            tuple(v.strip() for v in value.replace("，", ",").split(",")) if q.multi_select else (value,)
        )
        if set(selected) <= {o.label for o in q.options}:
            answers.append(AskUserAnswer(header=q.header, selected=selected))
        else:
            answers.append(AskUserAnswer(header=q.header, custom_answer=value))
    return ask_user_result(request, AskUserResponse(answers=tuple(answers)))
