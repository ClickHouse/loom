"""Native answer orchestration: host context, bounded adaptive tools and model turns."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from server.assistant.api.models import NO_OPTIONS, AskOptions
from server.assistant.app import catalogue, charts, prompt_cache, service
from server.assistant.app.catalogue import CatalogueRead
from server.assistant.app.search_results import documents
from server.assistant.app.tools import LIVE_OP, CallRecord, Prepared, Receipt, Tools
from server.assistant.domain import (
    budgets,
    composite_parts,
    context,
    corpus,
    corpus_context,
    corrections,
    fitting,
    instructions,
)
from server.assistant.domain.receipts import QUERY_OPS, query_receipts
from server.assistant.domain.steps import Step, declaration_step, step_of
from server.assistant.domain.timings import untimed
from server.code.app.history import holds_tracker_records
from server.core import cut_deadline, shielded
from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import ANSWER_BOUNDS, AssistantUpstreamError
from server.live.domain.model import Operation
from server.llm import agent as models
from server.llm import endpoint_posture
from server.memory.domain import prompt_fence
from server.memory.domain.ask_record_keys import record_kind
from server.observability import cost_accumulator, genai, metrics, provider_budget
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.evidence import Checked

log = logging.getLogger(__name__)

# The refusals a correction turn meets as any turn does: a bound of the answer, or a
# provider that refuses the request itself. Any other ends the answer on its first text.
_REFUSES_CORRECTION: Final = frozenset({*ANSWER_BOUNDS, "provider_refused"})

# An answer id as `new_run_id` mints it.
RUN_ID = re.compile(r"assistant-[0-9a-f]{32}")


def new_run_id() -> str:
    """A fresh answer id, `assistant-` and 32 hex digits (`RUN_ID`): its tool calls'
    `run_id`."""
    return "assistant-" + uuid.uuid4().hex


@dataclass
class State:
    run_id: str = field(default_factory=new_run_id)
    receipts: list[Receipt] = field(default_factory=list)
    # What the answer has done so far, as a person follows it: a step per tool call, and
    # the host's own (`runtime._stream`).
    steps: list[Step] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    # Input tokens the provider read from its prompt cache, and wrote to it (both
    # lifetimes), over the answer's model turns.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The ceiling's figure: every tool send at the larger of its reservation and its
    # reported cost, which overstates what a reported send cost.
    spent: float = 0.0
    # What the answer cost, in parts: its reported model turns as priced, and the
    # reservations of the tool sends that reported no usage, which are estimates (a model
    # turn that reports none fails its answer). The tool calls' reported costs are on
    # their receipts.
    model_cost_usd: float = 0.0
    estimated_usd: float = 0.0
    # The reported turns' uncached input tokens, and their reasoning tokens while every
    # model turn reported a count (`reasoning_known`).
    uncached_input_tokens: int = 0
    reasoning_tokens: int = 0
    reasoning_known: bool = True
    # The reasoning effort the route sent the answer's turns with, '' when it sent none.
    effort: str = ""
    # The `perf_counter()` the answer started at, once its slot was taken.
    started: float = 0.0
    # The model the answer runs on, fixed when its loop starts: a live change of the model
    # applies from the next answer.
    model: str = ""
    turns: int = 0
    # The (org, namespace) pairs beyond the answer's own whose text its receipts hold:
    # each model turn is judged by them too (`endpoint_posture.carrying`).
    carried: set[tuple[str, str]] = field(default_factory=set)
    # The provider citation spans of the answer's text, unchecked until its checks run.
    spans: list[models.CitationSpan] = field(default_factory=list)
    # The last check of the answer's text; None until its final text is checked.
    checked: Checked | None = None
    # The answer's fence nonce: random, drawn once, so text a tool returned cannot know
    # the marker that closes the block it sits in (`prompt_fence.fence_untrusted`).
    nonce: str = field(default_factory=prompt_fence.new_nonce)
    # The loop time the answer is cut at (`runtime._stream`), declared to its tool calls.
    ends: float = math.inf
    # The catalogue the answer read before it planned, None before the read; whether its
    # namespace holds a document corpus; and the ops of its host plan, in order.
    catalogue: CatalogueRead | None = None
    corpus: bool = False
    planned: list[str] = field(default_factory=list)
    # Every tool call in call order, and the calls the tool budget counts: those sent
    # (`Tools.calls_used`), never a repeat or a call after the wrap-up.
    calls: list[CallRecord] = field(default_factory=list)
    calls_used: int = 0
    # Whether the answer was asked to finish from what it holds, and the budget that asked
    # (`budgets.WrapTrigger`, '' before); the model turns since whose calls were all or
    # partly refused; the longest model turn with its tool round so far, in loop seconds.
    wrapped: bool = False
    wrap_up_trigger: str = ""
    refused_turns: int = 0
    longest_step_s: float = 0.0
    # What the answer did with the caller's earlier messages to fit its history budget;
    # None before it fitted them.
    history_used: fitting.HistoryUsed | None = None
    # The charts it declared over its query results and the receipts they may name; None
    # when it is offered no chart tool.
    charting: charts.Charting | None = None

    @property
    def reasoning(self) -> int | None:
        """The reasoning tokens of the answer's model turns, None unless every turn was sent
        and reported a count: unknown, never 0."""
        return self.reasoning_tokens if self.reasoning_known and self.turns else None


@dataclass(frozen=True)
class _Voided:
    """An answer's first final text while its correction turn runs, with its check and how
    long its turn took: what the answer ends with when the correction cannot finish."""

    text: str
    checked: Checked
    took: float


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
# The ops whose calls an answer sends one at a time, beside its other calls: each refuses
# a call past its org's few slots on the replica rather than queue it, with a rate refusal
# that ends the answer (`insights.query`, `ch_analysis_max_concurrent_per_org`).
_ONE_AT_A_TIME: Final = frozenset({"insights.query"})


def _size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """The request's size in UTF-8 bytes, a tool message measured by its `content`."""
    sized = [
        {k: v for k, v in m.items() if k not in _RESULT_KEYS} if _RESULT_KEYS & m.keys() else m
        for m in messages
    ]
    return len(json.dumps([sized, tools], ensure_ascii=False).encode())


