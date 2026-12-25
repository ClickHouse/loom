"""Native answer orchestration: host context, bounded adaptive tools and model turns."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from server.assistant.app import service
from server.assistant.app.search_results import documents
from server.assistant.app.tools import Receipt, Tools
from server.assistant.domain import context, corrections
from server.assistant.domain.instructions import QUOTES_REQUIRED
from server.code.app.history import holds_tracker_records
from server.core.ch import set_query_tag
from server.core.errors import ANSWER_BOUNDS, AssistantUpstreamError
from server.llm import agent as models
from server.llm import endpoint_posture
from server.memory.domain.ask_record_keys import record_kind
from server.observability import cost_accumulator, genai, provider_budget
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.evidence import Checked

log = logging.getLogger(__name__)

# The refusals a correction turn meets as any turn does: a bound of the answer, or a
# provider that refuses the request itself. Any other ends the answer on its first text.
_REFUSES_CORRECTION: Final = frozenset({*ANSWER_BOUNDS, "provider_refused"})


@dataclass
class State:
    run_id: str = field(default_factory=lambda: "assistant-" + uuid.uuid4().hex)
    receipts: list[Receipt] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    spent: float = 0.0
    turns: int = 0
    # The (org, namespace) pairs beyond the answer's own whose text its receipts hold:
    # each model turn is judged by them too (`endpoint_posture.carrying`).
    carried: set[tuple[str, str]] = field(default_factory=set)
    # The provider citation spans of the answer's text, unchecked until its checks run.
    spans: list[models.CitationSpan] = field(default_factory=list)
    # The last check of the answer's text; None until its final text is checked.
    checked: Checked | None = None


@dataclass(frozen=True)
class _Voided:
    """An answer's first final text while its correction turn runs, with its check and how
    long its turn took: what the answer ends with when the correction cannot finish."""

    text: str
    checked: Checked
    took: float


def _system(definition: service.Definition, asker: str, require_quotes: bool) -> str:
    """The answer's system message: the instructions, then the caller context and the
    `require_quotes` rule, so the instructions stay the same for every answer."""
    rule = "\n" + QUOTES_REQUIRED if require_quotes else ""
    return definition.instructions + "\nCaller context: " + asker + rule


def _event(obj: str, state: State, **fields: Any) -> dict[str, Any]:
    return {"object": obj, "id": state.run_id, "choices": [], **fields}


def _end(state: State, definition: service.Definition, text: str = "") -> Iterator[dict[str, Any]]:
    """The answer's last chunks: `text` (a first text sent again), the finish reason, then
    the usage of every turn."""
    if text:
        yield _event(
            "chat.completion.chunk",
            state,
            model=definition.model,
            choices=[{"index": 0, "delta": {"content": text}}],
        )
    yield _event(
        "chat.completion.chunk",
        state,
        model=definition.model,
        choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
    )
    yield _event(
        "chat.completion.chunk",
        state,
        usage={
            "prompt_tokens": state.input_tokens,
            "completion_tokens": state.output_tokens,
            "total_tokens": state.input_tokens + state.output_tokens,
        },
    )


def _restored(
    state: State, voided: _Voided, definition: service.Definition
) -> Iterator[dict[str, Any]]:
    """The end of an answer whose correction turn cannot finish: `loom.text_retry` again,
    which voids whatever the correction turn streamed, then the first text, which keeps its
    check."""
    state.checked = voided.checked
    log.info("assistant correction turn ended on the first text: run=%s", state.run_id)
    yield _event("loom.text_retry", state)
    yield from _end(state, definition, voided.text)


# What a route with search results sends in place of a tool message's `content`, which
# holds the same text.
_RESULT_KEYS = frozenset({"search_results", "details"})


def _size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """The request's size in UTF-8 bytes, a tool message measured by its `content`."""
    sized = [
        {k: v for k, v in m.items() if k not in _RESULT_KEYS} if _RESULT_KEYS & m.keys() else m
        for m in messages
    ]
    return len(json.dumps([sized, tools], ensure_ascii=False).encode())


