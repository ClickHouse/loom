"""A composite read's call (docs/features/knowledge.md, Running a composite read).

`live.query` hands each call of `<namespace>/composite/<name>` in a namespace the caller
reads to `route`, which runs the name's approved digest. The parameters bind to the
declaration's types. The parts run in dependency waves, the parts of a wave at once, each
under the call's one deadline. Each part runs its own op's registered handler in process
under the caller's identity, so the op's validation, receipts and answer shape hold. Before
it runs, a part passes the caller's reach on its namespace (a part out of reach answers as
one naming a namespace that does not exist), the read-scope rule and the policy gate a
direct call of its op passes. A part that fails answers its own status and reason, and the
others still return.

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
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import pydantic

from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.code.domain import units
from server.core import ch, request_work
from server.core.errors import LoomServerError, ValidationError
from server.core.logging_config import request_id_var
from server.core.read_envelope import (
    Applied,
    Coverage,
    Cut,
    LegCoverage,
    LegState,
    ReplyBudget,
    budget_share,
    current_budget,
    present_coverage,
)
from server.identity.app.policy_gate import PolicyForbiddenError, gate, kept_labels
from server.identity.domain import read_scope
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.live.api.models import (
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
from server.operations.base import Operation

log = logging.getLogger(__name__)

# not a setting: what a live part leaves of the call's deadline, so its own call answers
# cut_off before the call's timer stops it
LIVE_RESERVE_MS: Final = 100
# not a setting: the least share of the reply budget a part runs under
REPLY_FLOOR_CHARS: Final = 2_000
# The serving read's statements, attributed in the query log.
SERVING_TAG: Final = "knowledge.composite.serving"
# The fields a composite call takes; every other belongs to its parts' ops.
_CALL_FIELDS: Final = frozenset({"id", "op", "params", "estimate_only"})
_EXTRA_FIELD_TEXT: Final = (
    "A composite call takes id, op and params; {field} belongs to its parts' ops, which the "
    "declaration sets."
)
NO_ESTIMATE_TEXT: Final = (
    "A composite call runs its parts and has no estimate; call it again without estimate_only."
)
# A live part's call answer keys the part itself answers.
_LIVE_OWN: Final = frozenset({"id", "status", "reason", "receipt"})
# A part's status as its coverage leg's state.
_LEG_STATES: Final[Mapping[str, LegState]] = {
    "ok": "searched",
    "partial": "partial",
    "cut_off": "cut_off",
    "rate_limited": "rate_limited",
    "refused": "refused",
    "unavailable": "unavailable",
    "not_found": "not_found",
    "skipped": "skipped",
}


@dataclass(frozen=True, slots=True)
class PartRun:
    """One part's answer, what later parts select of its result, and its handler's held
    read receipts (None for a part that answered nothing)."""

    wire: CompositePart
    # Never on the wire: by select, None for a column the result does not have.
    outputs: Mapping[str, list[Any] | None] = field(default_factory=dict)
    receipts: read_receipts.PartScope | None = None


@dataclass(frozen=True, slots=True)
class CompositeCall:
    """A composite call's answer: refused with no part run, or every part's."""

    name: str
    digest: str
    status: str
    reason: str | None = None
    rewrite: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    coverage: Coverage | None = None
    receipt: str | None = None
    parts: list[PartRun] | None = None
    elapsed_ms: int = 0
    upstream_calls: int = 0


async def route(
    org: str, namespace: str, name: str, call: LiveCallIn, reach: LiveReach, deadline: float
) -> LiveCallResult:
    """`live.query`'s router of the reserved name `composite`, for a namespace it admitted
    the caller on: the call of composite `name`, fitted to the call's share of the reply
    budget, each part whose result it keeps recording its read receipts; the unknown
    operation's entry for a name no approved digest serves."""
    cid = call.id or ""
    run = await run_call(org, namespace, name, call, reach=reach, deadline=deadline)
    if run is None:
        return query.not_found(cid, call.address)
    entry = fit_entry(_entry(cid, call.address, run), current_budget())
    for part, wire in zip(run.parts or (), entry.parts or (), strict=True):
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
    fields."""
    with ch.query_tag(SERVING_TAG):
        rows = await store.serving(org, [namespace], names=[name], cap=1)
    row = rows[0] if rows else None
    decl = dom.from_json(row.name, row.description, row.declaration) if row else None
    if row is None or decl is None:
        return None
    if call.estimate_only:
        return CompositeCall(
            row.name, row.digest, "refused", "estimate_unsupported", {"text": NO_ESTIMATE_TEXT}
        )
    if extra := sorted(call.model_fields_set - _CALL_FIELDS):
        rewrite = {
            "param": extra[0],
            "schema": None,
            "value": None,
            "text": _EXTRA_FIELD_TEXT.format(field=extra[0]),
        }
        return CompositeCall(row.name, row.digest, "refused", "param_invalid", rewrite)
    try:
        args = dom.bind_params(decl, call.params)
    except ValidationError as e:
        rewrite = {k: e.extra.get(k) for k in ("param", "schema", "value")} | {"text": e.message}
        return CompositeCall(row.name, row.digest, "refused", "param_invalid", rewrite)
    began = time.perf_counter()
    chars = current_budget().chars
    share = None if chars is None else max(REPLY_FLOOR_CHARS, chars // len(decl.parts))
    by_id = {p.id: p for p in decl.parts}
    done: dict[str, PartRun] = {}
    for wave in dom.waves(decl):
        # Each part answers its own errors, so one never cancels the others.
        async with asyncio.TaskGroup() as tg:
            tasks = {
                pid: tg.create_task(
                    _part(org, namespace, decl, by_id[pid], args, done, reach, deadline, share)
                )
                for pid in wave
            }
        done |= {pid: t.result() for pid, t in tasks.items()}
    runs = [done[p.id] for p in decl.parts]
    wires = [r.wire for r in runs]
    return CompositeCall(
        name=row.name,
        digest=row.digest,
        status=dom.call_status([(w.status, w.reason) for w in wires]),
        params=args,
        coverage=_coverage(wires),
        receipt=dom.call_receipt(namespace, row.name, row.digest, args, [w.receipt for w in wires]),
        parts=runs,
        elapsed_ms=request_work.ms_since(began),
        upstream_calls=sum(_upstream_calls(w) for w in wires),
    )


def _entry(cid: str, op: str, run: CompositeCall) -> LiveCallResult:
    return LiveCallResult(
        id=cid,
        op=op,
        status=run.status,  # type: ignore[arg-type]  # a call status by construction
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


def fit_entry(entry: LiveCallResult, budget: ReplyBudget) -> LiveCallResult:
    """`entry` within `budget`, measured as `live.query` measures its reply
    (`units.text_block_chars`). While it measures more, the result of the last part that
    still holds one is left out: null, the part marked `truncated`, its status, coverage
    and receipt kept. The entry then names the cut, `dropped` the parts left out, with no
    `next`: the parts' results are read by calling again with a larger budget. No budget,
    or an entry that fits, is returned as it is. `live.query` places the entry in its
    reply as it comes and never cuts it."""
    if budget.chars is None or not entry.parts:
        return entry
    parts = list(entry.parts)
    fitted, dropped = entry, 0
    for i in reversed(range(len(parts))):
        if _measure(fitted, budget) <= budget.chars:
            break
        if parts[i].result is None:
            continue
        parts[i] = parts[i].model_copy(update={"result": None, "truncated": True})
        dropped += 1
        cut = Cut(reason=budget.cut_reason, dropped=dropped)
        fitted = entry.model_copy(update={"parts": list(parts), "truncated": True, "cut": cut})
    return fitted


def _measure(entry: LiveCallResult, budget: ReplyBudget) -> int:
    return units.text_block_chars(entry.model_dump(mode="json"), budget)


# ---- one part


async def _part(
    org: str,
    namespace: str,
    decl: dom.Declaration,
    part: dom.Part,
    args: Mapping[str, Any],
    done: Mapping[str, PartRun],
    reach: LiveReach,
    deadline: float,
    share: int | None,
) -> PartRun:
    began = time.perf_counter()
    try:
        return await _run_part(org, namespace, decl, part, args, done, reach, deadline, share)
    except Exception as e:  # noqa: BLE001 — one part's failure must not fail the composite call
        # The error's text may hold a value the part read: its class alone.
        log.warning("composite part %s/%s failed: %s", decl.name, part.id, type(e).__name__)
        return _failed(part, "unavailable", "internal_error", began)


async def _run_part(
    org: str,
    namespace: str,
    decl: dom.Declaration,
    part: dom.Part,
    args: Mapping[str, Any],
    done: Mapping[str, PartRun],
    reach: LiveReach,
    deadline: float,
    share: int | None,
) -> PartRun:
    from server.operations.registry import OPERATIONS_BY_NAME  # the registry imports this module

    began = time.perf_counter()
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
    request, applied = dom.bind(part, args, picked, bounds)
    ns = dom.part_namespace(part.kind, request, namespace)
    # A verdict that could not be read counts as out of reach.
    if await reach.admits(ns, op.required_role) is not True:
        return _missing(part)
    if not _scope_admits(op.name):
        return _failed(part, "refused", "not_permitted", began)
    payload = dom.op_payload(part.kind, org, ns, part.id, request)
    if part.kind == "live":
        left_ms = int((deadline - time.monotonic()) * 1000) - LIVE_RESERVE_MS
        if left_ms < 1:
            return _failed(part, "cut_off", "deadline", began)
        payload["deadline_ms"] = left_ms
    try:
        model, _ = read_scope.pin_read_filters(
            op.input_model.model_validate(payload), current_auth()
        )
    except pydantic.ValidationError:  # a bound value of the wrong type
        return _failed(part, "refused", "invalid_request", began)
    except LoomServerError as e:  # an input model's own refusal, or a scope that does not resolve
        return _failed(part, _status_of(e), dom.part_reason(e.code), began)
    if not await _policy(op, model, org, ns):
        return _failed(part, "refused", "policy", began)
    timer = asyncio.timeout(max(0.0, deadline - time.monotonic()))
    try:
        with read_receipts.apart() as receipts, budget_share(share):
            async with timer:
                out = await op.handler(model)
    except TimeoutError:
        if timer.expired():
            return _failed(part, "cut_off", "deadline", began)
        return _failed(part, "unavailable", "timeout", began)
    except PolicyForbiddenError:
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
    return _returned(decl, part, op.name, request, out, applied, began, receipts)


@functools.cache
def _input_schema(model: type[pydantic.BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _scope_admits(op_name: str) -> bool:
    """Whether a direct call of `op_name` passes the transport's read-scope gate in this
    request: under an audience that narrows the read, an op that keeps its answer to the
    audience; under a scope below the namespace (one that does not resolve counts), an op
    that keeps its answer inside it."""
    if auth_reach.narrowed():
        return read_scope.keeps_audience(op_name)
    return not read_scope.request_read_narrowed(current_auth()) or read_scope.honours_read_scope(
        op_name
    )


async def _policy(op: Operation, model: Any, org: str, namespace: str) -> bool:
    """The history policy gate a direct call of `op` in `namespace` passes before its
    handler, judged as a code lead judges its legs (`server.code.app.lead._policy`): under
    the agent, user and session the ledger row of the `live.query` call is filed under,
    with a `breadth_within` leaf bound to the part input's agent and user. False when an
    enforcing rule denies."""
    exposed = (getattr(model, "agent", None) or "-", getattr(model, "user_id", None) or "-", "-")
    labels = kept_labels()
    if labels is None:
        labels = dict(zip(("agent", "user_id", "session_id"), exposed, strict=True))
    identity = {"org": org, "namespace": namespace, **labels, "exposed_as": exposed}
    raw_args = model.model_dump(exclude_defaults=True)
    try:
        await gate(op, identity, raw_args, request_id=request_id_var.get() or "")
    except PolicyForbiddenError:
        return False
    return True


def _status_of(e: LoomServerError) -> str:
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
    status: str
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
        status=status,  # type: ignore[arg-type]  # a call status by construction
        reason=reason,
        coverage=coverage,
        receipt=dom.part_receipt(op_name, part.id, request, result),
        elapsed_ms=ms,
        applied=applied,
        result=result,
    )
    outputs = {sel: dom.selected(part.kind, sel, result) for sel in dom.selects_of(decl, part.id)}
    return PartRun(wire, outputs, receipts)


def _leg_coverage(
    part_id: str, status: str, reason: str | None, hits: int | None = None, ms: int | None = None
) -> Coverage:
    """A part's coverage of one leg, `part:<id>`, in its status."""
    leg = LegCoverage(
        leg=f"part:{part_id}", state=_LEG_STATES[status], reason=reason, hits=hits, ms=ms
    )
    return present_coverage([leg], empty=not hits, view="summary", narrowed=auth_reach.narrowed())


