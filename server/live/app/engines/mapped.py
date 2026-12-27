"""The mapped engine: a registration whose operations the source worker runs, each one HTTP
request or one tool call of a live profile the operator mounted and approved for the org.

Loom holds no credential and reaches no upstream of a mapped registration: every call is
one `live-op` grant posted to the worker's configured route, which binds the operation,
the digest an admin approved it by, its credential mode and the parameters. A `service`
or `none` operation names the caller's principal set as its requester; a `connected` or
`obo` one reads the person's own account on the registration's account profile, and an
`obo` one names the bot acting for them. Whom a leg runs as comes from the broker
(`LegContext.identity`, `leg_identity.identity_for` with the caller as the account's
owner): a leg without a person to read as, or whose person has no account, reads
`skipped: identity` and sends nothing.

The checklist proves the worker is configured (1), the live profile approved for the org
(2) and, when an operation reads as a person, the account profile approved (3). The golden
check (4) runs each operation once with its golden parameters when an admin approves the
spec, a person's operation with the approving admin's own account; a re-add that names
another worker, live profile or account profile waits for it again. A changed upstream
tool reads `refused: mapping_changed` until the operator mounts the new mapping and an
admin approves a spec that pins it.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

from pydantic import ValidationError as ShapeError

from server.auth import aliases
from server.clients import upstream_draw
from server.core import pg
from server.core.background import bounded_gather
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.live.app import broker, registrations
from server.live.domain import checks, jsonrows, mapped, outcomes
from server.live.domain import spec as spec_domain
from server.live.domain.checks import CheckResult
from server.live.domain.digests import spec_digest
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.mapped import MappedOptions
from server.live.domain.model import (
    CredentialMode,
    EngineAnswer,
    Estimate,
    Leg,
    LegContext,
    LegFailure,
    LegStats,
    Limits,
    Operation,
    Registration,
    SourceRow,
    Spec,
    effective_mode,
    op_mode,
)
from server.live.domain.spec import Bound, LiveOperationIn, SpecRefusal
from server.settings import settings

if TYPE_CHECKING:
    from datetime import datetime

    from server.knowledge.app.mcp_worker_read import (
        WorkerAccountScope,
        WorkerLiveOpReply,
        WorkerReadChannel,
        WorkerReadRefused,
    )
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes
    from server.live.api.models_sources import LiveSourceAddInput
    from server.live.app.checklist import Candidate

# The add's refusals before any check, in fixed words.
MAPPED_NEEDS_POSTGRES: Final = (
    "Mapped live operations run in the source worker, which needs the Postgres storage "
    "authority; this deployment runs without it."
)
NO_WORKER: Final = "This deployment has no source worker with that worker id."
# What a call refused for a changed mapping says to do.
MAPPING_CHANGED: Final = (
    "Operation {op} of live source {name} no longer matches the mapping its spec pins; "
    "nothing was sent. The operator mounts the new mapping, then a namespace admin sets and "
    "approves the spec that pins it."
)
# The worker's answer as an HTTP status, which the upstream budget reads.
_HTTP_STATUS: Final[Mapping[str, int]] = {"ok": 200, "rate_limited": 429}
# A refused parameter's value is echoed cut to this length.
_SHOWN_CHARS: Final = 200
# The answer of a leg that sent nothing upstream: it says nothing of the upstream's health.
_NOTHING_SENT: Final = LegStats(elapsed_ms=0, upstream_calls=0)


def _routes() -> WorkerRoutes | None:
    """The configured worker routes; None when there are none, as always without the
    Postgres authority: the worker runtime starts only under it."""
    from server.knowledge.app import mcp_worker_runtime

    return mcp_worker_runtime.current_routes()


def _route(
    opts: MappedOptions, org: str, *, person: bool = False
) -> tuple[WorkerReadChannel | None, list[CheckResult]]:
    """Items 1 to 3 on the registration's options, sending nothing: the worker configured,
    the live profile approved for `org` and, for a `person` registration, its account
    profile approved on the worker for live reads. The worker's channel comes with them
    when every item passes, else None."""
    routes = _routes()
    channel = routes.get(opts.worker_id) if routes is not None else None
    if routes is None or channel is None:
        return None, [checks.result("worker_configured", False, engine="mapped")]
    worker, digest = opts.worker_id, opts.profile_digest
    results = [
        checks.result("worker_configured", True, engine="mapped"),
        checks.result(
            "profile_approved",
            routes.live_ops_permits(worker, org, digest),
            engine="mapped",
            detail=digest[:12],
        ),
    ]
    if person:
        account = opts.account_profile_digest
        ok = account is not None and routes.permits(worker, org, account, "live", team=False)
        results.append(checks.result("account_profile_approved", ok, engine="mapped"))
    return (channel if all(r.ok for r in results) else None), results


def _channel(opts: MappedOptions, org: str) -> WorkerReadChannel | None:
    """The worker's channel for a call of the registration, as `_route` gives it for a
    registration of no person, without building the checks' results; None when an item
    fails."""
    routes = _routes()
    channel = routes.get(opts.worker_id) if routes is not None else None
    if routes is None or channel is None:
        return None
    return channel if routes.live_ops_permits(opts.worker_id, org, opts.profile_digest) else None


def _person_ops(row: SourceRow, spec: Spec) -> list[Operation]:
    return [op for op in spec.operations.values() if op_mode(op, row) in PERSON_MODES]


# ---- the add: options, refusals, checklist (items 1 to 3)


def options_of(input: LiveSourceAddInput) -> str:
    """The registration's stored options (`engine_json`)."""
    return MappedOptions(
        worker_id=cast(UUID, input.worker_id),
        profile_digest=cast(str, input.profile_digest),
        account_profile_digest=input.account_profile_digest,
        placement_values=list(input.placement_values or ()),
    ).model_dump_json()


