"""A composite read's call (docs/features/knowledge.md, Running a composite read).

`live.query` hands each call of `<namespace>/composite/<name>` in a namespace the caller
reads to `route`, which runs the name's approved digest. The parameters bind to the
declaration's types. The parts run in dependency waves, the parts of a wave at once, each
under the call's one deadline. Each part runs its own op's registered handler in process
under the caller's identity, so the op's validation, receipts and answer shape hold. Before
it runs, a part passes the caller's reach on its namespace (a part out of reach answers as
one naming a namespace that does not exist), the read-scope rule and the policy gate a
direct call of its op passes, and leaves the restricted-access audit row that call leaves.
A live part in a namespace the caller reads and the request's audience does not answers
`skipped: audience` instead, as its call sent alone does, and the call reports whether the
audience alone kept it from `ok` (`_audience_alone`). A part that fails answers its own
status and reason, and the others still return. The parts of one `live.query` request run
at most `PARTS_AT_ONCE` at a time, across its calls.

The entry is fitted to the call's share of the reply budget, the last part's result left
out first, and only the parts whose result the entry keeps record their read receipts. A
name the caller cannot run (none approved, removed, or unreadable) answers as an unknown
operation does, so a caller learns nothing of which composites exist.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import pydantic

from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.code.domain import units
from server.core import ch, request_work
from server.core.errors import LoomServerError, ValidationError
from server.core.read_envelope import (
    NARROWING_REASONS,
    Applied,
    Coverage,
    Cut,
    LegCoverage,
    LegState,
    ReplyBudget,
    budget_share,
    current_budget,
    present_coverage,
    selected_legs,
)
from server.identity.app import policy_gate
from server.identity.app.restricted_access import note_restricted_access
from server.identity.domain import read_scope
from server.knowledge.app import catalog_admin
from server.knowledge.domain import catalog_card
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.live.api.models import (
    CallStatus,
    CompositePart,
    CompositeRef,
    LiveCallIn,
    LiveCallResult,
    LiveCallStats,
    LiveQueryOutput,
)
from server.live.app import query
from server.live.app.reach import LiveReach
from server.memory.app import read_receipts

log = logging.getLogger(__name__)

# not a setting: what a live part leaves of the call's deadline, so its own call answers
# cut_off before the call's timer stops it
LIVE_RESERVE_MS: Final = 100
# not a setting: the least share of the reply budget a part runs under
REPLY_FLOOR_CHARS: Final = 2_000
# not a setting: the parts one live.query request runs at once, across its composite calls,
# so one request holds a few of the store's connections, as a direct call holds one
PARTS_AT_ONCE: Final = 8
# The serving read's statements, attributed in the query log as a step of the request's.
SERVING_TAG: Final = "knowledge.composite.serving"
# The `transport` of the restricted-access audit row a part leaves: a part runs in process,
# inside the `live.query` call that came over HTTP or MCP.
PART_TRANSPORT: Final = "composite"
# The fields a composite call takes; every other belongs to its parts' ops.
_CALL_FIELDS: Final = frozenset({"id", "op", "params", "estimate_only"})
_EXTRA_FIELD_TEXT: Final = (
    "A composite call takes id, op and params; {field} belongs to its parts' ops, which the "
    "declaration sets."
)
NO_ESTIMATE_TEXT: Final = (
    "A composite call runs its parts and has no estimate; call it again without estimate_only."
)
# not a setting: the widest time an entry names, in ms, past any request's deadline
# (`live_query_deadline_max_s` is at most 600 s)
WIDEST_MS: Final = 999_999
# The keys an entry names a time at: a part's and the call's `elapsed_ms`, a leg's `ms`.
_TIME_KEYS: Final = frozenset({"elapsed_ms", "ms"})
REPLY_TOO_SMALL_TEXT: Final = (
    "Sent alone, this composite call needs a reply_chars of {min_reply_chars} to answer its "
    "entry with every part's result left out, more than the reply budget allows ({bound_by}). "
    "Ask for a larger reply_chars when the bound is the call's."
)
# A live part's call answer keys the part itself answers.
_LIVE_OWN: Final = frozenset({"id", "status", "reason", "receipt"})
# A part's status as its coverage leg's state.
_LEG_STATES: Final[Mapping[CallStatus, LegState]] = {
    "ok": "searched",
    "partial": "partial",
    "cut_off": "cut_off",
    "rate_limited": "rate_limited",
    "refused": "refused",
    "unavailable": "unavailable",
    "not_found": "not_found",
    "skipped": "skipped",
}
# The part slots of each live.query request (`PARTS_AT_ONCE`), by the request's reach, the
# one object `live.query` hands each of its calls' routers; gone with the request.
_SLOTS: weakref.WeakKeyDictionary[LiveReach, asyncio.Semaphore] = weakref.WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class PartRun:
    """One part's answer, what later parts select of its result, and its handler's held
    read receipts (None for a part that answered nothing)."""

    wire: CompositePart
    # Never on the wire: by select, None for a column the result does not have.
    outputs: Mapping[str, list[Any] | None] = field(default_factory=dict)
    receipts: read_receipts.PartScope | None = None
    # Never on the wire: the items its result holds; None for a part that answered nothing.
    hits: int | None = None


@dataclass(frozen=True, slots=True)
class CompositeCall:
    """A composite call's answer: refused with no part run, or every part's."""

    name: str
    digest: str
    status: CallStatus
    reason: str | None = None
    rewrite: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    coverage: Coverage | None = None
    receipt: str | None = None
    parts: list[PartRun] | None = None
    elapsed_ms: int = 0
    upstream_calls: int = 0
    # Whether the request's audience alone kept the call from `ok` (`_audience_alone`).
    audience_alone: bool = False


@dataclass(frozen=True, slots=True)
class _CallRun:
    """What every part of one composite call runs with."""

    org: str
    namespace: str
    decl: dom.Declaration
    # The call's parameters as bound.
    args: Mapping[str, Any]
    reach: LiveReach
    # The request's deadline, a `time.monotonic()` reading.
    deadline: float
    # Each part's share of the reply budget; None for no budget.
    share: int | None
    slots: asyncio.Semaphore


async def route(
    org: str, namespace: str, name: str, call: LiveCallIn, reach: LiveReach, deadline: float
) -> LiveCallResult:
    """`live.query`'s router of the reserved name `composite`, for a namespace it admitted
    the caller on: the call of composite `name`, fitted to the call's share of the reply
    budget, each part whose result it keeps recording its read receipts; the unknown
    operation's entry for a name no approved digest serves, and `cut_off`/`deadline`,
    naming nothing, when the deadline passed before the name was read."""
    cid = call.id or ""
    try:
        run = await run_call(org, namespace, name, call, reach=reach, deadline=deadline)
    except TimeoutError:
        return LiveCallResult(id=cid, op=call.address, status="cut_off", reason="deadline")
    if run is None:
        return query.not_found(cid, call.address)
    entry = _entry(cid, call.address, run)
    budget = current_budget()
    if budget.chars is not None:
        # Off the event loop: each measure dumps every result the entry holds.
        entry = await asyncio.to_thread(fit_entry, entry, budget)
    if entry.parts:
        for part, wire in zip(run.parts or (), entry.parts, strict=True):
            if part.receipts is not None and wire.result is not None:
                await read_receipts.keep_part(part.receipts)
    return entry


async def run_call(
    org: str,
    namespace: str,
    name: str,
    call: LiveCallIn,
    *,
    reach: LiveReach,
    deadline: float,
) -> CompositeCall | None:
    """The call of composite `name` of `namespace`, whose reader the caller is: None when
    no approved digest serves (none approved, removed, or a stored declaration that does
    not parse); refused, with no part run, for an estimate, a field a composite call does
    not take or parameters that do not bind; else every part's answer. Only after the
    serving read, so a caller that cannot run the composite learns nothing from its
    fields. Raises TimeoutError when the serving read outlives `deadline`."""
    async with asyncio.timeout(_left_s(deadline)):
        with ch.query_step_tag(SERVING_TAG):
            rows = await store.serving(org, [namespace], names=[name], cap=1)
    row = rows[0] if rows else None
    decl = dom.from_json(row.name, row.description, row.declaration) if row else None
    if row is None or decl is None:
        return None
    if call.estimate_only:
        return _refused(row, "estimate_unsupported", {"text": NO_ESTIMATE_TEXT})
    if extra := sorted(call.model_fields_set - _CALL_FIELDS):
        rewrite = {
            "param": extra[0],
            "schema": None,
            "value": None,
            "text": _EXTRA_FIELD_TEXT.format(field=extra[0]),
        }
        return _refused(row, "param_invalid", rewrite)
    try:
        # A default the card leaves out is not sent to the parts or answered in `params`.
        args = dom.bind_params(served(decl), call.params)
    except ValidationError as e:
        rewrite = {k: e.extra.get(k) for k in ("param", "schema", "value")} | {"text": e.message}
        return _refused(row, "param_invalid", rewrite)
    began = time.perf_counter()
    chars = current_budget().chars
    ctx = _CallRun(
        org=org,
        namespace=namespace,
        decl=decl,
        args=args,
        reach=reach,
        deadline=deadline,
        share=None if chars is None else max(REPLY_FLOOR_CHARS, chars // len(decl.parts)),
        slots=_slots(reach),
    )
    by_id = {p.id: p for p in decl.parts}
    done: dict[str, PartRun] = {}
    for wave in dom.waves(decl):
        # Each part answers its own errors, so one never cancels the others.
        async with asyncio.TaskGroup() as tg:
            tasks = {pid: tg.create_task(_part(ctx, by_id[pid], done)) for pid in wave}
        done |= {pid: t.result() for pid, t in tasks.items()}
    runs = [done[p.id] for p in decl.parts]
    wires = [r.wire for r in runs]
    return CompositeCall(
        name=row.name,
        digest=row.digest,
        status=dom.call_status([(w.status, w.reason) for w in wires]),
        params=args,
        coverage=_coverage(runs),
        receipt=dom.call_receipt(namespace, row.name, row.digest, args, [w.receipt for w in wires]),
        parts=runs,
        elapsed_ms=request_work.ms_since(began),
        upstream_calls=sum(_upstream_calls(w) for w in wires),
        audience_alone=_audience_alone(decl, done),
    )


def served(decl: dom.Declaration) -> dom.Declaration:
    """The declaration as its card serves it: each text a refusing finding holds now left
    out, as a source card leaves out such a text (`catalog_admin.summary_for`)."""
    names, said = catalog_admin.registry_names(), catalog_admin.phrases()
    caught = [
        at
        for at, text, most in dom.card_texts(decl)
        if catalog_card.caught_at_read(
            text, field=at, max_chars=most, registry_names=names, phrases=said
        )
    ]
    return dom.without_texts(decl, caught) if caught else decl


def _refused(row: store.CompositeRow, reason: str, rewrite: dict[str, Any]) -> CompositeCall:
    """The call of composite `row` refused for `reason`, with no part run."""
    return CompositeCall(
        name=row.name, digest=row.digest, status="refused", reason=reason, rewrite=rewrite
    )


def _left_s(deadline: float) -> float:
    """The seconds left until `deadline`, a `time.monotonic()` reading; none once past."""
    return max(0.0, deadline - time.monotonic())


def _slots(reach: LiveReach) -> asyncio.Semaphore:
    """The part slots of the live.query request `reach` is the reach of."""
    slots = _SLOTS.get(reach)
    if slots is None:
        slots = _SLOTS[reach] = asyncio.Semaphore(PARTS_AT_ONCE)
    return slots


def _entry(cid: str, op: str, run: CompositeCall) -> LiveCallResult:
    entry = LiveCallResult(
        id=cid,
        op=op,
        status=run.status,
        reason=run.reason,
        rewrite=run.rewrite,
        composite=CompositeRef(name=run.name, digest=run.digest, receipt=run.receipt),
        params=run.params,
        coverage=run.coverage,
        parts=None if run.parts is None else [p.wire for p in run.parts],
        stats=None
        if run.parts is None
        else LiveCallStats(elapsed_ms=run.elapsed_ms, upstream_calls=run.upstream_calls),
    )
    entry._audience_alone = run.audience_alone
    return entry


def fit_entry(entry: LiveCallResult, budget: ReplyBudget) -> LiveCallResult:
    """`entry` within `budget`, measured as `live.query` measures its reply
    (`units.text_block_chars`). While it measures more, the result of the last part that
    still holds one is left out: null, the part marked `truncated`, its status, coverage
    and receipt kept. The entry then names the cut, `dropped` the parts left out, with no
    `next`: the parts' results are read by calling again with a larger budget. Each result
    is measured once, alone, and the entry again only when the results left out should
    cover what it is over. An entry still over `budget` with every result left out is
    refused `reply_budget_too_small`, as a call whose first row does not fit is, with the
    `reply_chars` that serves it sent alone (`query.alone_chars`): the entry is measured
    with every time it names at its widest, since the call sent again takes its own. The
    refusal keeps the entry's `stats`: its parts ran. No budget, or an entry that fits, is
    returned as it is. `live.query` places the entry in its reply as it comes and never
    cuts it."""
    if budget.chars is None or not entry.parts:
        return entry
    over = _measure(entry, budget) - budget.chars
    if over <= 0:
        return entry
    # The parts that hold a result, the last first: the entry leaves out a prefix of them.
    held = [i for i in reversed(range(len(entry.parts))) if entry.parts[i].result is not None]
    fitted = entry
    for n, i in enumerate(held, 1):
        over -= units.text_block_chars(entry.parts[i].result, budget)
        if over <= 0 or n == len(held):
            fitted = _left_out(entry, held[:n], budget)
            over = _measure(fitted, budget) - budget.chars
            if over <= 0:
                return fitted
    least = query.alone_chars() + _measure(fitted, budget, widest_times=True)
    bound_by = budget.bound_by or "call"
    rewrite = {
        "min_reply_chars": least,
        "bound_by": bound_by,
        "text": REPLY_TOO_SMALL_TEXT.format(min_reply_chars=least, bound_by=bound_by),
    }
    composite = entry.composite.model_copy(update={"receipt": None}) if entry.composite else None
    return LiveCallResult(
        id=entry.id,
        op=entry.op,
        status="refused",
        reason="reply_budget_too_small",
        rewrite=rewrite,
        composite=composite,
        stats=entry.stats,
    )


def _left_out(entry: LiveCallResult, at: list[int], budget: ReplyBudget) -> LiveCallResult:
    """`entry` with the results of its parts at `at` left out and the cut named."""
    parts = list(entry.parts or ())
    for i in at:
        parts[i] = parts[i].model_copy(update={"result": None, "truncated": True})
    cut = Cut(reason=budget.cut_reason, dropped=len(at))
    return entry.model_copy(update={"parts": parts, "truncated": True, "cut": cut})


def _measure(entry: LiveCallResult, budget: ReplyBudget, *, widest_times: bool = False) -> int:
    dumped = entry.model_dump(mode="json")
    return units.text_block_chars(_widest_times(dumped) if widest_times else dumped, budget)


def _widest_times(dumped: Any) -> Any:
    """`dumped`, an entry's JSON, with every time it names at its widest (`WIDEST_MS`)."""
    if isinstance(dumped, dict):
        return {
            k: WIDEST_MS if k in _TIME_KEYS and isinstance(v, int) else _widest_times(v)
            for k, v in dumped.items()
        }
    if isinstance(dumped, list):
        return [_widest_times(v) for v in dumped]
    return dumped