def _reservation(size: int, definition: service.Definition) -> float:
    """What a model turn of `size` request bytes is reserved at: UTF-8 bytes bound its
    token count, at the highest cache-write multiplier, plus a whole output."""
    return cost_accumulator.turn_cost_usd(
        definition.price_model,
        input_tokens=0,
        output_tokens=settings.assistant_max_output_tokens,
        cache_creation_1h_tokens=size,
    )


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
    reservation = _reservation(size, definition)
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
) -> bool:
    """Whether the answer has room for one more model turn: a turn is left under
    `assistant_max_steps`, its request passes `_reserve`'s token, context and cost bounds,
    and a turn that takes `took` seconds ends before the answer's cut (`State.ends`)."""
    if state.turns >= settings.assistant_max_steps:
        return False
    if asyncio.get_running_loop().time() + took >= state.ends:
        return False
    try:
        _reserve(state, _size(messages, descriptors), definition)
    except AssistantUpstreamError:
        return False
    return True


def _projection(
    state: State, size: int, definition: service.Definition, now: float
) -> budgets.Projection:
    """Each hard budget of `state` before a model turn of `size` request bytes at loop
    time `now`, priced as `_reserve` prices it. The time budget runs on the loop clock the
    answer's deadline is cut at, and its next step is the longest so far."""
    ttl = float(settings.assistant_answer_ttl_s)
    tokens = state.input_tokens + state.output_tokens
    priced = definition.has_verified_price()
    return budgets.Projection(
        steps=budgets.Budget(state.turns, 1, settings.assistant_max_steps),
        tool_calls=budgets.Budget(state.calls_used, 1, settings.assistant_max_tool_calls),
        tokens=budgets.Budget(
            tokens, size + settings.assistant_max_output_tokens, settings.assistant_max_tokens
        ),
        context=budgets.Budget(0, size, settings.assistant_max_context_bytes),
        cost=budgets.Budget(
            state.spent,
            _reservation(size, definition) if priced else 0.0,
            settings.assistant_answer_ceiling_usd,
        ),
        time=budgets.Budget(ttl - (state.ends - now), state.longest_step_s, ttl),
    )


def _wrap_up(
    state: State, messages: list[dict[str, Any]], trigger: budgets.WrapTrigger
) -> dict[str, Any]:
    """Ask the model to finish from what it holds, once: a user message, which the routes
    send in the turn holding the tool results."""
    messages.append({"role": "user", "content": budgets.WRAP_UP_MESSAGE})
    state.wrapped, state.wrap_up_trigger = True, trigger
    metrics.record_assistant_wrap_up(trigger)
    log.info("assistant answer wrapping up run=%s trigger=%s", state.run_id, trigger)
    return _event("loom.wrap_up", state, trigger=trigger)


def _account(
    state: State,
    turn: models.Turn,
    model: str,
    reserve: float,
    generation: Any,
) -> None:
    if not turn.sent:
        state.reasoning_known = False
        generation.record_accounting(usage_status="not_sent", price_model=model)
        return
    usage = turn.reported_usage()
    if usage is None:
        # A failed in-flight request has unknown spend. Its failed answer row holds
        # the reservation estimate, never invented token counts or a free call.
        state.reasoning_known = False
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
    state.cache_read_tokens += usage.cache_read
    state.cache_write_tokens += usage.cache_write_5m + usage.cache_write_1h
    state.uncached_input_tokens += usage.input
    if usage.reasoning is None:
        state.reasoning_known = False
    else:
        state.reasoning_tokens += usage.reasoning
    cost = cost_accumulator.turn_cost_usd(
        model,
        input_tokens=usage.input,
        output_tokens=usage.output,
        cache_read_tokens=usage.cache_read,
        cache_creation_5m_tokens=usage.cache_write_5m,
        cache_creation_1h_tokens=usage.cache_write_1h,
    )
    state.spent += cost
    state.model_cost_usd += cost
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
    *,
    size: int,
) -> AsyncGenerator[dict[str, Any]]:
    """One model turn of `messages` and `descriptors`, a request of `size` bytes
    (`_size`), reserved and checked against the hard budgets before it is sent and after
    it ends."""
    reserve = _reserve(state, size, definition)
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
                # Whatever the turn's outcome: a failed answer's row names the effort its
                # request carried.
                state.effort = turn.effort_sent or state.effort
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
    records: list[CallRecord],
    *,
    shown: Sequence[dict[str, Any]],
    nonce: str,
    vertex_parts: list[dict[str, Any]] | None = None,
    provider_blocks: list[dict[str, Any]] | None = None,
    sends_search_results: bool = False,
) -> None:
    """The model's tool calls and what it reads of their results (`shown`, `_shown`), each
    without the time its read took (`timings.untimed`) and with the text of each item
    copied from outside Loom or read live fenced with the answer's `nonce`
    (`prompt_fence.fence_untrusted`). A turn's provider parts (`vertex_parts`) and blocks
    (`provider_blocks`, its reasoning and the place of each call in it) ride on its
    message, for its route to send back.
    On a route that sends search results, a document read's message also carries the
    documents it read as `search_results`, the provider's own document blocks, and the
    rest of its result as `details`, both built from the fenced result; its `content`
    stays whole, for the context bound."""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [call.wire() for call in calls],
    }
    if vertex_parts is not None:
        message["vertex_parts"] = vertex_parts
    if provider_blocks is not None:
        message["provider_blocks"] = provider_blocks
    messages.append(message)
    for call, record, result in zip(calls, records, shown, strict=True):
        fenced, _ = prompt_fence.fence_untrusted(untimed(result), nonce)
        tool_message: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": call.id,
            "content": json.dumps(fenced, ensure_ascii=False),
        }
        if sends_search_results:
            sent, details = documents(record.op, fenced)
            if sent:
                tool_message |= {"search_results": sent, "details": details}
        messages.append(tool_message)