def option_fields_of(engine_json: str) -> Mapping[str, Any]:
    """The add fields stored options hold, which a re-add that leaves them out keeps."""
    return MappedOptions.model_validate_json(engine_json).model_dump(mode="json")


def target_of(engine_json: str) -> tuple[Any, ...]:
    """Where the operations run: the worker, the live profile and the account profile a
    person's operation reads through. A re-add that changes one is a move, which the
    golden check passed elsewhere does not cover."""
    opts = MappedOptions.model_validate_json(engine_json)
    return opts.worker_id, opts.profile_digest, opts.account_profile_digest


def admits(candidate: Candidate) -> None:
    """Refuse, before anything is checked or stored, an add this deployment cannot serve:
    one without the Postgres authority, and one naming a worker no route reaches."""
    if not pg.enabled():
        raise ValidationError(MAPPED_NEEDS_POSTGRES, reason="engine_unavailable")
    routes = _routes()
    opts = MappedOptions.model_validate_json(candidate.engine_json)
    if routes is None or routes.get(opts.worker_id) is None:
        raise ValidationError(NO_WORKER, reason="engine_unavailable")


async def check(
    candidate: Candidate, secret: str, *, principal: str
) -> tuple[list[CheckResult], str, str]:
    """Items 1 to 3 on the candidate (`_route`), item 3 when an account profile is named
    or the registration reads as a person. There is no target version and no object."""
    opts = MappedOptions.model_validate_json(candidate.engine_json)
    person = opts.account_profile_digest is not None or candidate.credential_mode in PERSON_MODES
    return _route(opts, candidate.org, person=person)[1], "", "[]"


# ---- the spec


def _shape(at: str, e: ShapeError, form: Mapping[str, Any] | None = None) -> list[SpecRefusal]:
    """Each of `e`'s errors at its path in the operation's object: an error of the stored
    definition `form` names the key it was read from (`mapped.object_loc`)."""
    names = [p["name"] for p in form["params"]] if form is not None else []
    found: list[SpecRefusal] = []
    for err in e.errors(include_url=False, include_input=False, include_context=False):
        loc = err["loc"] if form is None else mapped.object_loc(err["loc"], names)
        path = spec_domain.field_path(loc)
        found.append(SpecRefusal(f"{at}.{path}" if path else at, "shape", err["type"]))
    return found


