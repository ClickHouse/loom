"""`assistant.ask`: the runtime's whole answer, as an op."""

from __future__ import annotations

from server.assistant.api.models import AssistantAskInput, AssistantAskOutput
from server.assistant.app import runtime, service
from server.auth import reach
from server.auth.context import current_auth


async def handle_assistant_ask(inp: AssistantAskInput) -> AssistantAskOutput:
    auth = runtime.caller(current_auth(), inp.org)
    messages = [m.model_dump() for m in inp.history] + [{"role": "user", "content": inp.question}]
    # The gate bound the request's reach, its audience included (None with auth off); the
    # gate echoes the audience on the answer.
    answer = await runtime.ask(
        auth,
        inp.org,
        inp.namespace,
        messages,
        declared=inp.namespaces,
        answer_reach=reach.current(),
        live=inp.live,
        citation_retry=inp.citation_retry,
        require_quotes=inp.require_quotes,
    )
    read = answer.answer_set
    return AssistantAskOutput(
        mirrored=answer.mirrored,
        answer="".join(answer.text),
        run_id=answer.run_id,
        citations=answer.citations,
        support=answer.support,
        unknown_names=answer.unknown_names,
        model=service.current_definition().model,
        namespaces_read=list(read.namespaces) if read else None,
        namespaces_unread_count=read.unread_count if read else None,
        live=answer.live,
        feedback_recorded=answer.feedback_recorded,
        feedback_note_chars=answer.feedback_note_chars,
    )