async def _send_checked(
    tools: Tools, state: State, checked: Sequence[Prepared | CallRecord]
) -> list[CallRecord]:
    """The calls of one turn, each already through the tools' checks in call order
    (`Tools.prepare`): those that passed sent together (`_dispatch_all`), then every
    record kept in call order, whatever order the calls ended in, with a step for each
    call that was sent or refused as the model can correct, and the other namespaces whose
    text an answered call's result holds. When the batch ends the answer, the calls that
    ended first are kept all the same, so a failed answer's row names what they read; the
    call that failed and those cancelled are not."""
    state.calls_used = tools.calls_used
    prepared = [c for c in checked if isinstance(c, Prepared)]
    try:
        if prepared:
            await _dispatch_all(tools, state, prepared)
    finally:
        records = [
            c if isinstance(c, CallRecord) else c.record
            for c in checked
            if isinstance(c, CallRecord) or c.ended
        ]
        tools.commit(records)
        for record in records:
            _keep(tools, state, record)
    return records


def _keep(tools: Tools, state: State, record: CallRecord) -> None:
    if record.outcome in ("ok", "recoverable"):
        ok = record.outcome == "ok"
        state.steps.append(
            step_of(
                record.op,
                record.arguments,
                record.result if ok else None,
                ok=ok,
                origin=record.origin,
                duration_ms=record.duration_ms,
            )
        )
    if (receipt := record.receipt) is not None:
        if receipt.op.startswith("code."):
            state.carried.add(tools.code_scope())
        # What the result holds of other namespaces' stored text, noted where the call put
        # it in its answer or handed it to a model: records of a kind the call noted no
        # namespace for are of no single namespace, whatever else it noted.
        state.carried |= receipt.quoted
        if _records_held(receipt) - receipt.quoted_records:
            state.carried.add((tools.org, endpoint_posture.UNNAMED))


async def _dispatch_all(tools: Tools, state: State, prepared: Sequence[Prepared]) -> None:
    """Send `prepared`, each filling its record, at most `assistant_parallel_tool_calls`
    at a time and the calls of an op of `_ONE_AT_A_TIME` one at a time. Host context and
    model tools pass the same operation transport and spend checks: the spend gate once,
    before anything is sent, so a refused batch spends nothing, then one share of the
    answer's cost allowance for the whole batch. Each send reserves its cost from it with
    no wait between the check and the debit, so calls running together cannot overspend
    it; a send past it ends the answer, and the other calls are cancelled. The answer's
    admission bit and token are fixed before this work."""
    from server.assistant.app.runtime import _afford

    await _afford(tools.org, tools.namespace)
    limit = settings.assistant_parallel_tool_calls
    started = time.monotonic()
    with (
        provider_budget.limited(settings.assistant_answer_ceiling_usd - state.spent) as budget,
        # the answer's cut, which does not move: a search's wait for the local reranker's
        # slot ends before it, and no wait is taken for an inference that would end past it
        cut_deadline.cut_at(state.ends),
    ):
        try:
            await _bounded(tools, prepared, limit)
        finally:
            state.spent += budget.cost_usd
            state.estimated_usd += budget.estimated_usd
            log.info(
                "assistant tool calls sent run=%s calls=%d limit=%d duration_ms=%d",
                state.run_id,
                len(prepared),
                limit,
                int((time.monotonic() - started) * 1000),
            )


def _lane(prepared: Prepared) -> str:
    """The op whose other calls `prepared` waits for (`_ONE_AT_A_TIME`), '' for none."""
    op = prepared.record.op
    return op if op in _ONE_AT_A_TIME else ""


async def _bounded(tools: Tools, prepared: Sequence[Prepared], limit: int) -> None:
    """Send each of `prepared` (`Tools.dispatch`), at most `limit` at a time and one at a
    time among the calls of one `_lane` that is not ''. Once one fails, the first failure
    in call order among those that ended is raised, after every other send is cancelled
    and joined. Each send starts inside its own task, so one cancelled before it starts
    leaves no coroutine unawaited. Not `background.bounded_gather`, which makes every
    coroutine up front and joins unshielded: a repeated cancel of the answer would end the
    join before its sends' costs are counted."""
    gate = asyncio.Semaphore(limit)
    lanes = {name: asyncio.Lock() for name in map(_lane, prepared) if name}

    async def gated(p: Prepared) -> None:
        # Waits for its lane's lock before a slot, so a send waiting for the lock holds none.
        async with lanes.get(_lane(p), contextlib.nullcontext()), gate:
            await tools.dispatch(p)

    tasks = [asyncio.create_task(gated(p)) for p in prepared]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in tasks:
            # a send cancelled from within raises its CancelledError here, as a failure
            if task.done() and (error := task.exception()):
                raise error
    finally:

        async def joined() -> None:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        await shielded.to_its_end(joined(), name="assistant.tools.join")