def op_field(i: int, op: Operation, loc: Sequence[int | str]) -> str:
    """The path, in the spec the set sent, of the field at `loc` of the `i`th operation's
    stored definition: under `live_ops[i]`, the key of the operation's object it was read
    from (`mapped.object_loc`)."""
    names = [p.name for p in op.params]
    return spec_domain.field_path(("live_ops", i, *mapped.object_loc(loc, names)))


def _required_string(op: Operation, name: str) -> bool:
    return any(p.name == name and p.type == "string" and p.required for p in op.params)


def _operation(
    raw: Any, at: str, *, limits: Limits, now: datetime
) -> Operation | list[SpecRefusal]:
    """One operation, or every refusal of it."""
    if not isinstance(raw, dict):
        return [SpecRefusal(at, "shape", "dict_type")]
    try:
        form = mapped.operation_form(raw)
    except mapped.Unmapped as e:
        if not e.parameter:
            return [SpecRefusal(f"{at}.parameters", "parameter_schema", "schema")]
        return [SpecRefusal(f"{at}.parameters.properties.{e.parameter}", "parameters", e.parameter)]
    except ShapeError as e:
        return _shape(at, e)
    try:
        shaped = LiveOperationIn.model_validate(form)
    except ShapeError as e:
        return _shape(at, e, form)
    op = spec_domain.operation_of(shaped)
    found: list[SpecRefusal] = []
    roles = mapped.item_roles(op)
    columns = {name for name, _ in op.columns}
    # An empty role is checked too, as it names no column: only an unset one is left out.
    named = {v for v in roles.model_dump().values() if v is not None} if roles else set()
    if not named <= columns:
        found.append(SpecRefusal(f"{at}.item", "shape", "item_roles_not_columns"))
    if op.kind == "get" and not _required_string(op, "id"):
        found.append(SpecRefusal(at, "get_needs_id", op.id))
    if op.kind == "search" and (not _required_string(op, "query") or roles is None):
        found.append(SpecRefusal(at, "search_needs_query_and_item", op.id))
    if not found and not isinstance(
        bound := spec_domain.bind(op, op.golden_params, now, limits=limits), Bound
    ):
        found.append(SpecRefusal(f"{at}.golden.{bound.param}", "golden_params", bound.param))
    return [replace(r, operation=op.id) for r in found] or op


def parse_spec(
    raw_spec: Mapping[str, Any],
    *,
    namespace: str,
    source_name: str,
    limits: Limits,
    now: datetime,
    cluster_reads: bool = False,
    attest_read_posts: Sequence[str] = (),
) -> Spec | list[SpecRefusal]:
    """A mapped spec, `{"live_ops": [...]}` with 1 to 32 of the live profile's operation
    objects and at most 64 KiB in the worker's spelling, or every refusal. Each operation
    is read as `MappedOpView` reads it: a `get` takes a required string `id`, a `search` a
    required string `query` and item roles, whose columns its search hits read
    (`cards.hit_columns`), and its golden parameters bind. An operation whose call is a
    POST needs the admin's attestation that it only reads (`attest_read_posts`): without
    it the set is refused with `attestation_missing`. `cluster_reads` is a ClickHouse
    option and means nothing here."""
    if extra := sorted(set(raw_spec) - {"live_ops"}):
        return [SpecRefusal(key, "mapped_spec", key) for key in extra]
    raw_ops = raw_spec.get("live_ops", [])
    if not isinstance(raw_ops, list):
        return [SpecRefusal("live_ops", "shape", "list_type")]
    if not 1 <= len(raw_ops) <= mapped.MAX_LIVE_OPS:
        return [SpecRefusal("live_ops", "shape", "too_long" if raw_ops else "too_short")]
    try:
        size = len(mapped.canonical({"live_ops": raw_ops}).encode())
    except ValueError:
        return [SpecRefusal("live_ops", "shape", "finite_number")]
    if size > mapped.MAX_SPEC_BYTES:
        return [SpecRefusal("live_ops", "spec_size", str(size))]
    ops: dict[str, Operation] = {}
    found: list[SpecRefusal] = []
    for i, raw in enumerate(raw_ops):
        at = f"live_ops[{i}]"
        op = _operation(raw, at, limits=limits, now=now)
        if isinstance(op, list):
            found += op
            continue
        if op.id in ops:
            found.append(SpecRefusal(f"{at}.name", "duplicate_id", op.id, op.id))
            continue
        if mapped.sends_post(raw) and op.id not in attest_read_posts:
            raise ValidationError(
                f"Operation {op.id} sends POST; attest that it only reads to approve it.",
                reason="attestation_missing",
                operation=op.id,
            )
        ops[op.id] = op
    if found:
        return found
    header: dict[str, Any] = {"description": None, "cards": {}}
    out = Spec("", namespace, source_name, ops, header)
    return replace(out, digest=spec_digest(spec_domain.canonical(out)))


