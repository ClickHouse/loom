"""The PromQL runner and checks: one request to a Prometheus-compatible query API per leg,
for an approved template or an ad hoc query, under the registration's range, step, point
and series caps and with its enforced label matchers.

Before any request a template is read and every selector given the live source's matchers
(`promql.inject`), as an ad hoc query was when its call resolved, and the step, range,
points and the query's own ranges are checked (`promql.precheck`): a refusal spends no
budget and opens no connection. The request goes to the address `registrations.pin`
vetted, in plain text only to a loopback one, with the registration's host as its Host
header and TLS server name, never following a redirect, which could carry the credential
to another host. Its body is read under `live_result_max_bytes`, each chunk counted
against what the process may hold of results before the next is read, then parsed and
built into rows off the event loop. An answered series a matcher contradicts is withheld
(`promql.matches`), the rest are sorted by their labels and cut at `max_series`.

The upstream's error text never reaches an answer or a log line, and neither do the
query, its parameters, the credential or the tenant value: a log line names the
registration, the outcome, the status class and the time taken.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, cast

import httpx

from server.clients import upstream_draw
from server.core import gcra, webhooks
from server.core.background import bounded_gather
from server.core.ch import query_tag
from server.core.datetimes import utc_now
from server.core.hosts import egress_client
from server.core.read_envelope import LegState
from server.core.secrets_at_rest import unseal
from server.core.ttl_cache import memo
from server.live.api.models_sources import PromqlOptions
from server.live.app import broker, checklist, registrations
from server.live.app.checklist import Candidate
from server.live.app.pinned_clients import PinnedClients
from server.live.app.registrations import Pinned
from server.live.domain import checks, jsonrows, outcomes, promql
from server.live.domain.checks import CheckResult
from server.live.domain.model import (
    EngineAnswer,
    Estimate,
    JsonValue,
    Leg,
    LegContext,
    LegFailure,
    LegStats,
    Limits,
    Operation,
    SourceRow,
    Spec,
)
from server.live.domain.spec import Bound, bind
from server.live.store.sources import CREDENTIAL_PURPOSE
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the clients one process keeps, one per source, generation and host
CLIENTS_MAX: Final = 64
# The longest one checklist or golden request waits, in seconds.
# not a setting: a protocol bound, alike on every deployment
CHECK_REQUEST_S: Final = 10.0
# The most body one checklist or golden request reads.
# not a setting: a protocol bound, alike on every deployment
CHECK_BODY_MAX_BYTES: Final = 1024 * 1024
# The most of an error answer read for its error type.
# not a setting: a protocol bound, alike on every deployment
ERROR_BODY_MAX_BYTES: Final = 64 * 1024
# The time the upstream's own `timeout` leaves for the answer to arrive.
# not a setting: a margin inside the leg's deadline, which bounds the request
_ANSWER_SLACK_S: Final = 0.25
_TAG: Final = "live.check.promql"
# The words an `execution` error names when the upstream stopped at a limit of its own.
_LIMIT_WORDS: Final = ("sample", "point", "series")
# A version the credential item names: the upstream's words, kept only in this form.
_VERSION_CHARS: Final = 64
# not a setting: the most characters of the enforced matchers a checklist item's subject shows
_SUBJECT_MAX: Final = 512
# The checklist's caps: the lowest and highest points caps Loom serves. A range call that
# spans one step holds two points, so a cap of 1 would refuse every range call that does.
# not a setting: a protocol bound, alike on every deployment
POINTS_CAP_MIN: Final = 2
# not a setting: a protocol bound, alike on every deployment
POINTS_CAP_MAX: Final = 1_000_000
NO_MATCHERS: Final = "none: every series the credential reads is readable"


@memo(maxsize=256)
def _validated(engine_json: str) -> PromqlOptions:
    """The options a stored text holds, validated once for the text: validating compiles
    the pattern of each `=~` and `!~` matcher, and a leg, a check and an admin's view each
    read their row's options. A body's validation keeps nothing, since it runs before its
    caller is authorized; this text is a stored row's, or a registration's own options
    once its handler runs behind the role gate (`Candidate.engine_json`), and an entry is
    the text and its model, with no compiled pattern. Process-wide and holding tenants'
    options, so bounded twice: 256 entries, each a text Loom dumped from a model of at
    most 16 matchers of 1,024 characters. A text the model refuses is not kept, so it is
    refused at every read."""
    return PromqlOptions.model_validate_json(engine_json or "{}")


def options_of(engine_json: str) -> PromqlOptions:
    """The options `engine_json` holds, as the caller's own copy: the model is not
    frozen, and the validated one answers every reader of the text."""
    return _validated(engine_json).model_copy(deep=True)


def needs_secret(c: Candidate) -> bool:
    return options_of(c.engine_json).auth != "none"


# ---- the clients


def new_client(max_in_flight: int) -> httpx.AsyncClient:
    """A client that sends only pinned requests: no redirect is followed and no proxy or
    certificate setting of the environment is read."""
    return egress_client(
        verify=webhooks.tls(),
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(max_connections=max_in_flight),
    )


class _Clients(PinnedClients[httpx.AsyncClient]):
    """One client per (org, source id, generation, host) while the host resolves to the
    address it was built for, at most `CLIENTS_MAX`, the least recently used retired
    (`PinnedClients`). A request names the pinned address in its URL."""

    close_task = "live.promql.close"

    def __init__(self, max_clients: int = CLIENTS_MAX) -> None:
        super().__init__(max_clients)

    async def open(self, row: SourceRow, pinned: Pinned) -> httpx.AsyncClient:
        return new_client(row.limits.max_in_flight)

    async def close(self, client: httpx.AsyncClient) -> None:
        try:
            await client.aclose()
        except Exception as e:  # noqa: BLE001 — a client that fails to close is dropped all the same
            log.debug("live promql client close failed: %s", type(e).__name__)


_CLIENTS = _Clients()


@asynccontextmanager
async def _client(row: SourceRow, pinned: Pinned) -> AsyncIterator[httpx.AsyncClient]:
    held = await _CLIENTS.get(row, pinned)
    try:
        yield held.client
    finally:
        _CLIENTS.release(held)


# ---- the request


def _literal(address: str) -> str:
    """An address as a URL holds it: an IPv6 literal in brackets."""
    try:
        return f"[{address}]" if ipaddress.ip_address(address).version == 6 else address
    except ValueError:
        return address


@dataclass(frozen=True, slots=True)
class _Target:
    """Where and as whom a request goes: the pinned address's base URL and the headers
    every request of a source sends."""

    base: str
    headers: Mapping[str, str] = field(repr=False)
    pin: Pinned


def _target(
    opts: PromqlOptions, pin: Pinned, *, secure: bool, port: int, login: str, secret: str
) -> _Target:
    """The base URL on the pinned address, and the Host header (the registration's host,
    its port unless the scheme's own), the credential's and the tenant's."""
    scheme, default = ("https", 443) if secure else ("http", 80)
    host = _literal(pin.host)
    headers = {
        "Host": host if port == default else f"{host}:{port}",
        "Accept": "application/json",
    }
    if opts.auth == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif opts.auth == "basic":
        token = base64.b64encode(f"{login}:{secret}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    if opts.tenant_header:
        headers[opts.tenant_header] = opts.tenant_value
    base = f"{scheme}://{_literal(pin.address)}:{port}{opts.path_prefix}"
    return _Target(base=base, headers=headers, pin=pin)


def _row_target(row: SourceRow, opts: PromqlOptions, pin: Pinned, secret: str) -> _Target:
    return _target(opts, pin, secure=row.secure, port=row.port, login=row.login, secret=secret)


def _secret(row: SourceRow, opts: PromqlOptions) -> str:
    """The stored credential opened; a credential no root opens refuses the registration."""
    if opts.auth == "none":
        return ""
    secret = unseal(CREDENTIAL_PURPOSE, row.credential_enc)
    if not secret:
        raise LegFailure("unavailable", "registration_refused", breaker=False)
    return secret


def _granted(n: int) -> bool:
    """A `room` or `reserve` that grants every byte: a check request's body, which holds
    no result, and rows built off the loop, which are counted once built."""
    return True


@dataclass(slots=True)
class _Reserved:
    """The result bytes one answer holds under the open lease: its body's, asked for as
    it is read, which the rows built from it then take over."""

    granted: int = 0
    refused: bool = False

    def room(self, n: int) -> bool:
        """Whether `n` bytes of body fit what is granted, asking the lease for more
        `RESERVE_CHUNK`s as they are needed; False once it refuses."""
        self.granted = jsonrows.reserve_to(n, self.granted, broker.reserve_result_bytes)
        self.refused = self.granted < n
        return not self.refused

    def take_over(self, n: int) -> None:
        """Count the `n` bytes of the rows that replace the body: what its grant does not
        cover is held past the bound, as the rows exist (`broker.hold_result_bytes`)."""
        if n > self.granted:
            broker.hold_result_bytes(n - self.granted)
            self.granted = n


async def _read_bounded(
    resp: httpx.Response, limit: int, room: Callable[[int], bool] = _granted
) -> bytearray | None:
    """The body, as read and never copied, or None once it passes `limit` bytes or
    `room` refuses the bytes read so far, which stops the read."""
    body = bytearray()
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > limit or not room(len(body)):
            return None
    return body


def _unix(at: datetime) -> str:
    return f"{at.timestamp():.3f}"


def _seconds(s: float) -> str:
    """A duration as the query API's `timeout` and `step` read it: plain seconds, which
    it parses as a number, where a unit takes only whole counts (`9.750s` is refused)."""
    return f"{s:.3f}"


@dataclass(frozen=True, slots=True)
class _Asked:
    """What one request asks: the query as sent, its kind and its times."""

    text: str
    kind: promql.QueryKind
    start: datetime | None = None
    end: datetime | None = None
    step_s: float | None = None
    at: datetime | None = None

    def form(self, timeout_s: float) -> dict[str, str]:
        out = {"query": self.text, "timeout": _seconds(timeout_s)}
        if self.kind == "range" and self.start and self.end and self.step_s:
            out |= {
                "start": _unix(self.start),
                "end": _unix(self.end),
                "step": _seconds(self.step_s),
            }
        elif self.at is not None:
            out["time"] = _unix(self.at)
        return out

    @property
    def path(self) -> str:
        return "/api/v1/query_range" if self.kind == "range" else "/api/v1/query"


def _rendered(op: Operation, values: Mapping[str, Any]) -> str:
    """An operation's template filled from its bound `values`."""
    return promql.render_template(op.body["promql"], values, {p.name: p for p in op.params})


def asked(text: str, kind: promql.QueryKind, values: Mapping[str, Any]) -> _Asked:
    """The request that sends `text` with a leg's bound `values`. A range's start, end and
    step are each required where it binds, so the range checked as it binds is the one
    sent."""
    if kind == "range":
        return _Asked(
            text,
            "range",
            start=values.get("start"),
            end=values.get("end"),
            step_s=values.get("step"),
        )
    return _Asked(text, "instant", at=values.get("time"))


def _read(
    leg: Leg, matchers: Sequence[promql.MatcherLike], limits: Limits
) -> tuple[_Asked, promql.Precheck]:
    """The request of a leg, its query with the matchers, and the checks before it: a
    template is rendered and read here, in one pass over its tokens, an ad hoc query was
    read as its call resolved (`leg.statement`, `leg.ranges`). Raises PromqlUnreadable."""
    op = leg.operation
    if op is None:
        kind: promql.QueryKind = "range" if "step" in leg.params else "instant"
        a, ranges = asked(leg.statement or "", kind, leg.params), leg.ranges
    else:
        injected = promql.inject(_rendered(op, leg.params), matchers)
        a, ranges = asked(injected.text, promql.query_kind(op), leg.params), injected.ranges
    return a, promql.precheck(a.start, a.end, a.step_s, ranges, limits)


# ---- refusals before a request


def unreadable(e: promql.PromqlUnreadable) -> dict[str, Any]:
    """The rewrite of a query whose selectors cannot be read, or that is too long with
    the matchers."""
    return {"text": outcomes.PROMQL_UNREADABLE[e.rule], "operations": [], "rule": e.rule}


def _refusal_rewrite(pre: promql.Precheck, a: _Asked, limits: Limits) -> dict[str, Any]:
    """How to fix a refusal of the checks before a request, by its reason."""
    if pre.reason == "estimate_over_budget":
        text = outcomes.points_text(
            pre.span_s,
            a.step_s or 0.0,
            pre.points,
            limits.max_points_per_series,
            pre.min_step_s,
            pre.max_range_s,
        )
        return {"text": text, "params": ["step", "start", "end"]}
    if pre.reason == "required_filter_missing" and pre.field:
        text = outcomes.range_text("start", "end", limits.max_range_s, pre.span_s)
        return {"text": text, "params": ["start", "end"]}
    if pre.reason == "required_filter_missing":
        return {"text": outcomes.query_range_text(pre.span_s, limits.max_range_s), "params": []}
    if pre.field:
        schema = {"type": "duration", "required": True, "min": limits.min_step_s}
        text = outcomes.param_invalid_text("step", schema, a.step_s, [])
        return {"param": "step", "schema": schema, "value": a.step_s, "text": text}
    text = outcomes.resolution_text(pre.span_s, limits.min_step_s)
    return {"param": "", "schema": None, "value": None, "text": text}


# ---- the answer


def _failure(cls: outcomes.UpstreamClass, *, breaker: bool | None = None) -> LegFailure:
    return LegFailure(
        "unavailable",
        "upstream_error",
        detail={"class": cls, "identifier": ""},
        breaker=breaker,
    )


def _query_error(body: bytes | bytearray | None) -> outcomes.UpstreamClass | None:
    """The class of the query error an error answer's `errorType` names; None for an
    answer that names none. The error text is read only for a limit's words and never
    kept."""
    try:
        found = json.loads(body or b"{}")
    except ValueError:
        return None
    kind = found.get("errorType") if isinstance(found, dict) else None
    if kind in ("timeout", "canceled"):
        return "timeout"
    if kind == "execution":
        said = str(found.get("error", "")).lower()
        return "limit" if any(w in said for w in _LIMIT_WORDS) else "other"
    return "other" if kind == "bad_data" else None


def status_failure(
    status: int, headers: Mapping[str, str], body: bytes | bytearray | None
) -> LegFailure:
    """The failure of an answer that is no 200: a redirect, never followed, and any other
    status, by its class. A refusal of the credential, a rate limit and a query the
    upstream refused for this request say nothing of its health. A 429, and a 503 with a
    Retry-After of either form, is a rate limit, as the budget reads one
    (`gcra.parse_headers`); its wait is the pause the budget recorded from the same
    answer, which the broker reads. A query error is never tried again, whatever its
    status: the API answers a query timeout 503 and a cancel 499 (`errorType` `timeout`,
    `canceled`); any other 5xx is transient."""
    if 300 <= status < 400:
        return _failure("other")
    if status in (401, 403):
        return _failure("access_denied", breaker=False)
    if gcra.parse_headers(status, headers, now=time.time()).throttled:
        return LegFailure("rate_limited", None, breaker=False)
    cls = _query_error(body)
    if cls is not None or status in (400, 422):
        return _failure(cls or "other", breaker=None if cls == "timeout" else False)
    if status >= 500:
        return LegFailure("unavailable", "upstream_error", transient=True)
    return _failure("other")


@dataclass(frozen=True, slots=True)
class Answered:
    """A 200 answer read: its result type's columns, the rows of the series kept, each
    row one series, how many series no matcher contradicts (`total`), and how many were
    withheld."""

    columns: tuple[tuple[str, str], ...]
    rows: list[tuple[JsonValue, ...]]
    total: int
    withheld: int = 0


def _sample(pair: Any) -> list[JsonValue]:
    ts, value = pair
    return [float(ts), str(value)]


def read_answer(
    body: bytes | bytearray,
    matchers: Sequence[promql.MatcherLike] = (),
    max_series: int = 0,
) -> Answered | None:
    """A 200 answer's result as rows of its type's columns; None for an answer that is no
    successful query result. A series a matcher contradicts is withheld, and one without
    the matcher's label kept: an aggregation drops labels, and only a present label that
    differs is a contradiction. The rest are sorted by their labels, and rows are built
    for the first `max_series` alone; with `max_series` 0 nothing is sorted. CPU-bound on
    a large body: run it off the loop."""
    try:
        found = json.loads(body)
        if found.get("status") != "success":
            return None
        data = found["data"]
        kind, result = data["resultType"], data["result"]
        if kind in ("scalar", "string"):
            scalar: list[tuple[JsonValue, ...]] = [tuple(_sample(result))]
            return Answered(promql.SCALAR, scalar[:max_series], 1)
        if kind not in ("matrix", "vector"):
            return None
        kept: list[tuple[dict[str, str], Any]] = []
        withheld = 0
        for s in result:
            metric = {str(k): str(v) for k, v in s.get("metric", {}).items()}
            if any(promql.matches(metric, m) is False for m in matchers):
                withheld += 1
            else:
                kept.append((metric, s))
        if max_series:
            kept.sort(key=lambda k: json.dumps(k[0], sort_keys=True))
        rows: list[tuple[JsonValue, ...]] = []
        for metric, s in kept[:max_series]:
            # The label map is the row's own, never copied: a cast only for its type.
            labels = cast("JsonValue", metric)
            if kind == "matrix":
                rows.append((labels, [_sample(p) for p in s.get("values", [])]))
            else:
                rows.append((labels, *_sample(s["value"])))
        columns = promql.MATRIX if kind == "matrix" else promql.VECTOR
        return Answered(columns, rows, len(kept), withheld)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _rows(
    leg: Leg, body: bytearray, matchers: Sequence[promql.MatcherLike], max_series: int
) -> tuple[Answered, jsonrows.TableBuilder] | None:
    """A 200 answer read (`read_answer`) and the series kept built as the leg's rows
    within the call's row and byte bounds; None for an answer that is no query result.
    CPU-bound on a large answer, so it runs off the loop, where no lease is read: the
    caller counts the rows' bytes once they are built (`_Reserved.take_over`)."""
    answered = read_answer(body, matchers, max_series)
    if answered is None:
        return None
    op = leg.operation
    if op is not None and checks.golden_result(op.columns, answered.columns) is not None:
        raise _failure("columns_mismatch", breaker=False)
    builder = jsonrows.TableBuilder(
        answered.columns,
        fields=leg.fields,
        max_bytes=settings.live_result_max_bytes,
        max_rows=leg.max_rows,
        reserve=_granted,
    )
    for row in answered.rows:
        if not builder.add(row):
            break
    return answered, builder


def _answer(
    answered: Answered,
    builder: jsonrows.TableBuilder,
    limits: Limits,
    *,
    estimate: Estimate,
    started: float,
) -> EngineAnswer:
    """The leg's answer from a 200: the rows built of the series kept, cut at
    `max_series`, whose table counts every series no matcher contradicts."""
    stats = LegStats(
        elapsed_ms=int((time.monotonic() - started) * 1000),
        upstream_calls=1,
        rows_read=None,
        bytes_read=None,
    )
    stopped = builder.stopped
    table = builder.build(exact=stopped is None)
    state: LegState = "cut_off" if stopped == "bytes" else "searched"
    reason = "bytes" if stopped == "bytes" else None
    if answered.total > limits.max_series and stopped is None:
        table = replace(table, total=answered.total, total_exact=True)
        state, reason = "cut_off", "series"
    return EngineAnswer(
        table=table,
        bytes=builder.bytes,
        unplaceable=answered.withheld,
        stats=stats,
        state=state,
        reason=reason,
        as_of=utc_now(),
        estimate=estimate,
    )


def _status_class(status: int) -> str:
    return f"{status // 100}xx"


async def _draw(method_class: str) -> None:
    """One call from the registration's budget, on the query's class; a refusal sent
    nothing."""
    try:
        await upstream_draw.draw(method_class)
    except upstream_draw.BudgetDenied as e:
        raise LegFailure("rate_limited", None, retry_after_s=e.retry_after_s, breaker=False) from e


async def _send(
    row: SourceRow,
    ctx: LegContext,
    target: _Target,
    a: _Asked,
    method_class: str,
    started: float,
    reserved: _Reserved,
) -> tuple[int, dict[str, str], bytearray | None]:
    """One query request to the pinned address, reported to the budget once: its status,
    headers and body read under its bound, a 200's bytes reserved in `reserved` as they
    arrive (None past the bound or once the lease refuses them). A request past the leg's
    deadline is cut off."""
    form = a.form(max(1.0, ctx.remaining_s() - _ANSWER_SLACK_S))
    headers = dict(target.headers)
    if ctx.traceparent:
        headers["traceparent"] = ctx.traceparent
    status = 0
    try:
        async with (
            _client(row, target.pin) as client,
            client.stream(
                "POST",
                target.base + a.path,
                data=form,
                headers=headers,
                # Marks the send pinned: the host was vetted before its address was.
                extensions={"sni_hostname": target.pin.host},
                timeout=max(0.001, ctx.remaining_s()),
            ) as resp,
        ):
            status = resp.status_code
            await upstream_draw.observed(status, resp.headers, method_class)
            if status != 200:
                return status, dict(resp.headers), await _read_bounded(resp, ERROR_BODY_MAX_BYTES)
            bound = settings.live_result_max_bytes
            return status, dict(resp.headers), await _read_bounded(resp, bound, reserved.room)
    except httpx.TimeoutException as e:
        raise LegFailure("cut_off", "deadline") from e
    finally:
        log.debug(
            "live promql leg %s: status %s in %d ms",
            row.source_id,
            _status_class(status) if status else "none",
            int((time.monotonic() - started) * 1000),
        )


async def run(leg: Leg, ctx: LegContext) -> EngineAnswer:
    """Run one PromQL leg: the query read and given the live source's matchers, the
    range, step and points checked, then one request to the pinned address, drawn from
    the registration's budget. A refusal before the request sends nothing and spends
    nothing; a call for its estimate alone answers the points with nothing sent."""
    row = await registrations.leg_row(leg.registration)
    opts = options_of(row.engine_json)
    limits = row.limits
    started = time.monotonic()
    try:
        # A template is read off the event loop; an ad hoc query is not read again.
        if leg.operation is None:
            a, pre = _read(leg, opts.enforced_matchers, limits)
        else:
            a, pre = await asyncio.to_thread(_read, leg, opts.enforced_matchers, limits)
    except promql.PromqlUnreadable as e:
        return EngineAnswer.refused(
            "sql_refused", rewrite=unreadable(e), stats=LegStats(elapsed_ms=0, upstream_calls=0)
        )
    est = Estimate(
        rows=None,
        marks=None,
        parts=None,
        ceiling=limits.max_points_per_series,
        estimable=True,
        counts_withheld=False,
        points=pre.points,
    )
    if pre.reason is not None:
        return EngineAnswer.refused(
            pre.reason,
            rewrite=_refusal_rewrite(pre, a, limits),
            estimate=est if pre.reason == "estimate_over_budget" else None,
            stats=LegStats(elapsed_ms=0, upstream_calls=0),
        )
    pin = await registrations.pin(row)
    if pin.refusal:
        return EngineAnswer(
            state="unavailable",
            reason="registration_refused",
            stats=LegStats(elapsed_ms=0, upstream_calls=0),
        )
    if leg.estimate_only:
        return EngineAnswer.estimated(est, upstream_calls=0)
    secret = _secret(row, opts)
    method_class = f"promql.{a.kind}"
    reserved = _Reserved()
    try:
        await _draw(method_class)
        target = _row_target(row, opts, pin, secret)
        status, answered_headers, body = await _send(
            row, ctx, target, a, method_class, started, reserved
        )
        if status != 200:
            raise status_failure(status, answered_headers, body)
        if body is None:
            stats = LegStats(elapsed_ms=int((time.monotonic() - started) * 1000), upstream_calls=1)
            if reserved.refused:
                return EngineAnswer(stats=stats, state="skipped", reason="budget", estimate=est)
            # The declared columns; an ad hoc query's are its kind's first shape.
            op = leg.operation
            columns = op.columns if op is not None else promql.SHAPES[a.kind][0]
            empty = jsonrows.table_of(columns, [], exact=False)
            return EngineAnswer(
                table=empty,
                stats=stats,
                state="cut_off",
                reason="bytes",
                as_of=utc_now(),
                estimate=est,
            )
        built = await asyncio.to_thread(_rows, leg, body, opts.enforced_matchers, limits.max_series)
        if built is None:
            raise _failure("other")
    except LegFailure as e:
        # The points are known before anything is sent: a leg that fails keeps them.
        e.estimate = est
        raise
    answered, builder = built
    reserved.take_over(builder.bytes)
    return _answer(answered, builder, limits, estimate=est, started=started)


# ---- the checklist (items 1 to 7)


def _result(code: checks.CheckCode, ok: bool, **kw: Any) -> CheckResult:
    return checks.result(code, ok, engine="promql", **kw)


def _compact(seconds: float) -> str:
    """A duration as PromQL writes it: `7d`, `36h`, `90m`, else seconds, `1209601s` or
    `0.5s`, never in exponent form."""
    for unit, size in (("d", 86_400), ("h", 3_600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{outcomes.seconds_text(seconds, grouped=False)}s"


def caps_subject(limits: Limits) -> str:
    return (
        f"range {_compact(limits.max_range_s)}, step at least {_compact(limits.min_step_s)}, "
        f"{limits.max_points_per_series} points per series, {limits.max_series} series"
    )


def matchers_subject(opts: PromqlOptions) -> str:
    if not opts.enforced_matchers:
        return NO_MATCHERS
    return ", ".join(m.render() for m in opts.enforced_matchers)[:_SUBJECT_MAX]


def static_items(opts: PromqlOptions, limits: Limits) -> list[CheckResult]:
    """Items 5 to 7, read from the options alone, each naming what it judged. Items 5 and
    6 pass: `PromqlOptions` refuses a tenant header without a value, and a matcher whose
    regular expression RE2 does not compile, before any options are stored or read, so
    the items list what the source holds. Item 7 judges the caps `LiveLimits` leaves open
    (`max_series` is at least 1 there)."""
    caps_ok = (
        limits.min_step_s >= 1
        and POINTS_CAP_MIN <= limits.max_points_per_series <= POINTS_CAP_MAX
        and limits.max_range_s >= limits.min_step_s
    )
    return [
        _result("promql_tenant_header", True, subject=opts.tenant_header),
        _result("promql_matchers", True, subject=matchers_subject(opts)),
        _result("promql_caps", caps_ok, subject=caps_subject(limits)),
    ]


async def _check_request(
    client: httpx.AsyncClient, target: _Target, method: str, path: str, timeout_s: float, **kw: Any
) -> tuple[int, bytearray | None]:
    """One check request: its status and its body read under `CHECK_BODY_MAX_BYTES`
    (None past it). A request that fails to connect or times out raises."""
    async with client.stream(
        method,
        target.base + path,
        headers=dict(target.headers),
        extensions={"sni_hostname": target.pin.host},
        timeout=timeout_s,
        **kw,
    ) as resp:
        return resp.status_code, await _read_bounded(resp, CHECK_BODY_MAX_BYTES)


def _version(body: bytearray | None) -> str | None:
    """A buildinfo answer's version, kept only as plain version characters; None when the
    answer is no successful buildinfo."""
    try:
        found = json.loads(body or b"")
    except ValueError:
        return None
    if not isinstance(found, dict) or found.get("status") != "success":
        return None
    data = found.get("data")
    if not isinstance(data, dict):
        return None
    raw = str(data.get("version", ""))[:_VERSION_CHARS]
    return "".join(c for c in raw if c.isalnum() or c in "._+-")


def _one_sample(body: bytearray | None) -> bool:
    answered = read_answer(body) if body is not None else None
    return answered is not None and answered.columns == promql.VECTOR and answered.total == 1


async def check(c: Candidate, secret: str, *, principal: str) -> tuple[list[CheckResult], str, str]:
    """The PromQL checklist before the golden check, items 1 to 7: (results, the API's
    version, "[]"). The host and TLS come first, then the credential (buildinfo answers
    under it and the tenant header) and a query (`vector(1)` answers one sample) on one
    client, each request bounded by `CHECK_REQUEST_S`; the options' items always run.
    `principal` names no one upstream: a metrics API keeps no per-caller tag."""
    del principal
    with query_tag(_TAG):
        opts = options_of(c.engine_json)
        tail = static_items(opts, c.limits)
        results, pin = await checklist.reach(c)
        if pin is None:
            return [*results, *tail], "", "[]"
        if opts.auth == "basic" and not c.login:
            failed = _result("promql_login", False, detail=checks.PROMQL_NO_LOGIN)
            return [*results, failed, *tail], "", "[]"
        target = _target(opts, pin, secure=c.secure, port=c.port, login=c.login, secret=secret)
        version = ""
        try:
            async with _check_client(c.limits) as client:
                status, body = await _check_request(
                    client, target, "GET", "/api/v1/status/buildinfo", CHECK_REQUEST_S
                )
                found = _version(body) if status == 200 else None
                if found is None:
                    detail = (
                        checks.PROMQL_REFUSED if status in (401, 403) else checks.PROMQL_NO_BUILD
                    )
                    failed = _result("promql_login", False, detail=detail)
                    return [*results, failed, *tail], "", "[]"
                version = found
                results.append(_result("promql_login", True, subject=version))
                status, body = await _check_request(
                    client,
                    target,
                    "POST",
                    "/api/v1/query",
                    CHECK_REQUEST_S,
                    data={"query": "vector(1)", "timeout": _seconds(CHECK_REQUEST_S)},
                )
                results.append(_result("promql_query_api", status == 200 and _one_sample(body)))
        except (httpx.HTTPError, TimeoutError) as e:
            log.info("live promql check: no answer: %s", type(e).__name__)
            if not any(r.code == "promql_login" for r in results):
                failed = _result("promql_login", False, detail=checks.LOGIN_UNREACHABLE)
            else:
                failed = _result("promql_query_api", False)
            results.append(failed)
        return [*results, *tail], version, "[]"


@asynccontextmanager
async def _check_client(limits: Limits) -> AsyncIterator[httpx.AsyncClient]:
    """A client of its own for one checklist or golden check run, closed after it."""
    client = new_client(max(1, limits.max_in_flight))
    try:
        yield client
    finally:
        await client.aclose()


# ---- the golden check (item 8)


async def _golden(
    client: httpx.AsyncClient,
    target: _Target,
    op: Operation,
    row: SourceRow,
    opts: PromqlOptions,
    deadline: float,
) -> tuple[str, str] | None:
    """(code, subject) of one operation that fails the golden check; None when it passes.
    Its answer's samples are discarded unread, and none of its text is kept."""
    bound = bind(op, op.golden_params, utc_now(), limits=row.limits)
    if not isinstance(bound, Bound):
        return "golden_params_invalid", ""
    try:
        injected = promql.inject(_rendered(op, bound.values), opts.enforced_matchers)
    except promql.PromqlUnreadable:
        return "golden_params_invalid", ""
    a = asked(injected.text, promql.query_kind(op), bound.values)
    if promql.precheck(a.start, a.end, a.step_s, injected.ranges, row.limits).reason:
        return "golden_params_invalid", ""
    timeout_s = min(CHECK_REQUEST_S, deadline - time.monotonic())
    if timeout_s <= 0:
        return "timeout", ""
    try:
        status, body = await _check_request(
            client, target, "POST", a.path, timeout_s, data=a.form(timeout_s)
        )
    except httpx.TimeoutException:
        return "timeout", ""
    except httpx.HTTPError:
        return "other", ""
    if status != 200:
        failure = status_failure(status, {}, body)
        return str(failure.detail.get("class") or "other"), ""
    if body is None:
        return "limit", ""
    answered = await asyncio.to_thread(read_answer, body)
    if answered is None:
        return "other", ""
    if checks.golden_result(op.columns, answered.columns) is not None:
        return "columns_mismatch", checks.column_difference(op.columns, answered.columns)
    return None


async def check_spec(
    row: SourceRow, spec: Spec, *, deadline: float, principal: str, approver: str = ""
) -> CheckResult:
    """The golden check of `spec` on the stored registration `row`: each operation, at
    most `limits.max_in_flight` at once, its golden parameters bound, rendered, given the
    matchers and checked, then one request of its own kind to the pinned address whose
    result type must be the declared shape, all until `deadline` (monotonic). It runs no
    leg: it draws no budget and holds no result bytes. A failure names the first
    operation by id that failed and its fixed code, an operation not answered by the
    deadline reading `timeout`; a refused pin fails its item (`Pinned.failed_item`: the
    host, or TLS for a plain request to a host that resolves off loopback) and a credential
    no root opens the credential item. `approver` is unused: an operation reads as its
    registration."""
    del principal, approver
    with query_tag(_TAG):
        opts = options_of(row.engine_json)
        pin = await registrations.pin(row)
        if pin.refusal:
            return pin.failed_item("promql")
        try:
            secret = _secret(row, opts)
        except LegFailure:
            return checks.credential_unopened("promql")
        target = _row_target(row, opts, pin, secret)
        ops = [spec.operations[i] for i in sorted(spec.operations)]
        found: dict[str, tuple[str, str] | None] = {}

        async def one(client: httpx.AsyncClient, op: Operation) -> None:
            found[op.id] = await _golden(client, target, op, row, opts, deadline)

        async with _check_client(row.limits) as client:
            try:
                # A read restarts its own timeout at each chunk: this bounds the whole.
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    await bounded_gather(row.limits.max_in_flight, (one(client, op) for op in ops))
            except TimeoutError:
                pass  # the operations not answered by the deadline read `timeout`
        fix = checks.PROMQL_CHECK_ITEMS["golden"].fix
        for op in ops:
            if (failed := found.get(op.id, ("timeout", ""))) is not None:
                code, subject = failed
                return _result(
                    "golden", False, detail=code, operation=op.id, subject=subject, fix=fix
                )
        return _result("golden", True)