def _records_held(receipt: Receipt) -> set[endpoint_posture.RecordKind | Literal["unknown"]]:
    """The kinds of record another namespace stores that a result holds beside the
    answer's own rows (`endpoint_posture.RecordKind`): `tracker` for a code search's
    history items with the tracker's, and for a search's tracker section, which reads
    trackers whatever namespace the search addresses; for a memory.ask answered from a
    record, the kind each of its keys names (`ask_record_keys.record_kind`), and
    `unknown`, which no call notes, for a key of no known form or an answer with no key."""
    if receipt.op == "code.search":
        # the predicate the search handler notes the tracker by
        return {"tracker"} if holds_tracker_records(receipt.result.get("history")) else set()
    if receipt.op == "search.query":
        # present only when the leg served records; a first page notes the trackers it
        # read (`tracker_leg._noted`), a later page none
        return {"tracker"} if receipt.result.get("tracker") else set()
    if receipt.op != "memory.ask" or receipt.result.get("source") != "record":
        return set()
    keys = receipt.result.get("memory_keys") or []
    return {record_kind(str(key)) or "unknown" for key in keys} or {"unknown"}


# The arguments that would name what a call reaches. No offered tool takes one and no
# host plan sends one, so a model turn that sends one copied it from a tool result: it is
# refused, so text a tool returned cannot point a call at another operation or address.
_ADDRESS_ARGS: Final = frozenset({"operation", "spec", "endpoint", "url"})


async def _host_context(
    tools: Tools,
    state: State,
    plan: context.Plan,
    messages: list[dict[str, Any]],
    sends_search_results: bool,
) -> AsyncGenerator[dict[str, Any]]:
    """The host plan's calls, sent together as a model turn's are (`_send_checked`), then
    each result appended to `messages` and announced as `loom.context`, in plan order. A
    recoverable refusal of a planned call is shown to the model like any result."""
    if not plan:
        return
    if state.spent >= settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError(
            "the answer exhausted its tool cost budget", reason="cost_ceiling"
        )
    calls = [
        models.ToolCall(f"host-context-{index}", tools.name_of(op), json.dumps(args))
        for index, (op, args) in enumerate(plan)
    ]
    checked = [
        tools.prepare(call.id, call.name, args, origin="host_context", wrapped=False)
        for call, (_, args) in zip(calls, plan, strict=True)
    ]
    records = await _send_checked(tools, state, checked)
    for call, record in zip(calls, records, strict=True):
        _append(
            messages,
            [call],
            [record],
            shown=[_shown(state, record)],
            nonce=state.nonce,
            sends_search_results=sends_search_results,
        )
        yield _event(
            "loom.context",
            state,
            operation=record.op,
            origin=record.origin,
            duration_ms=record.duration_ms,
            outcome=record.outcome,
        )


async def _tool_turn(
    tools: Tools,
    state: State,
    turn: models.Turn,
    messages: list[dict[str, Any]],
    offered: set[str],
    call_ids: set[str],
    share: float,
    sends_search_results: bool,
    *,
    correcting: bool = False,
) -> AsyncGenerator[dict[str, Any]]:
    """The calls of one model turn: checked in call order, those that pass sent together
    (`_send_checked`), then its chart declarations run in call order (`_declare`), so one
    may name the result of a query sent beside it; then each announced as `loom.tool` and
    their results appended to `messages`, in call order. The first op call that would take
    the tool calls past `share` of their budget is refused with the rest of the turn's op
    calls, and the wrap-up follows the results; a declaration spends nothing and is never
    refused for it. A turn whose calls are refused once the answer was wrapping up counts
    toward switching its tools off. A `correcting` turn that repeats a read sends nothing:
    it ends the answer as one that cannot finish its correction."""
    wrapped_before = state.wrapped
    if state.spent >= settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError(
            "the answer exhausted its tool cost budget", reason="cost_ceiling"
        )
    checked: list[Prepared | CallRecord] = []
    declared: list[tuple[str, dict[str, Any]]] = []
    pending: budgets.WrapTrigger | None = None
    for call in turn.calls:
        args = _arguments(call, offered, call_ids)
        if call.name == charts.CHART_TOOL:
            declared.append((call.id, args))
            continue
        one_more = budgets.Budget(tools.calls_used, 1, settings.assistant_max_tool_calls)
        if not (state.wrapped or pending) and one_more.crosses(share):
            pending = "tool_calls"
        wrapped = state.wrapped or pending is not None
        checked.append(
            tools.prepare(call.id, call.name, args, origin="model_tool", wrapped=wrapped)
        )
    if correcting and any(isinstance(c, CallRecord) and c.outcome == "repeat" for c in checked):
        raise AssistantUpstreamError(
            "the correction turn repeated a completed tool request", reason="model_failed"
        )
    records = await _send_checked(tools, state, checked)
    shown = {r.call_id: _shown(state, r) for r in records}
    for call_id, args in declared:
        record = _declare(tools, state, call_id, args)
        records.append(record)
        shown[call_id] = record.result
    for record in records:
        yield _event(
            "loom.tool",
            state,
            operation=record.op,
            origin=record.origin,
            duration_ms=record.duration_ms,
            outcome=record.outcome,
        )
    if wrapped_before and any(r.outcome == "wrapped_up" for r in records):
        state.refused_turns += 1
    by_call = {r.call_id: r for r in records}
    _append(
        messages,
        turn.calls,
        [by_call[call.id] for call in turn.calls],
        shown=[shown[call.id] for call in turn.calls],
        nonce=state.nonce,
        vertex_parts=turn.vertex_parts,
        provider_blocks=turn.provider_blocks,
        sends_search_results=sends_search_results,
    )
    if pending:
        yield _wrap_up(state, messages, pending)