def attested(op: Operation) -> bool:
    """Whether the approved operation sends POST, which its admin attested only reads: a
    spec with an unattested one is never stored (`parse_spec`)."""
    return mapped.sends_post(op.body["live_op"])


def spec_input(spec: Spec) -> tuple[Mapping[str, Any], tuple[str, ...]]:
    """The set that gives a stored spec again, which an approval parses against the
    source as it is now: its operations' objects, and the POSTs among them, which a stored
    spec holds only attested."""
    ops = [spec.operations[i] for i in sorted(spec.operations)]
    return (
        {"live_ops": [op.body["live_op"] for op in ops]},
        tuple(op.id for op in ops if attested(op)),
    )


# ---- the golden check (item 4), at approval


def _golden_code(reply: WorkerLiveOpReply | str, op: Operation) -> str | None:
    """Why one golden call failed, in fixed words; None for an answer with the declared
    column names, in order."""
    if isinstance(reply, str):
        return reply if reply in ("denied", "reconnect", "timeout") else "upstream_error"
    if reply.status == "refused" and reply.reason == "mapping_changed":
        return "mapping_changed"
    if reply.status == "refused" and reply.reason == "param_invalid":
        # The worker's schema refuses the golden parameters: no retry passes.
        return "golden_params_invalid"
    if reply.status == "cut_off":
        # The golden parameters ask for more than the operation's byte bound: no retry passes.
        return "cut_off"
    if reply.status != "ok":
        return "upstream_error"
    if [c.name for c in reply.columns] != [name for name, _ in op.columns]:
        return "columns_missing"
    return None


async def _always_current() -> bool:
    # A golden answer reaches no caller: only its column names are read.
    return True


