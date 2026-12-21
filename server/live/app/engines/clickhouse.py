"""The ClickHouse runner: one approved operation's statement on the registration's host,
and the helpers every statement of a live call builds its id, settings and headers with.

A statement's answer is read raw (`JSONCompactEachRowWithNamesAndTypes`) and parsed line
by line on the event loop, so a slow or hanging target holds only its own task, never a
thread Loom's own ClickHouse reads need. Nothing is answered until the read ends cleanly
or Loom stops it at a bound: an error after some rows is still the leg's failure.

The target sees, per statement, a query id that names the request, the call and the
attempt, a `log_comment` that names the operation, and a `quota_key` that is a keyed
hash of the principal set; the parameter values go to it bound, never in the text.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, NoReturn

from clickhouse_connect.driver.exceptions import ProgrammingError

from server.clients import upstream_draw
from server.core.background import TaskSet
from server.core.ch_errors import error_code, is_transient_network_error
from server.core.datetimes import utc_now
from server.core.secrets_at_rest import unseal
from server.core.single_flight import SingleFlight
from server.live.app import broker, registrations
from server.live.app.registrations import Pinned
from server.live.domain import checks, digests, jsonrows, outcomes
from server.live.domain.model import (
    EngineAnswer,
    JsonValue,
    Leg,
    LegContext,
    LegFailure,
    LegStats,
    Operation,
    SourceRow,
)
from server.live.domain.spec import statement_of
from server.live.store import remote_clickhouse
from server.live.store.remote_clickhouse import CREDENTIAL_PURPOSE
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the clients one process keeps, one per source, generation and host
CLIENTS_MAX: Final = 256
# A statement's wait for the target's next bytes beyond the registration's longest leg.
# not a setting: a protocol bound, alike on every deployment
_READ_SLACK_S: Final = 10.0
# The body read after the first line that is no row, for the error code in it.
# not a setting: a protocol bound, alike on every deployment
TRAILER_MAX_BYTES: Final = 4096
_FORMAT: Final = "JSONCompactEachRowWithNamesAndTypes"
_CODE: Final = re.compile(rb"Code: (\d+)")
# A quoted name in a driver error, matched against the source's declared names only.
_QUOTED: Final = re.compile(r"'([^'\n]{1,256})'|`([^`\n]{1,256})`")

_WIDE_INTS: Final = frozenset({"Int64", "UInt64", "Int128", "UInt128", "Int256", "UInt256"})
_FLOATS: Final = frozenset({"Float32", "Float64", "BFloat16"})
# Sent as JSON text with `date_time_output_format = 'iso'`: kept as the server wrote it.
_TEXTS: Final = frozenset(
    {
        "String",
        "FixedString",
        "UUID",
        "IPv4",
        "IPv6",
        "Enum8",
        "Enum16",
        "Date",
        "Date32",
        "DateTime",
        "DateTime64",
        "Time",
        "Time64",
    }
)


# ---- the statement helpers


def statement_id(ctx: LegContext, part: str) -> str:
    """The query id of one statement of a leg: `part` is `run`, `estimate`, `guard` or
    `kill`. The request id may repeat (an SDK sends one id on every retry), so the
    attempt's nonce keeps the id unique on the target, which refuses a second running
    statement with the same id."""
    return f"loom_{ctx.request_id}_{ctx.nonce}_{ctx.index}_{ctx.attempt}_{part}"


def log_comment_of(request_id: str, op_address: str, principal: str) -> str:
    """The `log_comment` a statement carries into the target's query log."""
    return json.dumps(
        {
            "loom_request": request_id,
            "op": op_address,
            "principal": digests.principal_tag(principal, secret=settings.jwt_secret),
        },
        separators=(",", ":"),
    )


def statement_settings(
    row: SourceRow, ctx: LegContext, stop: float, part: str, *, op: str
) -> dict[str, Any]:
    """What a statement of operation `op` sends as its settings: `max_execution_time` in
    whole seconds to `stop` (monotonic), at least 1 and at most the registration's
    longest leg; its `log_comment`; every DateTime as UTC ISO 8601 with `Z`; the admission
    wait to `stop` on a server that has the setting; and the query id and quota key,
    which the client sends as URL parameters, where ClickHouse reads them."""
    left = stop - time.monotonic()
    sent: dict[str, Any] = {
        "max_execution_time": max(1, min(math.floor(left), math.floor(row.limits.max_execution_s))),
        "log_comment": log_comment_of(
            ctx.request_id, f"{row.namespace}/{row.source_name}/{op}", ctx.principal
        ),
        "date_time_output_format": "iso",
    }
    if "workload_admission_timeout_ms" in checks.sent_settings_for(row.server_version):
        sent["workload_admission_timeout_ms"] = max(1, math.floor(left * 1000))
    sent["query_id"] = statement_id(ctx, part)
    sent["quota_key"] = digests.principal_tag(ctx.principal, secret=settings.jwt_secret)
    return sent


