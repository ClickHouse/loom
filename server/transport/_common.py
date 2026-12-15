"""Shared HTTP/MCP transport helpers: request binding, plane defaults,
budget violations, op audits."""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from server.auth.context import current_auth
from server.auth.single_user import single_user_subject
from server.core.errors import (
    AuthInsufficientError,
    IdentityIncompleteError,
    items_keeping_non_finite,
    listed_errors,
)
from server.core.ttl_cache import TtlCache
from server.identity.domain.read_scope import ReadFilters, request_read_filters

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.request_work import RequestWork

# The actor recorded when a request carries no auth. One spelling for both
# transports, so unauthenticated traffic is one identity in every by-user view;
# the transport is already carried by the `loom.transport` label.
ANONYMOUS_ACTOR = "anonymous"


def op_audit_actor(auth: AuthInfo | None) -> str:
    """The actor of an op's own audit row: the token's subject; with no token, the one
    user of a single-user server only this machine reaches (`you`,
    `server.auth.single_user.single_user_subject`), as the audit rows of its decisions
    and copies name it; else `ANONYMOUS_ACTOR`."""
    if auth is not None:
        return auth.subject
    return single_user_subject() or ANONYMOUS_ACTOR


IDENTITY_FIELDS: tuple[str, ...] = ("org", "namespace", "agent", "user_id", "session_id")

# The most characters of an `agent`, `user_id`, `session_id` or `memory_key` that the ledger
# row of a call that did not succeed holds: no op's input that bounds one admits a longer one.
ROW_NAME_CHARS = 1024


def row_takes(field: str, value: Any) -> bool:
    """Whether the ledger row of a call that did not succeed takes `value` as `field`, an
    identity field or `memory_key`: a string within the field's bound, which is an org
    name's bytes, a namespace name's characters and `ROW_NAME_CHARS` for the rest."""
    from server.core.cell import ORG_MAX_BYTES
    from server.core.naming import NAMESPACE_MAX_LEN

    if not isinstance(value, str):
        return False
    if field == "org":
        # A character is a byte at least, so a longer string is not encoded to be measured.
        fits = len(value) <= ORG_MAX_BYTES
        return fits and len(value.encode(errors="surrogatepass")) <= ORG_MAX_BYTES
    return len(value) <= (NAMESPACE_MAX_LEN if field == "namespace" else ROW_NAME_CHARS)


def request_identity(args: dict[str, Any]) -> dict[str, str]:
    """The identity tuple as a request's raw arguments state it, for the
    ledger row and (HTTP) the authorization target: an absent or null field
    is the "-" sentinel — never the text "None" — and anything else its
    string form. Both transports read raw arguments through this."""
    out: dict[str, str] = {}
    for k in IDENTITY_FIELDS:
        v = args.get(k)
        out[k] = "-" if v is None else str(v)
    return out


def ledger_identity(args: dict[str, Any], *, failed: bool = False) -> dict[str, str]:
    """`request_identity` with the identity a narrowed token acts as: the user (and
    session) its read scope pins, and always its `read_user_id` pin, so a refused
    call naming another user is logged as the caller, never as that user. A history
    rule keyed on the user counts the caller's own calls, whatever its body names.
    An org or namespace the body left out (absent to the gates: missing, blank
    or "-") is the one the gate admitted the call against, so a call served on
    a default is the tenant's row; one refused before that names the token's
    own org, unless the token is org-wide (`*`). Whatever stays absent is "-";
    a padded name is stripped. On the row of a call that `failed` (it did not succeed:
    it was refused, it ran and failed, or it was interrupted), a field the call sent is
    absent unless `row_takes` it: the row holds no text of a list, an object or a number
    the call sent in its place, and no `agent`, `user_id` or `session_id` the call sent
    past the field's bound. An org or namespace absent that way is filled as one the body
    left out, under the tenant the gate admitted the call in, so the bound on those two
    holds for a call refused before admission. `ledger_arguments` gives what else that
    row holds of the call."""
    from server.core import request_work
    from server.core.naming import SENTINEL, present

    if failed:
        args = {k: args[k] for k in IDENTITY_FIELDS if row_takes(k, args.get(k))}
    out = request_identity(args)
    admitted = request_work.admitted_scope()
    auth = current_auth()
    token_org = present(auth.org) if auth is not None else None
    for k, fill in zip(("org", "namespace"), admitted or (SENTINEL, SENTINEL), strict=True):
        out[k] = present(out[k]) or fill
    if present(out["org"]) is None and token_org not in (None, "*"):
        out["org"] = token_org
    if auth is None:
        return out
    try:
        scope: ReadFilters | None = request_read_filters(auth)
    except (AuthInsufficientError, IdentityIncompleteError):
        scope = None
    if scope is not None and scope.narrowed:
        out["user_id"] = scope.user_id or out["user_id"]
        out["session_id"] = scope.session_id or out["session_id"]
    if auth.read_user_id:
        out["user_id"] = auth.read_user_id
    return out