async def check_spec(
    row: SourceRow, spec: Spec, *, deadline: float, principal: str, approver: str = ""
) -> CheckResult:
    """The golden check of `spec` on the stored registration: each operation once with its
    golden parameters through the worker, at most `limits.max_in_flight` at once, until
    `deadline` (monotonic). A `service` or `none` operation names `principal` as its
    requester; a `connected` or `obo` one reads the approving admin's own account
    (`approver`, the subject of their own sign-in session) on the account profile, and
    with none fails as `no_account`. A failure names the first operation by id that
    failed and its code (`mapping_changed`, `denied`, `reconnect`, `columns_missing`,
    `cut_off` for an answer past the operation's byte bound, `upstream_error`, `timeout`,
    `no_account`, or `golden_params_invalid` for golden parameters that no longer bind,
    sending nothing, or that the worker's schema refuses); a worker or profile no longer
    configured fails its own item."""
    from server.knowledge.app.mcp_worker_read import LiveOpScope, WorkerReadRefused

    opts = MappedOptions.model_validate_json(row.engine_json)
    person_ops = _person_ops(row, spec)
    channel, items = _route(opts, row.org, person=bool(person_ops))
    if channel is None:
        return next(r for r in items if not r.ok)
    account = None
    if person_ops and approver:
        handle = await aliases.canonical_subject(row.org, approver)
        account = await _person_account(row.org, row.namespace, handle, opts)
    ops = [spec.operations[i] for i in sorted(spec.operations)]
    codes: dict[str, str | None] = {}

    async def golden(op: Operation) -> None:
        mode = op_mode(op, row)
        person = mode in PERSON_MODES
        if person and account is None:
            codes[op.id] = "no_account"
            return
        scope = LiveOpScope(
            worker_id=opts.worker_id,
            org=row.org,
            namespace=row.namespace,
            registration_id=UUID(row.source_id),
            profile_digest=opts.profile_digest,
            requester=account.requester if account is not None and person else principal,
            op=op.id,
            op_sha256=op.body["sha256"],
            credential_mode=mode,
            account=account if person else None,
        )
        bound = spec_domain.bind(op, op.golden_params, utc_now(), limits=row.limits)
        if not isinstance(bound, Bound):
            codes[op.id] = "golden_params_invalid"
            return
        try:
            reply: WorkerLiveOpReply | str = await channel.live_op(
                scope, _sent(bound.values), require_current=_always_current
            )
        except WorkerReadRefused as e:
            reply = e.reason
        codes[op.id] = _golden_code(reply, op)

    try:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            await bounded_gather(row.limits.max_in_flight, (golden(op) for op in ops))
    except TimeoutError:
        pass  # the operations not reached by the deadline read `timeout`
    for op in ops:
        if (code := codes.get(op.id, "timeout")) is not None:
            return checks.result(
                "golden",
                False,
                engine="mapped",
                detail=code,
                operation=op.id,
                fix=checks.MAPPED_GOLDEN_FIXES[code],
            )
    return checks.result("golden", True, engine="mapped")


async def _person_account(
    org: str, namespace: str, person: str, opts: MappedOptions
) -> WorkerAccountScope | None:
    """The active account on the registration's account profile of `person`, by the login
    handle accounts are kept under; None without one."""
    from server.knowledge.app import mcp_worker_pg_directory
    from server.knowledge.app.mcp_worker_read import WorkerAccountScope

    found = await mcp_worker_pg_directory.active_account(
        org, namespace, person, opts.worker_id, opts.account_profile_digest
    )
    if found is None:
        return None
    b = found.binding
    return WorkerAccountScope(
        b.worker_id,
        org,
        namespace,
        person,
        b.connection_id,
        b.connection_generation,
        b.profile_digest,
        approval_generation=0,
    )


# ---- the runner