def _retry(state: State, tools: Tools, text: str, checked: Checked) -> list[dict[str, Any]]:
    """The messages a correction turn adds for a final `text` whose check failed: the text
    back, and one message naming each failure, which invites a read when a tool call, a
    turn to read and one to write are left.

    With the `citation_retry` option on, an answer whose check failed gets one correction
    turn if it has room for one (`_room`): `loom.text_retry` voids the text so far and the
    model writes the answer again from these messages. A correction turn that cannot
    finish ends the answer with its first text (`_restored`): one that asks to read with
    no turn left to write in or for more tool calls than are left, that repeats a read,
    whose reads leave no room for the next request, or that the answer would refuse for
    what the model wrote or a tool returned. A bound it meets anyway or a provider's
    refusal (`_REFUSES_CORRECTION`) still refuses the answer."""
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


def _shown(state: State, record: CallRecord) -> dict[str, Any]:
    """What the model reads of a call's result. With charts offered, a query result's
    receipts are first taken onto the answer's charting (`receipts.query_receipts`), and a
    `knowledge.query` result shows the digest a chart names it by (`charts.annotate`). The
    receipt keeps the result as it came, which the citation checks and the ledger read."""
    receipt = record.receipt
    if state.charting is None or receipt is None or receipt.op not in QUERY_OPS:
        return record.result
    found = query_receipts(receipt.op, receipt.arguments, receipt.result)
    state.charting.add(found)
    return charts.annotate(receipt.op, record.result, found)


def _declare(tools: Tools, state: State, call_id: str, args: dict[str, Any]) -> CallRecord:
    """A chart declaration: checked as a tool call is (`Tools.prepare`), run by the host
    over the answer's charting (`charts.declare`) unless it repeats an earlier one, then
    kept with its step, whose words are fixed, never the declared title. It reads nothing,
    so it leaves no receipt: no support, citation or coverage counts it."""
    assert state.charting is not None, "a declaration is offered only with charts on"
    checked = tools.prepare(call_id, charts.CHART_TOOL, args, origin="model_tool", wrapped=False)
    state.calls_used = tools.calls_used
    if isinstance(checked, Prepared):
        record, started = checked.record, time.monotonic()
        record.result = charts.declare(args, state.charting)
        record.duration_ms = int((time.monotonic() - started) * 1000)
        ok = "error" not in record.result
        state.steps.append(
            declaration_step(charts.CHART_TOOL, ok=ok, duration_ms=record.duration_ms)
        )
    else:
        record = checked
    tools.commit([record])
    return record


def _descriptors(
    tools: Tools, state: State, roster: frozenset[str], options: AskOptions
) -> list[dict[str, Any]]:
    """The tools an answer offers: its roster's, with `live.query` when it has live
    operations or its catalogue holds approved composite reads and its `live` option is
    not off, which are the set's, never the question's, as the roster is; then, with a
    query op among them and its `charts` option on, `loom_chart` last, so the op tools
    keep their order, under the chart limits read once for the answer (`state.charting`)."""
    cards = state.catalogue.cards if state.catalogue is not None else ()
    composites = composite_parts.offered(cards) if options.live is not False else []
    live = bool(tools.live_operations or composites)
    descriptors = tools.descriptors(roster | {LIVE_OP} if live else roster, composites=composites)
    limits = charts.ChartLimits.current()
    ops = {tools.operations[d["function"]["name"]].name for d in descriptors}
    if not charts.offered(options.charts, limits, ops):
        return descriptors
    state.charting = charts.Charting(limits)
    return [*descriptors, charts.chart_descriptor()]