# ---- one part


async def _part(ctx: _CallRun, part: dom.Part, done: Mapping[str, PartRun]) -> PartRun:
    """Part `part`'s answer, every step of it under the call's deadline: its wait for a
    slot, its checks and its handler."""
    began = time.perf_counter()
    timer = asyncio.timeout(_left_s(ctx.deadline))
    try:
        async with timer:
            return await _run_part(ctx, part, done, began)
    except TimeoutError:
        if timer.expired():
            return _failed(part, "cut_off", "deadline", began)
        return _failed(part, "unavailable", "timeout", began)  # a timer of the handler's own
    except Exception as e:  # noqa: BLE001 — one part's failure must not fail the composite call
        # The error's text may hold a value the part read: its class alone.
        log.warning("composite part %s/%s failed: %s", ctx.decl.name, part.id, type(e).__name__)
        return _failed(part, "unavailable", "internal_error", began)


async def _run_part(
    ctx: _CallRun, part: dom.Part, done: Mapping[str, PartRun], began: float
) -> PartRun:
    from server.operations.registry import OPERATIONS_BY_NAME  # the registry imports this module

    sources = dom.part_sources(part)
    if unrun := dom.unrun_reason([(done[s].wire.status, done[s].wire.reason) for s in sources]):
        return _skipped(part, unrun)
    picked = {s: done[s].outputs for s in sources}
    bound = [picked[b.part].get(b.select) for b in part.bindings if b.part]
    if any(values is None for values in bound):
        return _skipped(part, "input_unavailable")
    if bound and not any(bound):
        return _skipped(part, "input_empty")
    op = OPERATIONS_BY_NAME.get(dom.PART_OPS[part.kind])
    if op is None:
        return _failed(part, "unavailable", "not_configured", began)
    bounds = dom.list_bounds(_input_schema(op.input_model), part)
    request, applied = dom.bind(part, ctx.args, picked, bounds)
    ns = dom.part_namespace(part.kind, request, ctx.namespace)
    async with ctx.slots:
        # A verdict that could not be read counts as out of reach.
        if await ctx.reach.admits(ns, op.required_role) is not True:
            # A live part answers as its call sent alone does (`query.resolve`).
            if part.kind == "live" and await ctx.reach.cut_for_audience(ns):
                return _skipped(part, "audience")
            return _missing(part)
        auth = current_auth()
        await note_restricted_access(
            auth, op=op.name, org=ctx.org, namespace=ns, transport=PART_TRANSPORT
        )
        if not read_scope.nested_call_served(op.name, auth, audience=auth_reach.narrowed()):
            return _failed(part, "refused", "not_permitted", began)
        payload = dom.op_payload(part.kind, ctx.org, ns, part.id, request)
        if part.kind == "live":
            left_ms = int(_left_s(ctx.deadline) * 1000) - LIVE_RESERVE_MS
            if left_ms < 1:
                return _failed(part, "cut_off", "deadline", began)
            payload["deadline_ms"] = left_ms
        try:
            model, _ = read_scope.pin_read_filters(op.input_model.model_validate(payload), auth)
        except pydantic.ValidationError:  # a bound value of the wrong type
            return _failed(part, "refused", "invalid_request", began)
        # An input model's own refusal, or a read scope that does not resolve.
        except LoomServerError as e:
            return _failed(part, _status_of(e), dom.part_reason(e.code), began)
        if not await policy_gate.admits_nested(op, model, ctx.org, ns):
            return _failed(part, "refused", "policy", began)
        try:
            # A live part stores no handle: the entry may leave its result out after it ran.
            with (
                read_receipts.apart() as receipts,
                budget_share(ctx.share),
                query.without_handles(),
                ch.query_step_tag(op.name),
            ):
                out = await op.handler(model)
        except policy_gate.PolicyForbiddenError:
            return _failed(part, "refused", "policy", began)
        except LoomServerError as e:
            if e.status_code == 404:  # such as a live operation removed since the approval
                return _missing(part)
            if e.extra.get("reason") == "limit_exceeded":
                # A handler limit below what the declaration binds refuses the part as a
                # direct call is refused, with the limit to narrow to.
                limit = {k: e.extra.get(k) for k in ("setting", "limit", "sent")}
                return _failed(part, "refused", "limit_exceeded", began, rewrite=limit)
            return _failed(part, _status_of(e), dom.part_reason(e.code), began)
    return _returned(ctx.decl, part, op.name, request, out, applied, began, receipts)


