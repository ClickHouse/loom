"""`assistant.ask`: the runtime's whole answer, as an op."""

from __future__ import annotations

from server.assistant.api.models import AssistantAskInput, AssistantAskOutput
from server.assistant.app import runtime
from server.auth.context import current_auth
from server.core.logging_config import request_id_var


async def handle_assistant_ask(inp: AssistantAskInput) -> AssistantAskOutput:
    auth = runtime.caller(current_auth(), inp.org)
    # Each earlier message with its labels (`name`, `speaker`), which the answer fences.
    messages = [m.model_dump() for m in inp.history] + [{"role": "user", "content": inp.question}]
    # The input carries the answer's options (`AskOptions`) as its own fields.
    answer = await runtime.ask(
        auth, inp.org, inp.namespace, messages, options=inp, request_id=request_id_var.get() or ""
    )
    done = answer.completion
    assert done is not None, "an answer that returned passed its checks"
    return AssistantAskOutput(
        mirrored=answer.mirrored,
        answer="".join(answer.text),
        run_id=answer.run_id,
        citations=answer.citations,
        support=answer.support,
        unknown_names=answer.unknown_names,
        searched=answer.searched,
        coverage=answer.coverage,
        wrapped_up=answer.wrapped_up,
        not_checked=answer.not_checked,
        history_used=answer.history_used,
        # The model the answer ran on, as its completion names it, not the one the
        # settings name now.
        model=done.model,
        completion=done,
    )