def ledger_arguments(args: dict[str, Any], *, failed: bool) -> dict[str, Any]:
    """The arguments a call's ledger row is built from beside its identity
    (`ledger_identity`): its `memory_key` column, its run and its `args` map. A
    `memory_key` the column does not take is left out: a value that is not a string on
    every row, and on the row of a call that `failed` a string `row_takes` refuses. The
    row of a call that `failed` and does not take an identity field the call sent is
    built from no argument, as the refusal of an identity UTF-8 cannot encode is. That
    holds one invariant: a row the erasure of a user cannot find by the id the call sent
    holds nothing of the call. The erasure selects a row by its `user_id` and clears
    its `memory_key` and the identifier entries of its `args`
    (`server.erasure.store.steps_memory.scrub_events_by_user`). A null field is one the
    call did not send."""
    if failed and any(
        args.get(k) is not None and not row_takes(k, args[k]) for k in IDENTITY_FIELDS
    ):
        return {}
    if "memory_key" not in args:
        return args
    key = args["memory_key"]
    if row_takes("memory_key", key) if failed else isinstance(key, str):
        return args
    return {k: v for k, v in args.items() if k != "memory_key"}


# The request id is the second word of the query tag, so a caller's id is used only
# when it is one short token.
_CALLER_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def request_id_from(header: str | None) -> str:
    """The caller's `X-Request-Id` when it is 1-64 letters, digits, `.`, `_` or `-`;
    otherwise a fresh uuid, which the response echoes in its place."""
    if header and _CALLER_REQUEST_ID.fullmatch(header):
        return header
    return str(uuid.uuid4())


def bind_request(op_name: str, request_id: str) -> None:
    """Attribute the rest of this request to `request_id`: its log lines
    (`request_id_var`) and its ClickHouse queries (`<op> <request_id>` as
    `log_comment`), so a ledger row, a query_log row and a log line join on
    one id whichever transport served the call."""
    from server.core.ch import set_query_tag
    from server.core.logging_config import request_id_var

    request_id_var.set(request_id)
    set_query_tag(f"{op_name} {request_id}")


def sli_columns(op_name: str, transport: str) -> dict[str, Any]:
    """The ledger row's SLI columns for a call of `op_name` (`emit_agent_event`
    keywords): its transport, its SLO class and the budget its `latency_ms` is judged by."""
    from server.observability import sli
    from server.observability.budgets import ledger_budget_ms
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME.get(op_name)
    if op is None:
        return {"transport": transport}
    return {
        "transport": transport,
        "slo_class": sli.slo_class(
            op.name,
            writes=not op.read_only,
            admin=op.required_role >= Role.ADMIN,
        ),
        "budget_ms": ledger_budget_ms(op.name, op.budget_p99_ms),
    }


