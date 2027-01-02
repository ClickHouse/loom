"""The worker rows of `agent_events`: the spend a pass, or one item inside it,
ran up on LLM and embedding calls.

Workers never pass through the transports' `emit_agent_event`, so this module
is also where worker spend reaches the `loom.cost.usd` / `loom.tokens`
counters (`metrics.record_cost`). Every emit drains the accumulator it reads,
so a later reader of the same context (the supervisor's pass row, or the
transport when `code.refresh wait=true` awaits a pass inside a request)
counts only what was left.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from server.core.naming import named
from server.core.token_counter import estimated_tokens

if TYPE_CHECKING:
    from server.observability.cost_accumulator import _Accumulator

log = logging.getLogger(__name__)


def spent(snap: Any) -> bool:
    """Whether a drained accumulator carries any spend: dollars, a call or tokens."""
    return bool(
        float(getattr(snap, "cost_usd", 0.0) or 0.0) > 0
        or int(getattr(snap, "llm_calls", 0) or 0) > 0
        or int(getattr(snap, "embed_tokens", 0) or 0) > 0
        or int(getattr(snap, "llm_input_tokens", 0) or 0) > 0
        or int(getattr(snap, "llm_output_tokens", 0) or 0) > 0
    )


def emit_worker_event(
    snap: Any,
    *,
    org: str,
    namespace: str,
    operation: str,
    started: float,
    success: bool = True,
    error_code: str = "",
    args: dict[str, str] | None = None,
    latency_ms: int | None = None,
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    run_id: str = "",
) -> None:
    """One `kind='worker'` AgentEvent carrying `snap`'s spend (a drained
    accumulator, or None for none), and the same spend on the cost counters.
    Raises what the emitter raises; callers are fail-quiet."""
    from server.observability import metrics
    from server.observability.events import get_emitter

    event = _worker_event(
        snap,
        org=org,
        namespace=namespace,
        operation=operation,
        started=started,
        success=success,
        error_code=error_code,
        args=args,
        latency_ms=latency_ms,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id=run_id,
    )
    get_emitter().emit(event)
    metrics.record_cost(
        operation,
        cost_usd=event.upstream_cost_usd,
        embed_tokens=event.embedding_tokens,
        llm_input_tokens=event.input_tokens,
        llm_output_tokens=event.output_tokens,
    )


async def write_worker_event(
    *,
    cost_usd: float,
    model: str,
    org: str,
    namespace: str,
    operation: str,
    started: float,
    args: dict[str, str],
    private: bool = False,
    token: str = "",
) -> None:
    """One `kind='worker'` AgentEvent of a call whose price the caller worked out
    (`cost_usd`, `model`; no tokens), committed before it returns: to loom.agent_events
    with its spend on the cost counters, or with `private` to the mirror's
    loom.agent_events_private (`events.write_private_event`, inside the private scope).
    With `token`, a write naming the token of one that landed is dropped. Raises what the
    insert raises."""
    from server.observability import events, metrics

    event = dataclasses.replace(
        _worker_event(
            None, org=org, namespace=namespace, operation=operation, started=started, args=args
        ),
        upstream_cost_usd=cost_usd,
        model=model,
    )
    if private:
        await events.write_private_event(event, token=token)
        return
    await events.write_event(event, token=token)
    metrics.record_cost(
        operation, cost_usd=cost_usd, embed_tokens=0, llm_input_tokens=0, llm_output_tokens=0
    )


def _worker_event(
    snap: Any,
    *,
    org: str,
    namespace: str,
    operation: str,
    started: float,
    success: bool = True,
    error_code: str = "",
    args: dict[str, str] | None = None,
    latency_ms: int | None = None,
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    run_id: str = "",
) -> Any:
    from server.core import source_context
    from server.observability.events import AgentEvent
    from server.observability.ledger import turn_identity
    from server.observability.run_context import clean_run_id

    # Work inside a source's turn books to the source, under the turn's id and call tag:
    # its statements' query-log CPU joins the row by the tag.
    source_turn = source_context.current()
    args = dict(args or {})
    if source_turn is not None:
        args.setdefault("source_id", source_turn.source_id)
        if source_turn.removal_id:
            args.setdefault("removal_id", source_turn.removal_id)
    if getattr(snap, "cost_estimated", False):
        args["out_cost_estimated"] = "true"
    cost = float(getattr(snap, "cost_usd", 0.0) or 0.0)
    embed_tokens = int(getattr(snap, "embed_tokens", 0) or 0)
    llm_in = int(getattr(snap, "llm_input_tokens", 0) or 0)
    llm_out = int(getattr(snap, "llm_output_tokens", 0) or 0)
    # A pass a request runs or starts books to that request's turn, after the request
    # has returned too; a pass no request started has none.
    turn = turn_identity()
    return AgentEvent(
        ts=datetime.now(UTC),
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id=clean_run_id(run_id),
        prompt_id=turn.prompt_id,
        tool_call_id=turn.tool_call_id,
        bot=turn.bot,
        audience=turn.audience,
        operation=operation,
        request_id=source_turn.turn_id if source_turn is not None else "",
        call_tag=source_turn.call_tag if source_turn is not None else "",
        latency_ms=int((time.monotonic() - started) * 1000) if latency_ms is None else latency_ms,
        success=success,
        error_code=error_code,
        kind="worker",
        args=args,
        input_tokens=llm_in,
        output_tokens=llm_out,
        embedding_tokens=embed_tokens,
        upstream_cost_usd=cost,
        model=snap.dominant_model() if snap is not None else "",
        llm_calls=int(getattr(snap, "llm_calls", 0) or 0),
        unpriced_calls=int(getattr(snap, "unpriced_calls", 0) or 0),
        cost_by_model=snap.breakdown() if snap is not None else [],
    )


def emit_worker_cost_event_for(
    *,
    org: str,
    namespace: str,
    operation: str,
    started: float,
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    run_id: str = "",
    always: bool = False,
    success: bool = True,
    error_code: str = "",
) -> None:
    """Drain the active cost accumulator into a worker event tagged with a
    real (org, namespace), when it holds any spend (with `always`, also when it holds
    none: a source turn's one row), with the work's outcome, and with the agent, user,
    session and run of the request the work was for when the worker knows them. Fail-quiet:
    a cost-event insert failing must never interrupt the worker."""
    try:
        from server.observability import cost_accumulator

        acc = cost_accumulator.current()
        snap = acc.drain() if acc is not None else None
        if not (always or spent(snap)):
            return
        emit_worker_event(
            snap,
            org=org,
            namespace=namespace,
            operation=operation,
            started=started,
            success=success,
            error_code=error_code,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
        )
    except Exception:
        log.warning("cost-event emit failed for %s", operation, exc_info=True)


@dataclass(frozen=True, slots=True)
class SpendPart:
    """Who one share of a bill belongs to, and its weight in the split."""

    org: str
    namespace: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    run_id: str = ""
    input_tokens: int = 0


def parts_of_rows(
    rows: Sequence[Mapping[str, Any]], billed: Callable[[int], Sequence[str]]
) -> list[SpendPart]:
    """One part for each scope and run among the memory `rows` of one model call, weighed by
    the texts the provider billed for them, at about four characters a token: `billed(i)`
    gives row i's, and a row with none takes no share. The bill may be any model's, so no
    one tokenizer counts it, and a share reads no tokenizer file."""
    from server.observability.run_context import clean_run_id

    groups: dict[SpendPart, list[str]] = {}
    for i, r in enumerate(rows):
        texts = billed(i)
        if not texts:
            continue
        part = SpendPart(
            org=str(r["org"]),
            namespace=str(r.get("namespace") or "-"),
            agent=str(r.get("agent") or "-"),
            user_id=str(r.get("user_id") or "-"),
            session_id=str(r.get("session_id") or "-"),
            run_id=clean_run_id(r.get("run_id")),
        )
        groups.setdefault(part, []).extend(texts)
    if len(groups) == 1:  # one part takes the bill whole: nothing to weigh
        return list(groups)
    return [
        dataclasses.replace(part, input_tokens=sum(map(estimated_tokens, own)))
        for part, own in groups.items()
    ]


def one_value(values: Iterable[str]) -> str:
    """The one value that `values` name, '' when they name none or several."""
    found = {v for v in values if named(v)}
    return found.pop() if len(found) == 1 else ""


def split_by_tokens(
    snap: _Accumulator, parts: Sequence[SpendPart]
) -> list[tuple[SpendPart, _Accumulator]]:
    """`snap` shared out by the input tokens of each of `parts`, adding up to it."""
    if len(parts) == 1:
        return [(parts[0], snap)]
    return list(zip(parts, snap.split([p.input_tokens for p in parts]), strict=True))


# not a setting: a bill's rows reach the emitter at once, and its queue drops those past 10,000.
_MAX_PARTS = 1_000


def _heaviest(parts: Sequence[SpendPart], whole: SpendPart) -> Sequence[SpendPart]:
    """`parts`, or past `_MAX_PARTS` of them the heaviest, with the rest as one of `whole`'s."""
    if len(parts) <= _MAX_PARTS:
        return parts
    ranked = sorted(parts, key=lambda p: p.input_tokens, reverse=True)
    kept, rest = ranked[: _MAX_PARTS - 1], ranked[_MAX_PARTS - 1 :]
    return [*kept, dataclasses.replace(whole, input_tokens=sum(p.input_tokens for p in rest))]


def emit_split_cost_events(
    parts_of: Callable[[], Sequence[SpendPart]],
    *,
    whole: SpendPart,
    operation: str,
    started: float,
) -> None:
    """Drain the active cost accumulator, when it holds any spend, into one worker event for
    each part of the work it paid for (`parts_of`), marked `split` when there are several:
    `estimated`, or `estimated_unpriced` when a call had no price, since that call is
    counted on one part alone. No parts, or parts that cannot be worked out, leave the
    bill to `whole`, and so do the lightest past `_MAX_PARTS`.
    Fail-quiet, as `emit_worker_cost_event_for`."""
    try:
        from server.observability import cost_accumulator

        acc = cost_accumulator.current()
        snap = acc.drain() if acc is not None else None
        if snap is None or not spent(snap):
            return
        try:
            shares = split_by_tokens(snap, _heaviest(parts_of() or [whole], whole))
            args = {}
        except Exception:
            log.warning("cost split failed for %s", operation, exc_info=True)
            shares, args = [(whole, snap)], {"split": "estimated"}
        if len(shares) > 1:
            args = {"split": "estimated_unpriced" if snap.unpriced_calls else "estimated"}
        for part, share in shares:
            if spent(share):
                emit_worker_event(
                    share,
                    org=part.org,
                    namespace=part.namespace,
                    operation=operation,
                    started=started,
                    args=args,
                    agent=part.agent,
                    user_id=part.user_id,
                    session_id=part.session_id,
                    run_id=part.run_id,
                )
    except Exception:
        log.warning("cost-event emit failed for %s", operation, exc_info=True)


async def write_marked_cost_event_for(
    *, org: str, namespace: str, operation: str, started: float
) -> None:
    """`emit_worker_cost_event_for` for work whose spend goes where a marked request's
    goes (`events.write_marked_worker_event`): the active accumulator drained into one
    marked worker row of (org, namespace), when it holds any spend, committed before it
    returns so the cap's next read counts it. The same spend goes on the cost counters
    first, as the queue's rows put it there whether or not they land, so a cancel during
    the insert still counts it. Fail-quiet, with bounded I/O."""
    import asyncio

    from server.observability import cost_accumulator, metrics
    from server.observability.events import write_marked_worker_event

    try:
        acc = cost_accumulator.current()
        snap = acc.drain() if acc is not None else None
        if not spent(snap):
            return
        event = dataclasses.replace(
            _worker_event(snap, org=org, namespace=namespace, operation=operation, started=started),
            mirror_marked=True,
        )
        metrics.record_cost(
            operation,
            cost_usd=event.upstream_cost_usd,
            embed_tokens=event.embedding_tokens,
            llm_input_tokens=event.input_tokens,
            llm_output_tokens=event.output_tokens,
        )
        # not a setting: the same bound as a mirror's own row (`write_private_cost_event_for`).
        async with asyncio.timeout(5.0):
            await write_marked_worker_event(event)
    except Exception:  # fail quiet: a lost cost row must not fail the worker
        log.warning("marked cost-event write failed for %s", operation, exc_info=True)


async def write_private_cost_event_for(
    *, org: str, namespace: str, operation: str, started: float, source_id: str = ""
) -> None:
    """Drain one mirror's spend directly to its ledger, with bounded best-effort I/O. With
    `source_id`, the row books to that source (`args['source_id']`), which the catalogue's
    cost line of a platform admin sums."""
    import asyncio

    from server.observability import cost_accumulator
    from server.observability.events import write_private_event

    acc = cost_accumulator.current()
    snap = acc.drain() if acc is not None else None
    if not spent(snap):
        return
    try:
        # not a setting: best-effort private accounting cannot delay turn cleanup indefinitely.
        async with asyncio.timeout(5.0):
            await write_private_event(
                _worker_event(
                    snap,
                    org=org,
                    namespace=namespace,
                    operation=operation,
                    started=started,
                    args={"source_id": source_id} if source_id else None,
                )
            )
    except Exception:  # noqa: BLE001 — telemetry failure must not fail a private turn
        pass