def _reserve(state: State, size: int, definition: service.Definition) -> float:
    if size > settings.assistant_max_context_bytes:
        raise AssistantUpstreamError(
            "the answer exceeded its context bound", reason="context_bound"
        )
    output = settings.assistant_max_output_tokens
    if state.input_tokens + state.output_tokens + size + output > settings.assistant_max_tokens:
        raise AssistantUpstreamError("the answer exceeded its token budget", reason="token_budget")
    if not definition.has_verified_price():
        raise AssistantUpstreamError(
            "the assistant model has no configured price", reason="model_failed"
        )
    # UTF-8 bytes bound token count; reserve the highest cache-write multiplier.
    reservation = cost_accumulator.turn_cost_usd(
        definition.price_model, input_tokens=0, output_tokens=output, cache_creation_1h_tokens=size
    )
    if state.spent + reservation > settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError(
            "the answer exhausted its model cost budget", reason="cost_ceiling"
        )
    return reservation


def _room(
    state: State,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    definition: service.Definition,
    *,
    took: float,
    ends_at: float | None,
) -> bool:
    """Whether the answer has room for one more model turn: a turn is left under
    `assistant_max_steps`, its request passes `_reserve`'s token, context and cost bounds,
    and a turn that takes `took` seconds ends before `ends_at`."""
    if state.turns >= settings.assistant_max_steps:
        return False
    if ends_at is not None and asyncio.get_running_loop().time() + took >= ends_at:
        return False
    try:
        _reserve(state, _size(messages, descriptors), definition)
    except AssistantUpstreamError:
        return False
    return True


def _account(
    state: State,
    turn: models.Turn,
    model: str,
    reserve: float,
    generation: Any,
) -> None:
    if not turn.sent:
        generation.record_accounting(usage_status="not_sent", price_model=model)
        return
    usage = turn.reported_usage()
    if usage is None:
        # A failed in-flight request has unknown spend. Its failed answer row holds
        # the reservation estimate, never invented token counts or a free call.
        state.spent += reserve
        cost_accumulator.report_charge(model, reserve, estimated=True)
        generation.record_accounting(
            usage_status="unknown", price_model=model, estimated_cost=reserve
        )
        return
    generation.record_accounting(
        usage_status="reported", price_model=model, reasoning_tokens=usage.reasoning
    )
    state.input_tokens += usage.total_input
    state.output_tokens += usage.output
    state.spent += cost_accumulator.turn_cost_usd(
        model,
        input_tokens=usage.input,
        output_tokens=usage.output,
        cache_read_tokens=usage.cache_read,
        cache_creation_5m_tokens=usage.cache_write_5m,
        cache_creation_1h_tokens=usage.cache_write_1h,
    )
    cost_accumulator.report_llm(
        model,
        usage.input,
        usage.output,
        cache_read=usage.cache_read,
        cache_write_5m=usage.cache_write_5m,
        cache_write_1h=usage.cache_write_1h,
    )
    # Priced under the name the ledger row is booked under (`model`), not the served
    # model the span names, so the two agree.
    generation.record_usage(
        usage.total_input,
        usage.output,
        priced=cost_accumulator.is_priced_for(model, embedding=False),
        cached_input_tokens=usage.cache_read,
        cache_write_5m_tokens=usage.cache_write_5m,
        cache_write_1h_tokens=usage.cache_write_1h,
        price_model=model,
    )


async def _model(
    state: State,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    turn: models.Turn,
    definition: service.Definition,
) -> AsyncGenerator[dict[str, Any]]:
    reserve = _reserve(state, _size(messages, descriptors), definition)
    state.turns += 1
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        # Bind attributes while opening the span so a mirrored stream can close from another task.
        with genai.generation_attrs(
            assistant_run_id=state.run_id,
            assistant_turn=str(state.turns),
            assistant_price_model=definition.price_model,
        ):
            span = stack.enter_context(
                genai.generation_span(
                    provider=definition.provider, model=definition.model, attach=False
                )
            )
        stream = models.model_for(definition.provider, definition.model).stream(
            messages, descriptors, settings.assistant_max_output_tokens, turn
        )
        try:
            async with contextlib.aclosing(stream):
                while (text := await _next_text(stream, state.carried)) is not None:
                    yield {
                        "object": "chat.completion.chunk",
                        "id": state.run_id,
                        "model": definition.model,
                        "choices": [{"index": 0, "delta": {"content": text}}],
                    }
            turn.check()
            state.spans.extend(turn.citations)
        finally:
            if turn.sent:
                span.note_attempt()
            _account(state, turn, definition.price_model, reserve, span)
    if state.spent > settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError("the model exceeded its reserved cost", reason="cost_ceiling")
    if state.input_tokens + state.output_tokens > settings.assistant_max_tokens:
        raise AssistantUpstreamError("the model exceeded its token budget", reason="token_budget")
    if turn.usage is not None and turn.usage.output > settings.assistant_max_output_tokens:
        raise AssistantUpstreamError(
            "the model exceeded its output token cap", reason="output_token_cap"
        )
    yield _event(
        "loom.model",
        state,
        turn=state.turns,
        attempts=1,
        duration_ms=int((time.monotonic() - started) * 1000),
        usage_status="reported",
        reasoning_tokens=turn.usage.reasoning if turn.usage else None,
    )