@functools.cache
def _input_schema(model: type[pydantic.BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _status_of(e: LoomServerError) -> CallStatus:
    if e.code == "RATE_LIMITED":
        return "rate_limited"
    return "refused" if e.status_code in (400, 403, 409, 422) else "unavailable"


def _returned(
    decl: dom.Declaration,
    part: dom.Part,
    op_name: str,
    request: Mapping[str, Any],
    out: Any,
    applied: list[Applied],
    began: float,
    receipts: read_receipts.PartScope,
) -> PartRun:
    """A part whose handler answered. A search keeps its op's coverage as the part's; a
    live part answers its one call's status and reason; another part's status says
    whether its result is whole (`dom.completeness`)."""
    ms = request_work.ms_since(began)
    own = getattr(out, "coverage", None)
    status: CallStatus
    reason: str | None
    if isinstance(out, LiveQueryOutput):
        call = out.calls[0]
        status, reason = call.status, call.reason
        result = call.model_dump(mode="json", exclude_none=True)
        result = {k: v for k, v in result.items() if k not in _LIVE_OWN}
    else:
        result = out.model_dump(mode="json", exclude_none=True)
        status, reason = dom.completeness(part.kind, result, result.get("coverage"))
        if isinstance(own, Coverage):
            result.pop("coverage", None)
    hits = dom.result_count(part.kind, result)
    coverage = (
        own if isinstance(own, Coverage) else _leg_coverage(part.id, status, reason, hits, ms)
    )
    wire = CompositePart(
        id=part.id,
        kind=part.kind,
        status=status,
        reason=reason,
        coverage=coverage,
        receipt=dom.part_receipt(op_name, part.id, request, result),
        elapsed_ms=ms,
        applied=applied,
        result=result,
    )
    outputs = {sel: dom.selected(part.kind, sel, result) for sel in dom.selects_of(decl, part.id)}
    return PartRun(wire, outputs, receipts, hits)


def _leg_coverage(
    part_id: str,
    status: CallStatus,
    reason: str | None,
    hits: int | None = None,
    ms: int | None = None,
) -> Coverage:
    """A part's coverage of one leg, `part:<id>`, in its status."""
    leg = LegCoverage(
        leg=f"part:{part_id}", state=_LEG_STATES[status], reason=reason, hits=hits, ms=ms
    )
    return present_coverage([leg], empty=not hits, view="summary", narrowed=auth_reach.narrowed())


def _failed(
    part: dom.Part,
    status: CallStatus,
    reason: str,
    began: float,
    *,
    rewrite: dict[str, Any] | None = None,
) -> PartRun:
    """A part that answered nothing, in `status` for `reason`."""
    return PartRun(
        CompositePart(
            id=part.id,
            kind=part.kind,
            status=status,
            reason=reason,
            rewrite=rewrite,
            coverage=_leg_coverage(part.id, status, reason),
            elapsed_ms=request_work.ms_since(began),
        )
    )


def _skipped(part: dom.Part, reason: str) -> PartRun:
    """A part not run for `reason`: a part it reads from did not answer, or found
    nothing, or the request's audience alone cut a live part's namespace."""
    return PartRun(
        CompositePart(
            id=part.id,
            kind=part.kind,
            status="skipped",
            reason=reason,
            coverage=_leg_coverage(part.id, "skipped", reason),
        )
    )


def _missing(part: dom.Part) -> PartRun:
    """A part whose namespace the caller cannot read, built from the part alone: no
    namespace, time or message, so it equals the part of a namespace that does not
    exist."""
    return PartRun(
        CompositePart(
            id=part.id,
            kind=part.kind,
            status="not_found",
            coverage=_leg_coverage(part.id, "not_found", None),
        )
    )


def _coverage(runs: list[PartRun]) -> Coverage:
    """The call's coverage: one leg `part:<id>` per part, in its status, with its hits and
    its time, 0 for a part that did not run, so which legs name a time never turns on how
    fast the parts ran (`fit_entry` measures them at their widest)."""
    legs = [
        LegCoverage(
            leg=f"part:{r.wire.id}",
            state=_LEG_STATES[r.wire.status],
            reason=r.wire.reason,
            hits=r.hits,
            ms=r.wire.elapsed_ms,
        )
        for r in runs
    ]
    return present_coverage(
        legs,
        empty=not any(leg.hits for leg in legs),
        view="summary",
        narrowed=auth_reach.narrowed(),
    )


def _audience_alone(decl: dom.Declaration, done: Mapping[str, PartRun]) -> bool:
    """Whether the request's audience alone kept the call from `ok`: a live part was
    skipped for it, and each other part answered whole, was held back for it
    (`_held_for_audience`), was narrowed away (`NARROWING_REASONS`), or was skipped
    `input_unavailable` only because a part it reads from was held back for the audience.
    A part read partly for another reason, or skipped for a column that a part that
    answered does not have, failed on its own."""
    wires = [done[p.id].wire for p in decl.parts]
    if ("skipped", "audience") not in {(w.status, w.reason) for w in wires}:
        return False
    held: set[str] = set()
    # `parse` refused every forward reference, so a part's sources are decided before it.
    for part, w in zip(decl.parts, wires, strict=True):
        if _held_for_audience(w) or (
            w.reason == "input_unavailable"
            and all(_held_input(b, done, held) for b in part.bindings if b.part)
        ):
            held.add(part.id)
        elif w.status != "ok" and not (w.status == "skipped" and w.reason in NARROWING_REASONS):
            return False
    return True


def _held_for_audience(w: CompositePart) -> bool:
    """Whether part `w` was skipped or read partly for the audience alone: every leg of its
    coverage the request selected and that was not searched reads `audience`. A search
    part's reason is only its first such leg's (`dom.completeness`)."""
    unsearched = (leg for leg in selected_legs(w.coverage.legs) if leg.state != "searched")
    return (
        w.reason == "audience"
        and w.status in ("skipped", "partial")
        and all(leg.reason == "audience" for leg in unsearched)
    )


def _held_input(b: dom.Binding, done: Mapping[str, PartRun], held: set[str]) -> bool:
    """Whether binding `b` of a part not run leaves its skip to the audience: the part it
    reads answered with a value to bind, was held back for the audience, or found nothing."""
    source = done[b.part]
    if source.wire.status in dom.ANSWERED:
        return source.outputs.get(b.select) is not None
    return b.part in held or source.wire.reason == "input_empty"


def _upstream_calls(w: CompositePart) -> int:
    """The requests a live part's call sent upstream."""
    stats = w.result.get("stats") if w.kind == "live" and w.result is not None else None
    return int(stats.get("upstream_calls") or 0) if isinstance(stats, Mapping) else 0