def begin_request() -> RequestWork:
    """Bind everything a request accumulates, in one call for both transports:
    the cost accumulator (tokens and dollars), the degradation notes (what the
    response did NOT do) and the work bag (ClickHouse cost, ask stages,
    injection counts, skipped legs). A fresh set per op, so nothing leaks
    across requests on a long-lived task."""
    from server.auth import fail_closed
    from server.core import pg, request_work, write_deadline
    from server.memory.app.blacklist_guard import begin_request_budget
    from server.observability import cost_accumulator, degradations

    cost_accumulator.begin_op()
    degradations.begin()
    fail_closed.reset()
    begin_request_budget()
    pg.answer_request()
    write_deadline.clear()  # the gate draws the call's own
    return request_work.begin()


def begin_call() -> None:
    """`begin_request` for one MCP `tools/call`, and the request-scoped state a
    batch would carry over: it runs its entries in one task, so the previous
    entry's hint, traffic class, run and budget shape would otherwise ride
    every later row. Each HTTP request runs in its own context."""
    from server.observability.budget_shape import note_budget_shape
    from server.observability.ledger import set_hint_context
    from server.observability.run_context import set_ledger_run, set_session_run
    from server.observability.traffic_class import set_current_traffic_class

    begin_request()
    set_hint_context("")
    set_current_traffic_class("")
    # Both are bound again once the call is admitted.
    set_ledger_run("")
    set_session_run("")
    note_budget_shape("")


async def emit_budget_violation(
    *,
    op_name: str,
    request_id: str,
    org: str,
    namespace: str,
    agent: str,
    elapsed_ms: int,
    loom_ms: int,
    budget_ms: int,
    transport: str = "",
    consumer: str | None = None,
) -> None:
    """Best-effort `budget.violated` telemetry row: a sampled per-namespace drill-down of
    the calls over their budget (the latency objective's alerts read `loom.requests`).

    The row is an event of kind `budget_violation` on the `loom.events`
    stream, not an audit_log row: a budget violation is a latency reading,
    not a memory-changing write, and audit rows feed an hourly checkpoint
    digest that exists to make state changes tamper-evident (violations
    would be about a third of them). `/v1/admin/budget.violations` reads the
    stream (`admin_repo.budget_violations`). The identity columns are typed on
    the event; the reading rides the payload.

    `elapsed_ms` is the request's end-to-end time, `loom_ms` its Loom time (`budgets.loom_ms`)
    and `budget_ms` the budget its Loom time is judged by (`budgets.judged_budget_ms`);
    overage_ratio is `loom_ms / budget_ms`, a finite sentinel (1e9) when budget_ms=0:
    float('inf') serializes to the non-standard JSON `Infinity`, which CH can't parse.

    `consumer` rides the event's payload; None reads the
    request-scoped value the transport published.
    """
    from server.observability import events_stream
    from server.observability.consumer import current_consumer

    if consumer is None:
        consumer = current_consumer()

    # An op whose budget is below its normal latency violates it on nearly
    # every request, and one INSERT per violation would sit on the request's
    # critical path. One row per op per interval carries the count of the
    # violations it stands for; the alert still fires, the write path does not
    # pay for a stale budget.
    suppressed = _budget_violation_gate(op_name, org, namespace)
    if suppressed is None:
        return
    overage_ratio = round(loom_ms / budget_ms, 3) if budget_ms > 0 else 1e9
    row: dict[str, Any] = {
        "event_type": BUDGET_VIOLATED_EVENT,
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "actor": "control-plane",
        "request_id": request_id,
        "operation": op_name,
        "elapsed_ms": elapsed_ms,
        "loom_ms": loom_ms,
        "budget_ms": budget_ms,
        "overage_ratio": overage_ratio,
    }
    if suppressed:
        row["suppressed_since_last"] = suppressed
    if transport:
        row["transport"] = transport
    if consumer:
        # Which client was slow; rides the event's payload.
        row["consumer"] = consumer
    events_stream.record(events_stream.BUDGET_VIOLATION_KIND, row)


BUDGET_VIOLATED_EVENT = "budget.violated"