def statement_headers(ctx: LegContext) -> dict[str, str]:
    """The trace context a statement sends as an HTTP header, when a span records."""
    return {"traceparent": ctx.traceparent} if ctx.traceparent else {}


# ---- clients


@dataclass(slots=True)
class _Held:
    client: Any
    loop: asyncio.AbstractEventLoop
    # The blocks reading through the client now; a retired client closes after the last.
    users: int = 0
    retired: bool = False
    # Built for a caller of an older generation than one held: kept by no one but its
    # users, and retired after the last.
    stale: bool = False


_Key = tuple[str, str, int, str, str]


class _Clients:
    """One long-lived client per (org, source id, generation, host, pinned address), so
    no client is built per principal or per call: the quota key rides each statement.
    At most `CLIENTS_MAX`, the least recently used evicted. A client of the same source
    with an older generation, or of the same host at another address, is retired when a
    newer one is built, and one built for an older generation than one held serves only
    the callers that asked for it. A retired or evicted client closes once no block reads
    through it. Building is shared per key, and a failed build is not kept."""

    def __init__(self, max_clients: int = CLIENTS_MAX) -> None:
        self._held: OrderedDict[_Key, _Held] = OrderedDict()
        self._building: SingleFlight[_Key, _Held] = SingleFlight()
        self._closing = TaskSet()
        self._max = max_clients

    async def get(self, row: SourceRow, pinned: Pinned) -> _Held:
        """The key's client with one more user, counted in the step that finds it live:
        one retired while its build was awaited is built again, so `release` never
        meets a client that closed under its user."""
        key = (row.org, row.source_id, row.generation, pinned.host, pinned.address)
        while True:
            held = self._held.get(key)
            if held is not None and held.loop is asyncio.get_running_loop():
                self._held.move_to_end(key)
            else:
                build = functools.partial(self._build, key, row, pinned)
                held = await self._building.run(key, build)
            if not held.retired:
                held.users += 1
                return held

    async def _build(self, key: _Key, row: SourceRow, pinned: Pinned) -> _Held:
        password = unseal(CREDENTIAL_PURPOSE, row.credential_enc)
        if not password:
            raise LegFailure("unavailable", "registration_refused", breaker=False)
        client = await remote_clickhouse.client(
            {
                "host": pinned.host,
                "port": row.port,
                "secure": row.secure,
                "database": row.database,
                "login": row.login,
            },
            password=password,
            address=pinned.address,
            read_timeout_s=row.limits.max_execution_s + _READ_SLACK_S,
        )
        held = _Held(client, asyncio.get_running_loop())
        org, source_id, generation, host, _ = key
        if any(k[:2] == (org, source_id) and k[2] > generation for k in self._held):
            held.stale = True
            return held
        replaced = [
            k
            for k in self._held
            if k[:2] == (org, source_id)
            and (k[2] < generation or (k[2] == generation and k[3] == host))
        ]
        for k in replaced:
            self.retire(self._held.pop(k))
        self._held[key] = held
        while len(self._held) > self._max:
            self.retire(self._held.popitem(last=False)[1])
        return held

    def retire(self, held: _Held) -> None:
        held.retired = True
        if held.users == 0:
            self._close(held)

    def _close(self, held: _Held) -> None:
        # A client of another event loop (a test's, ended) cannot close here: dropped.
        if held.loop is asyncio.get_running_loop():
            self._closing.spawn(_close(held.client), name="live.clickhouse.close", detached=True)

    def release(self, held: _Held) -> None:
        held.users -= 1
        if held.users == 0 and (held.retired or held.stale):
            # Retired, so a caller of the same build that resumes after this builds again.
            self.retire(held)


async def _close(client: Any) -> None:
    try:
        await client.close()
    except Exception as e:  # noqa: BLE001 — a client that fails to close is dropped all the same
        log.debug("live clickhouse client close failed: %s", type(e).__name__)


_CLIENTS = _Clients()


