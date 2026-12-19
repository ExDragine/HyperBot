"""Bridge one deferred model call to the authenticated host's durable questions."""

from dataclasses import replace

from pydantic_ai import Conversation, DeferredToolRequests, DeferredToolResults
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


def suspend(turn, result: DeferredToolRequests):
    calls = [*result.calls, *result.approvals]
    if len(calls) != 1:
        raise Denied("one deferred operation per step")
    call = calls[0]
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
    approval = bool(result.approvals)
    if (
        not keys
        or len(keys) + len(turn.task.answers) > 16
        or set(keys).intersection(turn.task.answers)
        or (approval and (len(keys) != 1 or not keys[0].startswith("action_")))
        or (not approval and call.tool_name not in {"ask_user", "ask_user_question"})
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
    check_payload(turn.a, [turn.questions, turn.pending])


def resume(turn, prompt, conversation: Conversation) -> tuple[Conversation, DeferredToolResults | None]:
    """Only reconstruct the pending call. Do not replay stale instructions, credentials or other calls."""
    row = turn.row.get("deferred")
    if not row:
        return conversation, None
    call = ToolCallPart(row["name"], row["args"], tool_call_id=row["id"])
    answers = {key: turn.task.answers[key] for key in row["keys"]}
    if row["approval"]:
        (key,) = answers
        if key not in turn.row.get("approved_actions", {}) or answers[key] != "批准":
            raise Denied("missing owner approval")
        results = DeferredToolResults(
            approvals={call.tool_call_id: True}, metadata={call.tool_call_id: approval_metadata("person")}
        )
    else:
        value = answers if call.tool_name == "ask_user" else choice_result(call, list(answers.values()))
        results = DeferredToolResults(calls={call.tool_call_id: value})
    pending = (
        DeferredToolRequests(approvals=[call]) if row["approval"] else DeferredToolRequests(calls=[call])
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