async def _next_text(stream: AsyncIterator[str], carried: set[tuple[str, str]]) -> str | None:
    """The stream's next text, None at its end. The turn's request is sent inside, judged
    by the namespaces its receipts' text was read from; the block never spans a yield, so
    a stream another task closes leaves nothing set."""
    with endpoint_posture.carrying(carried):
        return await anext(stream, None)


def _append(
    messages: list[dict[str, Any]],
    calls: list[models.ToolCall],
    receipts: list[Receipt],
    *,
    vertex_parts: list[dict[str, Any]] | None = None,
    sends_search_results: bool = False,
) -> None:
    """The model's tool calls and their results. On a route that sends search results, a
    document read's message also carries the documents it read as `search_results` and
    the rest of its result as `details`; its `content` stays whole, for the context
    bound."""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [call.wire() for call in calls],
    }
    if vertex_parts is not None:
        message["vertex_parts"] = vertex_parts
    messages.append(message)
    for call, receipt in zip(calls, receipts, strict=True):
        tool_message: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": call.id,
            "content": json.dumps(receipt.result, ensure_ascii=False),
        }
        if sends_search_results:
            sent, details = documents(receipt.op, receipt.result)
            if sent:
                tool_message |= {"search_results": sent, "details": details}
        messages.append(tool_message)


async def _call(
    tools: Tools, op: str, args: dict[str, Any], *, origin: str, state: State
) -> Receipt:
    # Host context and model tools pass the same operation transport and its spend
    # checks. The answer's admission bit and token are fixed before this work.
    from server.assistant.app.runtime import _afford

    await _afford(tools.org, tools.namespace)
    with provider_budget.limited(settings.assistant_answer_ceiling_usd - state.spent) as budget:
        try:
            receipt = await tools.call(op, args, origin=origin)
        finally:
            state.spent += budget.cost_usd
    if receipt.op.startswith("code."):
        state.carried.add(tools.code_scope())
    # What the result holds of other namespaces' stored text, noted where the call put it
    # in its answer or handed it to a model: records of a kind the call noted no namespace
    # for are of no single namespace, whatever else it noted.
    state.carried |= receipt.quoted
    if _records_held(receipt) - receipt.quoted_records:
        state.carried.add((tools.org, endpoint_posture.UNNAMED))
    return receipt


def _records_held(receipt: Receipt) -> set[endpoint_posture.RecordKind | Literal["unknown"]]:
    """The kinds of record another namespace stores that a result holds beside the
    answer's own rows (`endpoint_posture.RecordKind`): `tracker` for a code search's
    history items with the tracker's; for a memory.ask answered from a record, the kind
    each of its keys names (`ask_record_keys.record_kind`), and `unknown`, which no call
    notes, for a key of no known form or an answer with no key."""
    if receipt.op == "code.search":
        # the predicate the search handler notes the tracker by
        return {"tracker"} if holds_tracker_records(receipt.result.get("history")) else set()
    if receipt.op != "memory.ask" or receipt.result.get("source") != "record":
        return set()
    keys = receipt.result.get("memory_keys") or []
    return {record_kind(str(key)) or "unknown" for key in keys} or {"unknown"}


async def _host_context(
    tools: Tools,
    plan: context.Plan,
    messages: list[dict[str, Any]],
    state: State,
    *,
    sends_search_results: bool,
) -> AsyncGenerator[dict[str, Any]]:
    """Each call of the host's `plan`, added to `messages` as a model's call would be.
    Host-owned retrieval happens before the first model request. No model must choose to
    load context, and no secondary model is invoked to make the plan."""
    # Imported here: the registry imports this module through the assistant's ops.
    from server.operations.registry import OPERATIONS_BY_NAME

    for index, (op, args) in enumerate(plan):
        if state.spent >= settings.assistant_answer_ceiling_usd:
            raise AssistantUpstreamError(
                "the answer exhausted its tool cost budget", reason="cost_ceiling"
            )
        name = OPERATIONS_BY_NAME[op].mcp_tool_name
        receipt = await _call(tools, name, args, origin="host_context", state=state)
        call = models.ToolCall(f"host-context-{index}", name, json.dumps(args))
        _append(messages, [call], [receipt], sends_search_results=sends_search_results)
        yield _event(
            "loom.context",
            state,
            operation=op,
            origin=receipt.origin,
            duration_ms=receipt.duration_ms,
        )