@asynccontextmanager
async def client_for(row: SourceRow, host: str) -> AsyncIterator[Any]:
    """The client for `host` (`row.host` or one of `row.replica_hosts`), connected to the
    address `registrations.pin` vetted for it, held for the block. A refused pin or a
    stored credential that cannot be opened raises
    `LegFailure("unavailable", "registration_refused", breaker=False)`."""
    pinned = await registrations.pin(row, host)
    if pinned.refusal:
        raise LegFailure("unavailable", "registration_refused", breaker=False)
    held = await _CLIENTS.get(row, pinned)
    try:
        yield held.client
    finally:
        _CLIENTS.release(held)


# ---- the run statement's answer


def _unbounded(n: int) -> bool:
    """The room of a stream with no table behind it yet: its header lines."""
    return True


class RowStream:
    """One statement's answer as it is read: `header` holds the (name, type) pairs of its
    first two lines, and iterating yields each later line as a row, its numbers with a
    fraction as Decimal. The first line that is no JSON array of the header's arity is
    the target's error trailer: the leg fails with the class of the code it names. A
    line longer than `max_line` ends the rows and sets `overlong`, and one whose bytes
    `room` refuses (the process holds no more rows) ends them too."""

    def __init__(self, chunks: AsyncIterator[bytes], *, max_line: int) -> None:
        self._chunks = chunks
        self._max_line = max_line
        self._buf = bytearray()
        # The first unread byte of `_buf`; the read part is dropped once per chunk.
        self._at = 0
        # The first byte of `_buf` not yet searched for a newline.
        self._scan = 0
        self._ended = False
        self.header: tuple[tuple[str, str], ...] = ()
        self.overlong = False
        # Asked for the bytes of a line still being read, so a wide row's buffer counts
        # against what the process holds before it is parsed (`TableBuilder.room`).
        self.room: Callable[[int], bool] = _unbounded

    async def _more(self) -> bool:
        """Append the body's next chunk, yielding to the loop after it; False at its end."""
        if self._ended:
            return False
        chunk = await anext(self._chunks, None)
        if chunk is None:
            self._ended = True
            return False
        del self._buf[: self._at]
        self._scan -= self._at
        self._at = 0
        self._buf += chunk
        await asyncio.sleep(0)
        return True

    async def _line(self) -> bytes | None:
        """The next whole line without its newline; None at the end of the body, of an
        overlong line or of one the process has no room for."""
        while True:
            end = self._buf.find(b"\n", self._scan)
            if end >= 0:
                line = bytes(self._buf[self._at : end])
                self._at = self._scan = end + 1
                return line
            self._scan = len(self._buf)
            pending = self._scan - self._at
            if pending > self._max_line:
                self.overlong = True
                return None
            if not self.room(pending):
                return None
            if not await self._more():
                if self._at < len(self._buf):
                    line = bytes(self._buf[self._at :])
                    self._at = self._scan = len(self._buf)
                    return line
                return None

    async def _trailer(self, line: bytes) -> NoReturn:
        """Fail on the error trailer that starts at `line`: its code is the first one in
        that line and the next `TRAILER_MAX_BYTES` of the body. Nothing else of the text
        is kept."""
        while len(self._buf) - self._at < TRAILER_MAX_BYTES and await self._more():
            pass
        after = bytes(self._buf[self._at : self._at + TRAILER_MAX_BYTES])
        found = _CODE.search(line + b"\n" + after)
        code = int(found.group(1)) if found else None
        raise LegFailure(
            "unavailable",
            "upstream_error",
            detail={"class": outcomes.upstream_class(code), "identifier": ""},
        )

    async def open(self) -> None:
        names, types = await self._line(), await self._line()
        try:
            header = list(zip(json.loads(names or b""), json.loads(types or b""), strict=True))
        except (TypeError, ValueError):
            await self._trailer(names or b"")
        if not all(isinstance(n, str) and isinstance(t, str) for n, t in header):
            await self._trailer(names or b"")
        self.header = tuple(header)

    def __aiter__(self) -> RowStream:
        return self

    async def __anext__(self) -> list[Any]:
        line = await self._line()
        if line is None:
            raise StopAsyncIteration
        try:
            row = json.loads(line, parse_float=Decimal)
        except ValueError:
            row = None
        if not isinstance(row, list) or len(row) != len(self.header):
            await self._trailer(line)
        return row


@asynccontextmanager
async def stream_rows(
    client: Any,
    sql: str,
    params: Mapping[str, Any],
    *,
    sent: Mapping[str, Any],
    headers: Mapping[str, str],
) -> AsyncIterator[RowStream]:
    """The run statement with the settings `sent`, its header read. Leaving the block
    closes the response, which stops the query on the target."""
    body = await client.raw_stream(
        sql,
        parameters=dict(params),
        settings=dict(sent),
        fmt=_FORMAT,
        transport_settings=dict(headers),
    )
    async with body:
        stream = RowStream(body, max_line=settings.live_result_max_bytes)
        await stream.open()
        yield stream