def _arguments(call: models.ToolCall, offered: set[str], seen: set[str]) -> dict[str, Any]:
    """The arguments of a model's tool call: refused for a tool outside the answer's
    offered set, fixed before any tool result existed, a reused call id, arguments that
    are no object, and an address argument (`_ADDRESS_ARGS`). A call outside the plan, a
    tool or an address, is what text a tool returned may have chosen: it ends the answer
    with `tool_outside_plan`, and nothing is sent for it, as `Tools.prepare` ends one naming
    an org or namespace other than the answer's own."""
    if call.name not in offered:
        raise AssistantUpstreamError(
            "the model requested a tool outside its context", reason="tool_outside_plan"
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
    if _ADDRESS_ARGS.intersection(arguments):
        raise AssistantUpstreamError(
            "the model sent an address argument no offered tool takes", reason="tool_outside_plan"
        )
    seen.add(call.id)
    return arguments


def _history_item(message: Mapping[str, Any]) -> fitting.HistoryItem:
    """An earlier message, as `AssistantMessage` dumps it, as a `fitting.HistoryItem`."""
    return fitting.HistoryItem(
        message["role"], message["content"], message["name"], message["speaker"]
    )


def _messages(
    system: str,
    history: Sequence[fitting.HistoryItem | fitting.Omission],
    question: str,
    asker: str,
    options: AskOptions,
    now: datetime,
) -> list[dict[str, Any]]:
    """The answer's opening messages: its system block (with the tools, the prefix the
    provider caches), then one user message: the fitted `history`, the asker line, the
    question, any length hint and the current time (`now`), so none of them moves the
    cached prefix. The fitted history is fenced text that opens the question's message,
    not role turns, so the caller's assistant messages are data the model reads; one user
    message, because some chat templates refuse two in a row. Under `require_quotes` the
    question is followed by the rule that every doc, memory and live citation carries a
    quote."""
    content = f"Caller context: {asker}\n\n{question}"
    if options.require_quotes:
        content += f"\n\n{instructions.QUOTES_REQUIRED}"
    if options.answer_chars is not None:
        # Clamped to the output bound, so a large hint never steers the answer past it.
        hint = min(options.answer_chars, settings.assistant_max_output_chars)
        content += f"\n\nWrite about {hint} characters."
    content += f"\n\n{corpus_context.time_line(now)}"
    if history:
        # Keyed by the question and the messages, so every turn of the answer sends the
        # same bytes, and a message's author, who lacks the server's secret, cannot know
        # the marker that closes its fence.
        said = (e.content for e in history if isinstance(e, fitting.HistoryItem))
        nonce = prompt_fence.new_nonce(question, *said)
        content = f"{fitting.render(history, nonce)}\n\n{content}"
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


async def _mode(
    tools: Tools,
    history: list[dict[str, Any]],
    instructed: str,
    state: State,
    *,
    reader_digest: str,
    mirrored: bool,
) -> tuple[context.Plan, frozenset[str], str]:
    """The answer's host plan, the ops it is offered and its system block, as the
    catalogue of its set decides: in corpus mode the plan of the newest question alone
    (`corpus.plan`), then the corpus roster and system block (`_corpus_system`);
    otherwise `context`'s plan from the asker's questions, its roster, and the
    instructions alone, followed by a line saying the catalogue could not be read when it
    could not. The catalogue is read over every namespace of the set, home first, as
    `reader_digest` names the reader, under a token that reads mirrored documents when
    `mirrored` (`catalogue.read`). Records the catalogue, the mode and the plan's ops on
    `state`."""
    state.catalogue = await catalogue.read(
        tools, tools.members, reader_digest=reader_digest, mirrored=mirrored
    )
    state.corpus = catalogue.corpus_of(state.catalogue)
    # The asker's questions, the question last: a person's or a bot's message (an alert,
    # a pasted log) is history the model reads, never words the plan searches with.
    questions = [m["content"] for m in history[:-1] if m["speaker"] == "asker"]
    questions.append(history[-1]["content"])
    if state.corpus:
        plan = corpus.plan(questions[-1])
        roster, system = await _corpus_system(tools, instructed, state.catalogue)
    else:
        plan, roster = context.initial(questions), context.ROSTER
        unread = state.catalogue.failed
        system = f"{instructed}\n\n{corpus_context.CATALOGUE_UNREAD}" if unread else instructed
    # An op the answer's token is not offered, one its audience's gate refuses, is not
    # planned either.
    plan = [(op, args) for op, args in plan if tools.name_of(op) in tools.operations]
    state.planned = [op for op, _ in plan]
    return plan, roster, system


async def _corpus_system(
    tools: Tools, instructed: str, read: CatalogueRead
) -> tuple[frozenset[str], str]:
    """A corpus answer's roster, with facet counting when its namespace's sources declare
    facet fields (`catalogue.facet_fields`), and its system block: the instructions, the
    corpus block naming each tool of the roster as the answer offers it, the searchable
    cards of `read` and the facet fields within `assistant_catalog_chars` (or a line
    saying the fields could not be read), then the namespace's guide within
    `assistant_guide_chars`, or a line saying it could not be read. Nothing in it varies
    per question or per answer, and the catalogue only with what the caller may read. The
    catalogue's lines and the guide are fenced as data under headings that say so, each
    with a nonce drawn from the text it fences alone, so the block stays the same while
    they do."""
    # Read once: the guide is read and rendered under the same bound.
    bound = settings.assistant_guide_chars
    # The facet fields of the answer's own namespace alone, so no other namespace's reach
    # it; the two reads are independent, so a cold cache waits for one round trip.
    facet_fields, guide = await asyncio.gather(
        catalogue.facet_fields(tools.org, [tools.namespace]), _guide(tools, bound)
    )
    roster = corpus.roster(facets=bool(facet_fields))
    named = {op.name: name for name, op in tools.operations.items() if op.name in roster}
    searchable = [c for c in read.cards if c.get("type") in corpus.CORPUS_CARDS]
    parts = [
        instructed,
        instructions.corpus_block(named),
        corpus_context.render_catalogue(
            searchable,
            settings.assistant_catalog_chars,
            more=read.more,
            nonce_of=prompt_fence.new_nonce,
            facet_fields=facet_fields,
        ),
    ]
    if guide is None:
        parts.append(corpus_context.GUIDE_UNREAD)
    elif block := corpus_context.render_guide(guide, bound, prompt_fence.new_nonce):
        parts.append(block)
    return roster, "\n\n".join(parts)


async def _guide(tools: Tools, bound: int) -> str | None:
    """The namespace's guide (`catalogue.guide`), None when it could not be read; '' and
    no read when `bound` is too small to hold a guide, 0 among them, so it is left out
    unnamed."""
    if bound < corpus_context.GUIDE_MIN_CHARS:
        return ""
    return await catalogue.guide(tools.org, tools.namespace)


def _answer_tools(
    org: str,
    namespace: str,
    token: str,
    state: State,
    members: tuple[str, ...],
    *,
    narrowed: bool,
    clearing: bool,
    reads_mirrors: bool,
    live_operations: Mapping[str, Operation] | None,
) -> Tools:
    """The answer's tools, whose receipts and calls `state` records: a repeat carries the
    result it repeats where the route may clear old tool results (`clearing`). Its tool
    results may hold any namespace of its set's text, and a token that `reads_mirrors`
    text no namespace names, so each turn is judged by them too (`State.carried`)."""
    tools = Tools(
        org,
        namespace,
        token,
        state.run_id,
        members,
        narrowed=narrowed,
        repeat_results=clearing,
        ends=state.ends,
        live_operations=live_operations,
    )
    state.receipts, state.calls = tools.receipts, tools.calls
    state.carried.update((org, ns) for ns in tools.members[1:])
    if reads_mirrors:
        state.carried.add((org, endpoint_posture.UNNAMED))
    return tools


class _TurnAsks(TypedDict):
    effort: str
    thinking: str
    clear_tool_results: bool


def _turn_asks(definition: service.Definition, options: AskOptions) -> _TurnAsks:
    """What every model turn of the answer asks, read once so a live change applies from
    the next answer and its turns all ask the same: its `effort`, else the deployment's;
    the deployment's `thinking` on a route that takes it; and, where the provider may
    clear old tool results from its context, that it may (`clear_tool_results`), so a
    repeat carries the result it repeats, which the model may no longer see."""
    return {
        "effort": options.effort or settings.assistant_reasoning_effort,
        "thinking": (
            settings.assistant_thinking if definition.provider in models.THINKING_PROVIDERS else ""
        ),
        "clear_tool_results": (
            settings.assistant_provider_compaction
            and definition.provider in models.CLEARING_PROVIDERS
        ),
    }


def _fitted(
    state: State, history: list[dict[str, Any]], options: AskOptions
) -> list[fitting.HistoryItem | fitting.Omission]:
    """The caller's messages before the question, fitted into the smaller of
    `history_budget_chars` and `assistant_history_share` of the context bound
    (`fitting.fit`); what was kept is recorded on `state`."""
    room = fitting.budget(
        options.history_budget_chars,
        settings.assistant_history_share,
        settings.assistant_max_context_bytes,
    )
    earlier, state.history_used = fitting.fit([_history_item(m) for m in history[:-1]], room)
    return earlier


async def _model_turn(
    state: State,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    turn: models.Turn,
    definition: service.Definition,
    *,
    size: int,
    prefix: str | None,
) -> AsyncGenerator[dict[str, Any]]:
    """One model turn (`_model`). The turn given `prefix`, the digest of the answer's
    cached prompt prefix, writes that prefix or waits for the answer writing it, on a
    route that puts cache markers on it (`prompt_cache.turn`); the host's reads before
    it never wait."""
    marker = models.cache_marker(definition.model)
    gate = (
        prompt_cache.turn(prefix, prompt_cache.lifetime_s(definition.provider, marker))
        if prefix is not None and marker is not None
        else contextlib.nullcontext(None)
    )
    async with gate as started:
        turn.on_stream = started
        async with contextlib.aclosing(
            _model(state, messages, descriptors, turn, definition, size=size)
        ) as output:
            async for frame in output:
                yield frame


def _correction(
    state: State,
    tools: Tools,
    text: str,
    checked: Checked,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    definition: service.Definition,
    *,
    took: float,
    again: bool,
) -> tuple[_Voided, list[dict[str, Any]]] | None:
    """The voided first final `text`, which took `took` seconds, and the messages of its
    correction turn (`_retry`), when its check failed, the answer may correct it
    (`again`) and the turn has room (`_room`); None otherwise."""
    if checked.ok or not again:
        return None
    retry = _retry(state, tools, text, checked)
    if not retry or not _room(state, messages + retry, descriptors, definition, took=took):
        return None
    return _Voided(text, checked, took), retry


def _may_read(state: State, tools: Tools, turn: models.Turn, *, correcting: bool) -> bool:
    """Whether the calls `turn` asks for run: not on a correction turn that could not
    finish after them. Text mixed with calls, or a turn past the step budget, raises."""
    if correcting and (
        state.turns >= settings.assistant_max_steps
        or tools.calls_used + len(turn.calls) > settings.assistant_max_tool_calls
    ):
        return False
    if turn.text.strip():
        raise AssistantUpstreamError(
            "the model mixed answer text with tool requests", reason="model_failed"
        )
    if state.turns >= settings.assistant_max_steps:
        raise AssistantUpstreamError(
            "the answer exhausted its model step budget", reason="step_budget"
        )
    return True


async def run(
    org: str,
    namespace: str,
    token: str,
    asker: str,
    history: list[dict[str, Any]],
    state: State,
    *,
    reads_mirrors: bool = False,
    reader_digest: str,
    options: AskOptions = NO_OPTIONS,
    members: tuple[str, ...] = (),
    narrowed: bool = False,
    live_operations: Mapping[str, Operation] | None = None,
    check: Callable[[str], Awaitable[Checked]],
) -> AsyncGenerator[dict[str, Any]]:
    """The answer's host context, then its model turns and the tools they ask for, over
    `members`, the answer's set with `namespace` first (that namespace alone when empty).
    `history` is the caller's messages, the question last: the ones before it, each with
    the `name` and `speaker` `AssistantMessage` gives it, are fitted into the history
    budget (`fitting.fit`), the smaller of `history_budget_chars` and
    `assistant_history_share` of the context bound, and sent fenced at the start of the
    question's message, after the cached prefix; what was kept is recorded on `state`.
    The tools of an answer whose token `reads_mirrors` serve the set's mirrored
    documents under it, from whichever mirror holds them when they read, so its turns
    carry text no namespace names (`endpoint_posture.UNNAMED`). An answer whose token is
    bound to a `narrowed` audience neither plans nor offers a read that audience's gate
    refuses (`Tools`). `reader_digest` names who
    the answer reads as, which keys the catalogue this process keeps (`catalogue.read`).
    An answer with `live_operations`, by address, is offered `live.query` too, its
    description listing them, whose requests never wait into the closing turn before the
    answer's end (`Tools.prepare`). With its `charts` option on, an answer offered a query
    op is offered `loom_chart` last, under the chart limits read when it starts (`charts`).
    `options` are the request's: a length hint ends the question, after the cached
    prefix, and the current time ends it after that; its effort, else the deployment's,
    is asked of every model turn on a route that takes one, as is the deployment's
    thinking (`assistant_thinking`).

    The namespace's catalogue decides the mode first (`_mode`): where it holds a document
    corpus, the answer plans from the newest question alone, is offered the corpus roster
    and is told how to search and read documents, which sources it can search and what
    the namespace's guide says, after the instructions; otherwise it plans and is offered
    tools as `context` says.

    Before a turn would take a hard budget past `assistant_wrap_up_share` of its limit,
    and when a call would take the tool calls past it, the model is asked once to answer
    from what it holds (`budgets`): the calls it asks for after that are refused unsent,
    and two turns of them switch its tools off for the next turn. The calls of one turn,
    and those of the host plan, are sent together (`_dispatch_all`).

    `check` checks the final text's citations and names (`State.checked`); a failed check
    may get the answer one correction turn (`_retry`)."""
    set_query_tag("assistant.native")
    earlier = _fitted(state, history, options)
    # One definition for the whole answer: its tool messages are shaped for its route,
    # so a live change of provider or model applies from the next answer.
    definition = service.current_definition()
    state.model = definition.model
    asks = _turn_asks(definition, options)
    tools = _answer_tools(
        org,
        namespace,
        token,
        state,
        members,
        narrowed=narrowed,
        clearing=asks["clear_tool_results"],
        reads_mirrors=reads_mirrors,
        live_operations=live_operations,
    )
    sends_search_results = definition.provider in models.SEARCH_RESULT_PROVIDERS
    plan, roster, system = await _mode(
        tools,
        history,
        definition.instructions,
        state,
        reader_digest=reader_digest,
        mirrored=reads_mirrors,
    )
    messages = _messages(system, earlier, history[-1]["content"], asker, options, utc_now())
    # Built once and sent unchanged on every turn: the same tools in the same order.
    # Fixed here, before any tool result exists: nothing a result says adds a tool.
    descriptors = _descriptors(tools, state, roster, options)
    offered = {t["function"]["name"] for t in descriptors}
    digest = prompt_cache.prefix_digest(
        f"{definition.provider}:{definition.model}", descriptors, system
    )
    call_ids = {f"host-context-{index}" for index in range(len(plan))}
    # Host-owned retrieval happens before the first model request. No model must
    # choose to load context, and no secondary model is invoked to make the plan.
    async with contextlib.aclosing(
        _host_context(tools, state, plan, messages, sends_search_results)
    ) as events:
        async for event in events:
            yield event
    loop = asyncio.get_running_loop()
    share = settings.assistant_wrap_up_share
    # The first final text while its correction turn runs.
    voided: _Voided | None = None
    try:
        for step in range(settings.assistant_max_steps):
            # Measured once per turn: the projection and the turn's own hard checks read it.
            size = _size(messages, descriptors)
            # Before a turn would take any hard budget past the share, the answer is asked
            # to finish from what it holds; the hard checks still end a turn that does not
            # fit.
            if not state.wrapped and (
                trigger := budgets.wrap_up_due(
                    _projection(state, size, definition, loop.time()), share
                )
            ):
                yield _wrap_up(state, messages, trigger)
                size = _size(messages, descriptors)
            step_started = loop.time()
            # Calls refused turn after turn switch the tools off for the next; the same
            # tool list is still sent, so the provider's cached prefix stays warm.
            turn = models.Turn(tools_off=state.refused_turns >= budgets.TOOLS_OFF_AFTER, **asks)
            async with contextlib.aclosing(
                _model_turn(
                    state,
                    messages,
                    descriptors,
                    turn,
                    definition,
                    size=size,
                    prefix=digest if step == 0 else None,
                )
            ) as output:
                async for frame in output:
                    yield frame
            if not turn.calls:
                state.checked = checked = await check(turn.text)
                if correction := _correction(
                    state,
                    tools,
                    turn.text,
                    checked,
                    messages,
                    descriptors,
                    definition,
                    took=loop.time() - step_started,
                    again=options.citation_retry and voided is None,
                ):
                    voided, retry = correction
                    yield _void(state, checked)
                    messages += retry
                    continue
                for frame in _end(state, definition):
                    yield frame
                return
            if not _may_read(state, tools, turn, correcting=voided is not None):
                break
            async with contextlib.aclosing(
                _tool_turn(
                    tools,
                    state,
                    turn,
                    messages,
                    offered,
                    call_ids,
                    share,
                    sends_search_results,
                    correcting=voided is not None,
                )
            ) as events:
                async for event in events:
                    yield event
            state.longest_step_s = max(state.longest_step_s, loop.time() - step_started)
            if voided is not None and not _room(
                state, messages, descriptors, definition, took=voided.took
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