def _failed(
    part: dom.Part,
    status: str,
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
            status=status,  # type: ignore[arg-type]  # a call status by construction
            reason=reason,
            rewrite=rewrite,
            coverage=_leg_coverage(part.id, status, reason),
            elapsed_ms=request_work.ms_since(began),
        )
    )


def _skipped(part: dom.Part, reason: str) -> PartRun:
    """A part not run for `reason`: a part it reads from did not answer, or found
    nothing."""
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


def _coverage(wires: list[CompositePart]) -> Coverage:
    """The call's coverage: one leg `part:<id>` per part, in its status."""
    legs: list[LegCoverage] = []
    for w in wires:
        hits = None if w.result is None else dom.result_count(w.kind, w.result)
        legs.append(
            LegCoverage(
                leg=f"part:{w.id}",
                state=_LEG_STATES[w.status],
                reason=w.reason,
                hits=hits,
                ms=w.elapsed_ms or None,
            )
        )
    return present_coverage(
        legs,
        empty=not any(leg.hits for leg in legs),
        view="summary",
        narrowed=auth_reach.narrowed(),
    )


def _upstream_calls(w: CompositePart) -> int:
    """The requests a live part's call sent upstream."""
    stats = w.result.get("stats") if w.kind == "live" and w.result is not None else None
    return int(stats.get("upstream_calls") or 0) if isinstance(stats, Mapping) else 0