# ---- values


Decoder = Callable[[Any], JsonValue]


def _loose(value: Any) -> JsonValue:
    """A value of a type with no decoder of its own, numbers kept as numbers."""
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, list):
        return [_loose(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _loose(v) for k, v in value.items()}
    return jsonrows.normalise(value)


def _wide_int(value: Any) -> JsonValue:
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return _loose(value)
    return n if -jsonrows.SAFE_INT_MAX <= n <= jsonrows.SAFE_INT_MAX else str(n)


def _float(value: Any) -> JsonValue:
    if value is None or isinstance(value, bool):
        return value
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _decimal(value: Any) -> JsonValue:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return jsonrows.normalise(value) if isinstance(value, Decimal) else _loose(value)


def _text(value: Any) -> JsonValue:
    return value if value is None or isinstance(value, str) else _loose(value)


def _array(each: Decoder) -> Decoder:
    def decode(value: Any) -> JsonValue:
        return [each(v) for v in value] if isinstance(value, list) else _loose(value)

    return decode


def _map(each: Decoder) -> Decoder:
    def decode(value: Any) -> JsonValue:
        if isinstance(value, dict):
            return {str(k): each(v) for k, v in value.items()}
        return _loose(value)

    return decode


def _tuple(names: Sequence[str], each: Sequence[Decoder]) -> Decoder:
    by_name = dict(zip(names, each, strict=False))

    def decode(value: Any) -> JsonValue:
        if isinstance(value, list) and len(value) == len(each):
            return [d(v) for d, v in zip(each, value, strict=True)]
        if isinstance(value, dict):
            return {str(k): by_name.get(k, _loose)(v) for k, v in value.items()}
        return _loose(value)

    return decode


def _of(t: Any) -> Decoder:
    base = t.base_type
    if base in _WIDE_INTS:
        return _wide_int
    if base in _FLOATS:
        return _float
    if base == "Decimal":
        return _decimal
    if base in _TEXTS:
        return _text
    if base in ("Array", "SimpleAggregateFunction"):
        inner = _of(t.element_type)
        return _array(inner) if base == "Array" else inner
    if base == "Map":
        return _map(_of(t.value_type))
    if base == "Tuple":
        return _tuple(t.element_names or (), [_of(e) for e in t.element_types])
    if base == "Nested":
        return _array(_tuple(t.element_names or (), [_of(e) for e in t.element_types]))
    if base == "Bool" or base.startswith(("Int", "UInt")):
        return jsonrows.normalise
    return _loose


@functools.lru_cache(maxsize=1024)
def _decoder(type_name: str) -> Decoder:
    """The decoder of one column type, parsed once by clickhouse-connect's type parser;
    a type it cannot parse keeps its values loosely."""
    from clickhouse_connect.datatypes.registry import get_from_name

    try:
        return _of(get_from_name(type_name))
    except Exception:  # noqa: BLE001 — a type the parser does not know still answers its values
        return _loose


def decode_row(types: Sequence[str]) -> Callable[[Sequence[Any]], tuple[JsonValue, ...]]:
    """The one row encoding, by column type: a Decimal as its exact text; a float as a
    number, a non-finite one as null; a 64-bit or wider integer as a number within
    ±(2**53 - 1), else as its decimal text; a time as the ISO text the server sent; a
    UUID, address, enum or string as text; arrays, tuples, maps and nullable or
    low-cardinality columns walked to their elements."""
    decoders = tuple(_decoder(t) for t in types)

    def decode(raw: Sequence[Any]) -> tuple[JsonValue, ...]:
        return tuple(d(v) for d, v in zip(decoders, raw, strict=True))

    return decode


# ---- failures


def _declared(row: SourceRow, op: Operation | None) -> frozenset[str]:
    """The names an error may be reported by: the operation's columns and parameters,
    and the allowed objects and their columns."""
    names: set[str] = set()
    if op is not None:
        names.update(name for name, _ in op.columns)
        names.update(p.name for p in op.params)
    try:
        objects = json.loads(row.objects_json or "[]")
    except ValueError:
        objects = []
    for obj in objects if isinstance(objects, list) else ():
        if not isinstance(obj, dict):
            continue
        full = str(obj.get("object", ""))
        names.update((full, full.rpartition(".")[2]))
        names.update(
            str(c.get("name", "")) for c in obj.get("columns") or () if isinstance(c, dict)
        )
    names.discard("")
    return frozenset(names)


def error_class(
    exc: BaseException, row: SourceRow, op: Operation | None
) -> tuple[outcomes.UpstreamClass, str | None]:
    """The class of a statement's failure, and the first quoted name in its text that
    the source declares (`_declared`), else None. A setting the client judged
    unchangeable is `access_denied`. The text is read for that match only."""
    if isinstance(exc, ProgrammingError):
        cls: outcomes.UpstreamClass = "access_denied"
    else:
        cls = outcomes.upstream_class(error_code(exc))
    names = _declared(row, op)
    for found in _QUOTED.finditer(str(exc)):
        if (token := found.group(1) or found.group(2)) in names:
            return cls, token
    return cls, None


def _failure(e: Exception, op: Operation | None, row: SourceRow) -> LegFailure:
    """The leg's failure for a driver error: a dropped connection runs once more, and
    anything else is an `upstream_error` of its class."""
    if is_transient_network_error(e):
        return LegFailure("unavailable", "upstream_error", transient=True)
    cls, identifier = error_class(e, row, op)
    log.debug("live clickhouse statement failed: code %s, class %s", error_code(e), cls)
    return LegFailure(
        "unavailable", "upstream_error", detail={"class": cls, "identifier": identifier or ""}
    )


async def _draw() -> None:
    """One call from the leg's upstream budget; a refusal sent nothing. A budget store
    that did not answer propagates, so the broker reads it as nothing sent."""
    try:
        await upstream_draw.draw("default")
    except upstream_draw.BudgetDenied as e:
        raise LegFailure("rate_limited", None, retry_after_s=e.retry_after_s, breaker=False) from e


# ---- the runner


async def run_operation(leg: Leg, ctx: LegContext) -> EngineAnswer:
    """Run the leg's approved operation on the registration's host with the bound
    parameters, until the leg's deadline: its rows as read, projected to the call's
    fields, up to the call's row bound and `live_result_max_bytes`, and within what the
    process may hold of results. A header that differs from the declared columns fails
    as `columns_mismatch`."""
    op = leg.operation
    if op is None:
        raise TypeError("a ClickHouse leg runs an operation")
    row = await registrations.leg_row(leg.registration)
    await _draw()
    started = time.monotonic()
    sent = statement_settings(row, ctx, ctx.deadline, "run", op=op.id)
    as_of = utc_now()
    window = asyncio.timeout_at(ctx.deadline)
    try:
        async with window, client_for(row, row.host) as client:
            async with stream_rows(
                client,
                statement_of(op),
                leg.params,
                sent=sent,
                headers=statement_headers(ctx),
            ) as stream:
                if checks.golden_result(op.columns, stream.header) is not None:
                    raise LegFailure(
                        "unavailable",
                        "upstream_error",
                        detail={"class": "columns_mismatch", "identifier": ""},
                    )
                builder = jsonrows.TableBuilder(
                    op.columns,
                    fields=leg.fields,
                    max_bytes=settings.live_result_max_bytes,
                    max_rows=leg.max_rows,
                    reserve=broker.reserve_result_bytes,
                    decode=decode_row([t for _, t in stream.header]),
                )
                stream.room = builder.room
                async for r in stream:
                    if not builder.add(r):
                        break
                if stream.overlong:
                    builder.stop("bytes")
    except TimeoutError:
        if window.expired():
            raise LegFailure("cut_off", "deadline") from None
        # A bound of the client's own, its start-up or a read that stalled: the target's.
        raise LegFailure(
            "unavailable", "upstream_error", detail={"class": "timeout", "identifier": ""}
        ) from None
    except LegFailure:
        raise
    except Exception as e:  # noqa: BLE001 — every driver failure becomes a fixed class, never its text
        raise _failure(e, op, row) from None
    stopped = builder.stopped
    if stopped == "budget" and builder.rows == 0:
        return EngineAnswer.skipped("budget")
    table = builder.build(exact=stopped is None)
    cut = stopped in ("bytes", "budget")
    return EngineAnswer(
        table=table,
        bytes=builder.bytes,
        stats=LegStats(
            elapsed_ms=int((time.monotonic() - started) * 1000),
            upstream_calls=1,
            remote_query_id=sent["query_id"],
        ),
        state="cut_off" if cut else "searched",
        reason="bytes" if cut else None,
        as_of=as_of,
    )