def _retry(state: State, tools: Tools, text: str, checked: Checked) -> list[dict[str, Any]]:
    """The messages a correction turn adds for a final `text` whose check failed: the text
    back, and one message naming each failure, which invites a read when a tool call, a
    turn to read and one to write are left."""
    reads = (
        state.turns + 2 <= settings.assistant_max_steps
        and tools.calls_used < settings.assistant_max_tool_calls
    )
    message = corrections.message(checked.failures, checked.unknown_names, reads=reads)
    return [{"role": "assistant", "content": text}, {"role": "user", "content": message}]


def _void(state: State, checked: Checked) -> dict[str, Any]:
    """The `loom.text_retry` event that voids the answer's text for its correction turn.
    The voided text's provider spans cite nothing the answer keeps, and the log line holds
    the failure names and a count of unknown names, no citation or name text."""
    state.spans.clear()
    log.info(
        "assistant correction turn: run=%s failures=%s unknown_names=%d",
        state.run_id,
        ",".join(sorted({failure for _, failure in checked.failures})),
        len(checked.unknown_names),
    )
    return _event("loom.text_retry", state)


def _refused(tools: Tools, requests: list[tuple[models.ToolCall, dict[str, Any]]]) -> bool:
    """Whether `Tools.call` refuses one of a turn's requests before sending it: an input or
    scope its tool refuses, or a repeat of a completed request or of an earlier request of
    the turn. Judged before any of them runs."""
    keys = set(tools.seen)
    for call, args in requests:
        key = tools.signature(call.name, args)
        if key is None or key in keys:
            return True
        keys.add(key)
    return False


async def _reads(
    tools: Tools,
    turn: models.Turn,
    requests: list[tuple[models.ToolCall, dict[str, Any]]],
    messages: list[dict[str, Any]],
    state: State,
    sends_search_results: bool,
) -> AsyncGenerator[dict[str, Any]]:
    """A model turn's `requests` run in order, each followed by its `loom.tool` event, then
    added to `messages` with their results (`_append`). Refused when no model turn is left
    to read the results, or once the answer has spent its cost budget."""
    if state.turns >= settings.assistant_max_steps:
        raise AssistantUpstreamError(
            "the answer exhausted its model step budget", reason="step_budget"
        )
    receipts = []
    for call, args in requests:
        if state.spent >= settings.assistant_answer_ceiling_usd:
            raise AssistantUpstreamError(
                "the answer exhausted its tool cost budget", reason="cost_ceiling"
            )
        receipt = await _call(tools, call.name, args, origin="model_tool", state=state)
        receipts.append(receipt)
        yield _event(
            "loom.tool",
            state,
            operation=receipt.op,
            origin=receipt.origin,
            duration_ms=receipt.duration_ms,
        )
    _append(
        messages,
        turn.calls,
        receipts,
        vertex_parts=turn.vertex_parts,
        sends_search_results=sends_search_results,
    )


def _arguments(call: models.ToolCall, offered: set[str], seen: set[str]) -> dict[str, Any]:
    if call.name not in offered:
        raise AssistantUpstreamError(
            "the model requested a tool outside its context", reason="model_failed"
        )
    if call.id in seen:
        raise AssistantUpstreamError("the model reused a tool call id", reason="model_failed")
    try:
        arguments = json.loads(call.arguments)
        if not isinstance(arguments, dict):
            raise ValueError("not an object")
    except ValueError as e:
        raise AssistantUpstreamError(
            "the model returned malformed tool arguments", reason="model_failed"
        ) from e
    seen.add(call.id)
    return arguments