@dataclass
class _Window:
    """One key's rate-limit window: when it began, the rows it wrote, and the
    violations counted since its last row."""

    start: float
    rows: int = 1
    suppressed: int = 0


# A key the cap drops loses only its own suppressed count.
_BUDGET_WINDOWS: TtlCache[str, _Window] = TtlCache(
    math.inf, name="transport.budget_windows", maxsize=10_000
)


def _budget_violation_gate(
    op_name: str, org: str = "", namespace: str = "", *, now: float | None = None
) -> int | None:
    """Rate limit for `budget.violated` rows, keyed by (op, org, namespace) so
    a tenant's SLO signal is never hidden by another tenant's storm. Within
    each window of `budget_violation_audit_interval_s` the first
    `budget_violation_audit_burst` violations write their own row; the rest
    are counted and ride on the next row as `suppressed_since_last`. Returns
    that count when this violation should be written, None when it was
    counted. Interval 0 writes every violation."""
    import time

    from server.settings import settings

    interval = float(settings.budget_violation_audit_interval_s)
    burst = max(1, int(settings.budget_violation_audit_burst))
    key = f"{op_name}\x1f{org}\x1f{namespace}"
    t = time.monotonic() if now is None else now
    if interval <= 0:
        return 0
    window = _BUDGET_WINDOWS.get(key)
    if window is None or t - window.start >= interval:
        _BUDGET_WINDOWS.put(key, _Window(start=t))
        return 0 if window is None else window.suppressed
    if window.rows < burst:
        window.rows += 1
        return 0
    window.suppressed += 1
    return None


async def emit_op_audit(
    *,
    op_name: str,
    request_id: str,
    org: str,
    namespace: str,
    actor: str,
    subject: dict[str, Any],
) -> None:
    """Best-effort audit row for an op declared `audit=True`, which the call does not
    wait to land (`audit.emit_unawaited`)."""
    from server.observability import audit

    await audit.emit_unawaited(
        event_type=op_name,
        org=org,
        namespace=namespace,
        actor=actor,
        subject=subject,
        request_id=request_id,
    )


class ValidationError(Exception):
    """The ledger's copy of pydantic's ValidationError:
    the same class name for `args.error_class`, and a message that is
    `field: message` per error rather than pydantic's "N validation errors
    for Model" headline — so `bounded_error`'s first line names the field
    that failed."""


def validation_note(errors: list[dict[str, Any]]) -> Exception:
    from server.observability.event_args import validation_error_text

    return ValidationError(validation_error_text(errors))


def validation_errors(e: Any) -> list[dict[str, Any]]:
    """The errors of a pydantic ValidationError that a refusal lists (`listed_errors`),
    as JSON-safe dicts.

    `e.errors()` keeps the raising exception object under `ctx.error` for a
    `value_error` (any `@model_validator` / `@field_validator` that raises
    ValueError), and the response encoder then fails on it — the client would see
    a 500 for what is a 422. `e.json()` is the serialiser pydantic itself
    guarantees. It writes no `input`, so no value of the call is copied, and only
    the errors listed are decoded from its text. A list that cannot be written is
    one error with a fixed message (`_UNWRITTEN`), never the exception's own text,
    which quotes the call's values."""
    try:
        text = e.json(include_url=False, include_input=False)
        return listed_errors(items_keeping_non_finite(text))
    except Exception:  # noqa: BLE001 — never let the error report itself fail
        return [dict(_UNWRITTEN)]


# The one error that stands for a list that cannot be written. It names no field.
_UNWRITTEN: dict[str, Any] = {"type": "validation_error", "msg": "Input validation failed"}


def errors_more(e: Any, listed: list[dict[str, Any]]) -> int:
    """How many errors of `e` the refusal that lists `listed` leaves out; 0 for an `e`
    that counts none, and beside `_UNWRITTEN`, which stands for every error."""
    count = getattr(e, "error_count", None)
    if not callable(count) or listed == [_UNWRITTEN]:
        return 0
    return max(0, int(count()) - len(listed))