def _sent(values: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters a call sends: those given, an optional one left out sent as absent."""
    return {k: v for k, v in values.items() if v is not None}


async def run(leg: Leg, ctx: LegContext) -> EngineAnswer:
    """Run the leg's approved operation through the worker, until the leg's deadline: one
    draw of the operation's kind from the registration's upstream budget, then one
    `live-op` call, whose rows outside the registration's placement values are dropped
    and counted. A call for its estimate alone answers the operation's ceiling, unestimated,
    and sends nothing."""
    from server.knowledge.app.mcp_worker_read import LiveOpScope, WorkerReadRefused

    reg, op = leg.registration, leg.operation
    assert op is not None  # the adapter has no ad hoc runner: every leg names an operation
    opts = MappedOptions.model_validate_json((await registrations.leg_row(reg)).engine_json)
    channel = _channel(opts, reg.org)
    if channel is None:
        return EngineAnswer(state="unavailable", reason="upstream_error", stats=_NOTHING_SENT)
    if leg.estimate_only:
        ceiling = min(reg.limits.estimate_max_rows, op.estimate_max_rows or math.inf)
        return EngineAnswer.estimated(Estimate.unestimated(int(ceiling)), upstream_calls=0)
    mode = effective_mode(leg)
    who = await _account(ctx, mode, reg, opts)
    if who is None:
        return EngineAnswer(state="skipped", reason="identity", stats=_NOTHING_SENT)
    requester, account, actor = who
    scope = LiveOpScope(
        worker_id=opts.worker_id,
        org=reg.org,
        namespace=reg.namespace,
        registration_id=UUID(reg.source_id),
        profile_digest=opts.profile_digest,
        requester=requester,
        op=op.id,
        op_sha256=op.body["sha256"],
        credential_mode=mode,
        account=account,
        actor=actor,
    )
    try:
        await upstream_draw.draw(op.kind)
    except upstream_draw.BudgetDenied as e:
        raise LegFailure("rate_limited", None, retry_after_s=e.retry_after_s, breaker=False) from e
    started = time.monotonic()
    try:
        reply = await channel.live_op(
            scope, _sent(leg.params), require_current=_current(reg, account)
        )
    except WorkerReadRefused as e:
        return _refused(e, mode, started)
    if (status := _HTTP_STATUS.get(reply.status)) is not None:
        await upstream_draw.observed(status, _rate_headers(reply), op.kind)
    return _answer(reply, leg, op, opts, started)


async def _account(
    ctx: LegContext, mode: CredentialMode, reg: Registration, opts: MappedOptions
) -> tuple[str, WorkerAccountScope | None, str | None] | None:
    """(requester, account, actor) of the leg, or None for `skipped: identity`: no
    identity from the broker, a person mode with no person, or a person with no active
    account on the account profile."""
    ident = ctx.identity
    if ident is None or not ident.run:
        return None
    if mode not in PERSON_MODES:
        return ctx.principal, None, None
    if not ident.person:
        return None
    account = await _person_account(reg.org, reg.namespace, ident.person, opts)
    if account is None:
        return None
    # Under `obo` through a delegation, the bot acts for the person; a `connected` call
    # reads as the person alone.
    return account.requester, account, (ident.bot or None) if mode == "obo" else None


def _current(
    reg: Registration, account: WorkerAccountScope | None
) -> Callable[[], Awaitable[bool]]:
    """The check after the worker's reply: the registration not re-added, rotated or
    re-approved since the leg was resolved, and a person's account still active at the
    generation the grant named."""

    async def current() -> bool:
        from server.knowledge.app import mcp_worker_pg_directory

        if account is None:
            head = await registrations.head(reg.org, reg.namespace, reg.source_name)
            return (
                head is not None
                and head.source_id == reg.source_id
                and head.generation == reg.generation
            )
        found = await mcp_worker_pg_directory.current_connection(
            account.org,
            account.namespace,
            account.requester,
            account.worker_id,
            account.connection_id,
        )
        return (
            found is not None
            and found.active
            and found.binding.connection_generation == account.connection_generation
        )

    return current


def _rate_headers(reply: WorkerLiveOpReply) -> dict[str, str]:
    """The upstream's rate headers the worker passed on, with the reply's own wait merged
    as `retry-after` in whole seconds, rounded up."""
    headers = dict(reply.rate)
    if reply.retry_after_s is not None:
        headers["retry-after"] = str(math.ceil(reply.retry_after_s))
    return headers


def _stats(started: float, *, calls: int = 1) -> LegStats:
    return LegStats(elapsed_ms=int((time.monotonic() - started) * 1000), upstream_calls=calls)


def _refused(e: WorkerReadRefused, mode: CredentialMode, started: float) -> EngineAnswer:
    """The leg's answer for a refusal of the call. Only a `timeout` and the upstream's own
    denial count the call as sent upstream: Loom's refusal before sending and the worker's
    of a full share, an account to reconnect or a request it cannot run (`unsupported`)
    reached no upstream."""
    reached = e.reason == "timeout" or (e.reason == "denied" and e.upstream_access)
    stats = _stats(started, calls=int(reached))
    match e.reason:
        case "reconnect" if mode in PERSON_MODES:
            # The person's account needs connecting again: coverage says what to fix.
            return EngineAnswer(state="skipped", reason="identity", stats=stats)
        case "overloaded":
            return EngineAnswer(state="skipped", reason="budget", stats=stats)
        case "timeout":
            return EngineAnswer(state="cut_off", reason="deadline", stats=stats)
        case "unavailable":
            raise LegFailure("unavailable", "upstream_error", transient=True)
        case "unsupported":
            cls = "limit"
        case _:
            cls = "access_denied"
    return EngineAnswer(
        state="unavailable",
        reason="upstream_error",
        detail={"class": cls, "identifier": ""},
        stats=stats,
    )


def _param_refusal(leg: Leg, op: Operation, parameter: str | None, stats: LegStats) -> EngineAnswer:
    name = parameter or ""
    declared = next((p for p in op.params if p.name == name), None)
    schema = spec_domain.schema_of(declared) if declared is not None else None
    value = leg.params.get(name)
    shown = value[:_SHOWN_CHARS] if isinstance(value, str) else value
    names = [p.name for p in op.params]
    return EngineAnswer.refused(
        "param_invalid",
        rewrite={
            "param": name,
            "schema": schema,
            "value": shown,
            "text": outcomes.param_invalid_text(name, schema, shown, names),
        },
        stats=stats,
    )


def _answer(
    reply: WorkerLiveOpReply, leg: Leg, op: Operation, opts: MappedOptions, started: float
) -> EngineAnswer:
    """The leg's answer for the worker's reply."""
    stats, as_of = _stats(started), utc_now()
    match reply.status:
        case "rate_limited":
            raise LegFailure("rate_limited", None, retry_after_s=reply.retry_after_s, breaker=False)
        case "unavailable":
            raise LegFailure("unavailable", "upstream_error", transient=True)
        case "cut_off":
            return EngineAnswer(state="cut_off", reason="bytes", stats=stats)
        case "refused" if reply.reason == "param_invalid":
            return _param_refusal(leg, op, reply.parameter, stats)
        case "refused":
            text = MAPPING_CHANGED.format(op=op.id, name=leg.registration.source_name)
            return EngineAnswer.refused("mapping_changed", rewrite={"text": text}, stats=stats)
    names = [name for name, _ in op.columns]
    if [c.name for c in reply.columns] != names:
        return EngineAnswer(
            state="unavailable",
            reason="upstream_error",
            detail={"class": "columns_mismatch", "identifier": ""},
            stats=stats,
        )
    roles = mapped.item_roles(op)
    at = names.index(roles.placement) if roles is not None and roles.placement else None
    placed, dropped = mapped.place(reply.rows, at, frozenset(opts.placement_values))
    builder = jsonrows.TableBuilder(
        op.columns,
        fields=leg.fields,
        max_bytes=settings.live_result_max_bytes,
        max_rows=leg.max_rows,
        reserve=broker.reserve_result_bytes,
    )
    for row in placed:
        if not builder.add(row):
            break
    stopped = builder.stopped
    if stopped == "budget" and builder.rows == 0:
        return EngineAnswer(stats=stats, state="skipped", reason="budget", unplaceable=dropped)
    reg = leg.registration
    items = (
        mapped.items_of(
            op.columns,
            placed[: builder.rows],
            roles,
            lambda item_id: f"live:{reg.namespace}/{reg.source_name}/{op.id}/{item_id}",
        )
        if roles is not None
        else ()
    )
    cut = stopped in ("bytes", "budget")
    return EngineAnswer(
        items=items,
        table=builder.build(exact=not reply.truncated and stopped is None),
        bytes=builder.bytes,
        unplaceable=dropped,
        stats=stats,
        state="cut_off" if cut else "searched",
        reason="bytes" if cut else None,
        as_of=as_of,
    )