async def run(
    org: str,
    namespace: str,
    token: str,
    asker: str,
    history: list[dict[str, str]],
    state: State,
    *,
    reads_mirrors: bool = False,
    members: tuple[str, ...] = (),
    offers_live: bool = False,
    ends_at: float | None = None,
    check: Callable[[str], Awaitable[Checked]],
    citation_retry: bool = True,
    require_quotes: bool = False,
) -> AsyncGenerator[dict[str, Any]]:
    """The answer's host context, then its model turns and the tools they ask for, over
    `members`, the answer's set with `namespace` first (that namespace alone when empty).
    The tools of an answer whose token `reads_mirrors` serve the set's mirrored
    documents under it, from whichever mirror holds them when they read, so its turns
    carry text no namespace names (`endpoint_posture.UNNAMED`). An answer that
    `offers_live` lists `live.query`, whose requests never wait past `ends_at`, the
    answer's end in the event loop's time.

    `check` checks the final text's citations and names (`State.checked`). When one
    fails and `citation_retry` is on, the answer gets one correction turn if it has room
    for one (`_room`): `loom.text_retry` voids the text so far and the model writes the
    answer again from a message naming each failure. It may read first when a turn and a
    tool call are left for that. A correction turn that cannot finish ends the answer with
    its first text: one that asks to read with no turn left to write in or for more tool
    calls than are left, whose reads leave no room for the next request, or that the
    answer would refuse for what the model wrote or a tool returned. A bound it meets
    anyway or a provider's refusal (`_REFUSES_CORRECTION`) still refuses the answer.
    `require_quotes` tells the model every doc, memory and live citation must carry a
    quote."""
    set_query_tag("assistant.native")
    tools = Tools(org, namespace, token, state.run_id, members, ends_at=ends_at)
    state.receipts = tools.receipts
    # Its tool results may hold any namespace of its set's text: each turn is judged by
    # them too.
    state.carried.update((org, ns) for ns in tools.members[1:])
    if reads_mirrors:
        state.carried.add((org, endpoint_posture.UNNAMED))
    # One definition for the whole answer: its tool messages are shaped for its route,
    # so a live change of provider or model applies from the next answer.
    definition = service.current_definition()
    sends_search_results = definition.provider in models.SEARCH_RESULT_PROVIDERS
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _system(definition, asker, require_quotes)},
        *history,
    ]
    plan = context.initial([m["content"] for m in history if m["role"] == "user"])
    descriptors = tools.descriptors(context.relevant({op for op, _ in plan}, live=offers_live))
    offered = {t["function"]["name"] for t in descriptors}
    call_ids = {f"host-context-{index}" for index in range(len(plan))}
    async with contextlib.aclosing(
        _host_context(tools, plan, messages, state, sends_search_results=sends_search_results)
    ) as host:
        async for frame in host:
            yield frame
    loop = asyncio.get_running_loop()
    # The first final text while its correction turn runs.
    voided: _Voided | None = None
    try:
        for _ in range(settings.assistant_max_steps):
            started = loop.time()
            turn = models.Turn()
            async with contextlib.aclosing(
                _model(state, messages, descriptors, turn, definition)
            ) as output:
                async for frame in output:
                    yield frame
            if not turn.calls:
                state.checked = checked = await check(turn.text)
                took = loop.time() - started
                retry = (
                    []
                    if checked.ok or not citation_retry or voided is not None
                    else _retry(state, tools, turn.text, checked)
                )
                if retry and _room(
                    state, messages + retry, descriptors, definition, took=took, ends_at=ends_at
                ):
                    voided = _Voided(turn.text, checked, took)
                    yield _void(state, checked)
                    messages += retry
                    continue
                for frame in _end(state, definition):
                    yield frame
                return
            # Every request of the turn is checked before any of them runs.
            requests = [(call, _arguments(call, offered, call_ids)) for call in turn.calls]
            # A correction turn that cannot finish leaves the loop before its reads run.
            if voided is not None and (
                state.turns >= settings.assistant_max_steps
                or tools.calls_used + len(requests) > settings.assistant_max_tool_calls
                or _refused(tools, requests)
            ):
                break
            if turn.text.strip():
                raise AssistantUpstreamError(
                    "the model mixed answer text with tool requests", reason="model_failed"
                )
            async with contextlib.aclosing(
                _reads(tools, turn, requests, messages, state, sends_search_results)
            ) as reads:
                async for frame in reads:
                    yield frame
            if voided is not None and not _room(
                state, messages, descriptors, definition, took=voided.took, ends_at=ends_at
            ):
                break
        else:
            raise AssistantUpstreamError(
                "the answer exhausted its model step budget", reason="step_budget"
            )
    except AssistantUpstreamError as e:
        # A correction turn refused for what the model wrote or a tool returned ends on
        # the first text too.
        if voided is None or e.extra["reason"] in _REFUSES_CORRECTION:
            raise
        log.info(
            "assistant correction turn refused: run=%s reason=%s", state.run_id, e.extra["reason"]
        )
    # Only a correction turn that cannot finish gets here.
    assert voided is not None
    for frame in _restored(state, voided, definition):
        yield frame
