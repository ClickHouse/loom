"""The Postgres engine: its runner, which runs one approved operation or one ad hoc
statement per call, its checklist, and its spec parser and golden check.

A call runs one statement through the extended protocol, whose Parse message the server
refuses when it holds more than one command, inside `BEGIN READ ONLY` on a pooled
connection to the address vetted for the registration's host. The transaction is rolled
back whatever the statement did, and the connection runs `DISCARD ALL` before its next
call, or is terminated, so no setting, prepared statement, temporary table, advisory lock
or listener a call leaves reaches another. The role is the boundary: the checklist
refuses a role that is not read-only by default, holds an attribute or a listed role
that bypasses privileges, can write, reads a table that is not registered, creates
objects, reaches other servers, or has no statement timeout or connection limit of its
own.

A pool is kept per (org, source id, generation, host) and process, at most `POOLS_MAX`,
the least recently used retired (`pinned_clients`). It connects to the address pinned
when it was built and is kept while the host still resolves to it, so a resolver that
rotates its answer moves no pool; a newer generation, or an address the host no longer
resolves to, retires the older pool, which closes once the calls on it end. A pool opens
connections as calls need them, up to the registration's `max_in_flight`, and closes one
idle for `IDLE_S`. The role's connection limit bounds what every process's pool holds
together: a call it refuses reads `skipped: budget`, which says nothing of the database's
health, and a check it refuses borrows an idle connection of this process's pool for the
same login, at an address the host still resolves to, which judges the role but not the
login.

The password is unsealed only to build a pool, which keeps it for its connections, or to
open a checklist connection, and no statement, parameter or server message is logged or
answered: a failure names its SQLSTATE's class.
"""

from __future__ import annotations

import asyncio
import functools
import hmac
import ipaddress
import logging
import re
import ssl
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import asyncpg
from asyncpg.pgproto import types as pgtypes

from server.clients import upstream_draw
from server.core.background import retrieve_task
from server.core.datetimes import utc_now
from server.core.secrets_at_rest import unseal
from server.live.app import broker, checklist, registrations
from server.live.app.checklist import CHECK_STATEMENT_S, Candidate
from server.live.app.pinned_clients import Held, PinnedClients
from server.live.app.registrations import Pinned
from server.live.domain import checks, jsonrows, outcomes, pgcheck, schema_text, spec
from server.live.domain.checks import CheckResult
from server.live.domain.model import (
    EngineAnswer,
    Estimate,
    JsonValue,
    Leg,
    LegContext,
    LegFailure,
    LegStats,
    Operation,
    SourceRow,
    Spec,
    estimate_ceiling,
)
from server.live.domain.spec import Bound, bind, statement_of
from server.live.store.sources import CREDENTIAL_PURPOSE
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the pools one process keeps, the least recently used retired
POOLS_MAX: Final = 64
# not a setting: how long a pooled connection stays open unused, in seconds
IDLE_S: Final = 60.0
# not a setting: how long a connection, or a retired pool once no call holds it, may take
# to close before it is terminated
CLOSE_GRACE_S: Final = 5.0
# not a setting: a protocol bound, alike on every deployment
CONNECT_S: Final = 10.0
# The rows one fetch of a call's cursor reads.
_PREFETCH: Final = 256
# What the server's activity view and logs name Loom's connections by.
APPLICATION_NAME: Final = "loom-live"
# The statement that returns a released connection to its session's start, once the
# call's transaction rolled back: it cannot run inside one.
_DISCARD: Final = "DISCARD ALL"
# SQLSTATEs by the class a failure answers.
_ACCESS_DENIED: Final = frozenset({"28P01", "28000", "42501", "25006"})
_UNKNOWN_IDENTIFIER: Final = frozenset({"42P01", "42703", "42883"})
_QUERY_CANCELED: Final = "57014"
_LIMIT_CLASSES: Final = frozenset({"53", "54"})
# The server's own failure, whatever the statement was: a session a shutdown, a crash or
# an operator ended (class 57 but the statement timeout), a system or I/O error (class 58)
# and a corrupted page or index. XX000 is not one: the server raises it for any error
# without a code of its own, which a statement's input can reach.
_SERVER_CLASSES: Final = frozenset({"57", "58"})
_CORRUPTED: Final = frozenset({"XX001", "XX002"})
# A quoted name in a server message, matched against the source's declared names only.
_QUOTED: Final = re.compile(r'"([^"\n]{1,256})"')
# The parameters that bind as another Python type than `spec.bind` gives.
_DURATION: Final = "duration"
# not a setting: what the checklist's statements and a golden statement may each run
_CHECK_TIMEOUT: Final = f"SET LOCAL statement_timeout = '{CHECK_STATEMENT_S}s'"
_VERSION_SQL: Final = (
    "SELECT current_setting('server_version') AS v, current_setting('server_version_num')::int AS n"
)


# ---- connections


class _PinnedName(ssl.SSLContext):
    """A client context that checks and sends the registration's host name while the
    socket goes to the address vetted for it: the driver passes the address it connects
    to as the server's name."""

    server_name: str

    def wrap_bio(  # type: ignore[override]
        self,
        incoming: ssl.MemoryBIO,
        outgoing: ssl.MemoryBIO,
        server_side: bool = False,
        server_hostname: str | None = None,
        session: ssl.SSLSession | None = None,
    ) -> ssl.SSLObject:
        return super().wrap_bio(
            incoming,
            outgoing,
            server_side=server_side,
            server_hostname=self.server_name,
            session=session,
        )


def _tls(host: str) -> _PinnedName:
    """TLS 1.2 or later to `host`, its certificate checked against the system's roots
    and its name."""
    ctx = _PinnedName(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_default_certs()
    ctx.server_name = host
    return ctx


def _connect_args(
    target: Candidate | SourceRow, host: str, address: str, password: str
) -> dict[str, Any]:
    """What every connection to `target` opens with, for a pool or one checklist
    connection: the vetted `address` of `host`, the host's name for TLS, and settings the
    session starts with. Standard strings, as the guard reads text, whatever the role's
    or database's default."""
    return {
        "host": address,
        "port": target.port,
        "user": target.login,
        "password": password,
        "database": target.database,
        "ssl": _tls(host) if target.secure else False,
        # A released connection runs DISCARD ALL, which drops every prepared statement.
        "statement_cache_size": 0,
        "server_settings": {
            "application_name": APPLICATION_NAME,
            "standard_conforming_strings": "on",
        },
    }


async def _discard(con: asyncpg.Connection) -> None:
    """On release, after the driver's own rollback: settings, prepared statements,
    cursors, temporary tables, advisory locks and listeners back to the session's start.
    A failure terminates the connection."""
    await con.execute(_DISCARD)


@dataclass(frozen=True, slots=True)
class _Pool:
    pool: asyncpg.Pool
    # Whom its connections log in as (`_login_of`), and the password: a check refused at
    # the role's connection limit borrows a connection only of a pool that logs in as it
    # would.
    login: tuple[Any, ...]
    password: str = field(repr=False)


def _login_of(target: Candidate | SourceRow) -> tuple[Any, ...]:
    """Where, and as whom, a connection to `target` logs in."""
    return (target.org, target.database, *checklist.target(target))


class _Pools(PinnedClients[_Pool]):
    """One pool per (org, source id, generation, host), at most `POOLS_MAX`, kept while
    the host still resolves to its address (`PinnedClients`)."""

    close_task = "live.postgres.close"

    def __init__(self, max_pools: int = POOLS_MAX) -> None:
        super().__init__(max_pools)

    async def open(self, row: SourceRow, pinned: Pinned) -> _Pool:
        password = unseal(CREDENTIAL_PURPOSE, row.credential_enc)
        if not password:
            raise LegFailure("unavailable", "registration_refused", breaker=False)
        pool = await asyncpg.create_pool(
            **_connect_args(row, pinned.host, pinned.address, password),
            min_size=0,
            max_size=row.limits.max_in_flight,
            max_inactive_connection_lifetime=IDLE_S,
            reset=_discard,
            timeout=CONNECT_S,
        )
        return _Pool(pool, _login_of(row), password)

    async def close(self, client: _Pool) -> None:
        try:
            await asyncio.wait_for(client.pool.close(), CLOSE_GRACE_S)
        except Exception as e:  # noqa: BLE001 — a pool that does not close in time is terminated all the same
            log.debug("live postgres pool close: %s", type(e).__name__)
            client.pool.terminate()

    def lend(
        self, target: Candidate | SourceRow, password: str, pinned: Pinned
    ) -> Held[_Pool] | None:
        """A pool of this process with an idle connection that logs in as `target` does,
        with `password`, at an address `pinned` admits, as a call's pool is kept at, the
        most recently used first, with one more user; None when no pool does."""
        login = _login_of(target)

        def fits(held: Held[_Pool]) -> bool:
            return (
                pinned.admits(held.address)
                and held.client.login == login
                and held.client.pool.get_idle_size() > 0
                and hmac.compare_digest(held.client.password.encode(), password.encode())
            )

        return self.take(fits)


_POOLS = _Pools()


@asynccontextmanager
async def _pool(row: SourceRow, pinned: Pinned) -> AsyncIterator[asyncpg.Pool]:
    """The pool of `row` at an address `pinned` admits, held for the block: a pool
    retired meanwhile closes after it."""
    held = await _POOLS.get(row, pinned)
    try:
        yield held.client.pool
    finally:
        _POOLS.release(held)


def _plain_off_loopback(row: SourceRow, pinned: Pinned) -> bool:
    """Whether a connection to `pinned` would go in plain text to an address that is not
    loopback, which the TLS item refuses: the host may resolve elsewhere than it did when
    the checklist ran."""
    return not row.secure and not ipaddress.ip_address(pinned.address).is_loopback


async def _pinned(row: SourceRow) -> Pinned:
    """The registration's host vetted again; a refusal, or a plain connection to an
    address that is not loopback, refuses the leg."""
    pinned = await registrations.pin(row)
    if pinned.refusal or _plain_off_loopback(row, pinned):
        raise LegFailure("unavailable", "registration_refused", breaker=False)
    return pinned


# ---- values and failures


def _range(value: asyncpg.Range) -> str:
    """A range in Postgres's own text form, its bounds as a reply writes them."""
    if value.isempty:
        return "empty"
    bounds = []
    for bound in (value.lower, value.upper):
        shown = jsonrows.normalise(bound)
        bounds.append("" if shown is None else str(shown))
    opens = "[" if value.lower_inc else "("
    closes = "]" if value.upper_inc else ")"
    return f"{opens}{bounds[0]},{bounds[1]}{closes}"


def pg_value(value: Any) -> Any:
    """`value` as the driver decoded it, in a form `jsonrows.normalise` writes: a record
    as the list of its values, a range in its text form, a bit string as its bits and a
    path or polygon as its points. Points, boxes, circles, lines and segments are tuples
    and arrays lists, read as they are."""
    if isinstance(value, asyncpg.Record):
        return [pg_value(v) for v in value.values()]
    if isinstance(value, list):
        return [pg_value(v) for v in value]
    if isinstance(value, asyncpg.Range):
        return _range(value)
    if isinstance(value, pgtypes.BitString):
        return value.as_string()
    if isinstance(value, pgtypes.Path):
        return [list(p) for p in value.points]
    return value


def _decode(raw: Sequence[Any]) -> tuple[JsonValue, ...]:
    return tuple(jsonrows.normalise(pg_value(v)) for v in raw)


def args_of(op: Operation, values: Mapping[str, Any]) -> list[Any]:
    """The bound values of `op`'s parameters in declared order, `$1` first, a duration as
    a `timedelta`."""
    out: list[Any] = []
    for p in op.params:
        value = values.get(p.name)
        if p.type == _DURATION and value is not None:
            value = timedelta(seconds=value)
        out.append(value)
    return out


def error_class(exc: BaseException) -> outcomes.UpstreamClass:
    """The class of a server error, by its SQLSTATE alone."""
    state = str(getattr(exc, "sqlstate", "") or "")
    if state in _ACCESS_DENIED:
        return "access_denied"
    if state in _UNKNOWN_IDENTIFIER:
        return "unknown_identifier"
    if state == _QUERY_CANCELED:
        return "timeout"
    if state[:2] in _LIMIT_CLASSES:
        return "limit"
    return "other"


def _unsent(exc: BaseException) -> bool:
    """Whether `exc` is the driver's refusal of a parameter value it could not encode:
    nothing was sent, so no server set its severity. A data exception the server raised
    (a division by zero, a failed cast) has one."""
    return isinstance(exc, asyncpg.DataError) and getattr(exc, "severity", None) is None


def _server_failed(state: str) -> bool:
    """Whether SQLSTATE `state` is the server's own failure (`_SERVER_CLASSES`,
    `_CORRUPTED`), as a dropped connection is, rather than the statement's."""
    return (state[:2] in _SERVER_CLASSES and state != _QUERY_CANCELED) or state in _CORRUPTED


def _identifier(exc: BaseException, row: SourceRow, op: Operation | None) -> str:
    """The first name the error reports that the source declares, else ""; the message is
    read for that match only."""
    names = schema_text.declared_names(row.objects_json, op)
    found = [getattr(exc, "column_name", None), getattr(exc, "table_name", None)]
    found += _QUOTED.findall(str(getattr(exc, "message", "") or ""))
    return next((n for n in found if n and n in names), "")


def _failure(e: BaseException, row: SourceRow, op: Operation | None) -> LegFailure:
    """The leg's failure for what its call raised: the role's connection limit is a skip
    on the budget, a dropped connection, a closing pool or the server's own failure
    (`_server_failed`) runs once more, a connection that did not open in time is a
    `timeout`, and anything else is an `upstream_error` of its class.

    Any other error the server answered with a SQLSTATE is the statement's own. An ad hoc
    statement's, its end at the role's statement timeout included, frees the breaker's
    probe: a reader's statements never open the breaker that the source's named
    operations share. Any leg's but the statement timeout's is `answered`: a search leg
    reads it as the search's own (`search_ops`), as it reads a ClickHouse error with a
    code. A dropped connection, the server's own failure, a connection that did not open,
    and the broker's cut at the deadline, which no cancel confirms, still count."""
    if isinstance(e, LegFailure):
        return e
    if isinstance(e, asyncpg.TooManyConnectionsError):
        return LegFailure("skipped", "budget", breaker=False)
    if isinstance(e, TimeoutError):
        return LegFailure(
            "unavailable", "upstream_error", detail={"class": "timeout", "identifier": ""}
        )
    if _unsent(e):
        # A value the driver could not send: nothing ran, so the database is not judged.
        detail = {"class": "other", "identifier": ""}
        return LegFailure("unavailable", "upstream_error", detail=detail, breaker=False)
    state = getattr(e, "sqlstate", None) or ""
    if _server_failed(state) or isinstance(
        e, OSError | asyncpg.PostgresConnectionError | asyncpg.InterfaceError
    ):
        return LegFailure("unavailable", "upstream_error", transient=True)
    log.debug("live postgres statement failed: sqlstate %s", state)
    return LegFailure(
        "unavailable",
        "upstream_error",
        detail={"class": error_class(e), "identifier": _identifier(e, row, op)},
        breaker=False if op is None and state else None,
        answered=bool(state) and state != _QUERY_CANCELED,
    )


# ---- the runner


@dataclass(frozen=True, slots=True)
class _Read:
    builder: jsonrows.TableBuilder
    as_of: datetime


async def _read(row: SourceRow, pinned: Pinned, leg: Leg, sql: str, args: Sequence[Any]) -> _Read:
    """The rows of `sql` on a connection of the pool of `row` at `pinned`, in a read-only
    transaction that is rolled back, up to the call's row bound and
    `live_result_max_bytes`, and within what the process may hold of results. An
    operation's statement must answer its declared columns (`columns_mismatch` else); an
    ad hoc one answers its own, each name distinct."""
    op = leg.operation
    async with _pool(row, pinned) as pool, pool.acquire() as con:
        tr = con.transaction(readonly=True)
        await tr.start()
        try:
            stmt = await con.prepare(sql)
            header = [(a.name, a.type.name) for a in stmt.get_attributes()]
            if op is not None and checks.golden_result(op.columns, header) is not None:
                raise LegFailure(
                    "unavailable",
                    "upstream_error",
                    detail={"class": "columns_mismatch", "identifier": ""},
                )
            builder = jsonrows.TableBuilder(
                op.columns if op is not None else jsonrows.distinct_names(header),
                fields=leg.fields,
                max_bytes=settings.live_result_max_bytes,
                max_rows=leg.max_rows,
                reserve=broker.reserve_result_bytes,
                decode=_decode,
            )
            as_of = utc_now()
            async for record in stmt.cursor(*args, prefetch=_PREFETCH):
                if not builder.add(record):
                    break
        finally:
            await _rollback(tr)
    return _Read(builder, as_of)


async def _rollback(tr: Any) -> None:
    """The call's transaction rolled back, which also reverts a SET it ran. A failure
    leaves the rollback to the pool's release, which terminates a connection it cannot
    reset."""
    try:
        await tr.rollback()
    except Exception as e:  # noqa: BLE001 — the release resets or terminates the connection whatever this raised
        log.debug("live postgres rollback failed: %s", type(e).__name__)


async def run(leg: Leg, ctx: LegContext) -> EngineAnswer:
    """Run the leg's approved operation with its parameters in declared order, or its ad
    hoc statement. A call for its estimate alone answers `Estimate.unestimated` before
    anything is drawn or sent, as every answer carries it. One draw from the leg's budget
    precedes the pool and its connection. A Postgres leg has no cancel window, so the
    broker cuts it at its deadline, a wait for a connection included: the call is left to
    its own task, which holds the pool, the driver cancels the statement and the pool
    resets or terminates its connection, and the leg answers at once."""
    row = await registrations.leg_row(leg.registration)
    op = leg.operation
    shown = Estimate.unestimated(estimate_ceiling(op, row.limits))
    if leg.estimate_only:
        return EngineAnswer.estimated(shown, upstream_calls=0)
    if op is not None:
        sql, args = statement_of(op), args_of(op, leg.params)
    else:
        # A leg with no operation carries the ad hoc statement the guard lexed.
        assert leg.lexed is not None
        sql, args = leg.lexed.statement, []
    pinned = await _pinned(row)
    try:
        await upstream_draw.draw("default")
    except upstream_draw.BudgetDenied as e:
        raise LegFailure("rate_limited", None, retry_after_s=e.retry_after_s, breaker=False) from e
    started = time.monotonic()
    call = asyncio.ensure_future(_read(row, pinned, leg, sql, args))
    try:
        read = await asyncio.shield(call)
    except asyncio.CancelledError:
        call.cancel()
        call.add_done_callback(retrieve_task)
        raise
    except Exception as e:  # noqa: BLE001 — every driver failure becomes a fixed class, never its text
        raise _failure(e, row, op) from None
    stats = LegStats(elapsed_ms=int((time.monotonic() - started) * 1000), upstream_calls=1)
    return read.builder.answer(stats=stats, as_of=read.as_of, estimate=shown)


# ---- the checklist


def _login_refusal(e: BaseException) -> str:
    if isinstance(e, asyncpg.InvalidAuthorizationSpecificationError):
        return checks.LOGIN_REFUSED
    if isinstance(e, ssl.SSLCertVerificationError):
        return checks.CERTIFICATE_INVALID
    if isinstance(e, OSError | TimeoutError):
        return checks.LOGIN_UNREACHABLE
    return checks.LOGIN_FAILED


async def _connect(
    target: Candidate | SourceRow, host: str, address: str, password: str
) -> asyncpg.Connection | str:
    """One connection to `target` for a check, or the login's refusal in fixed words:
    the driver's text can name the login and the address. Raises `ConnectionsInUse` when
    every connection the role may hold is taken, as by Loom's own pools under load: the
    check cannot run now, which says nothing of the login."""
    try:
        return await asyncpg.connect(
            **_connect_args(target, host, address, password), timeout=CONNECT_S
        )
    except asyncpg.TooManyConnectionsError:
        raise checklist.ConnectionsInUse() from None
    except (asyncpg.PostgresError, OSError, TimeoutError) as e:
        log.info("live postgres login failed: %s", type(e).__name__)
        return _login_refusal(e)
    except Exception as e:  # noqa: BLE001 — the driver's text can hold the login; its type is logged
        log.warning("live postgres login failed: %s", type(e).__name__)
        return checks.LOGIN_FAILED


async def _close(con: asyncpg.Connection) -> None:
    try:
        await con.close(timeout=CLOSE_GRACE_S)
    except Exception as e:  # noqa: BLE001 — a connection that does not close is terminated all the same
        log.debug("live postgres close: %s", type(e).__name__)
        con.terminate()


async def _borrow(
    stack: AsyncExitStack, target: Candidate | SourceRow, password: str, pinned: Pinned
) -> asyncpg.Connection:
    """An idle connection, at an address `pinned` admits, of a pool this process holds for
    `target`'s login and `password` (`_Pools.lend`), given back to the pool, which resets
    it, when `stack` closes. Raises `ConnectionsInUse` when no pool has one."""
    held = _POOLS.lend(target, password, pinned)
    if held is None:
        raise checklist.ConnectionsInUse()
    stack.callback(_POOLS.release, held)
    # An idle connection is taken as it is, with no new login.
    con = await held.client.pool.acquire()
    stack.push_async_callback(held.client.pool.release, con)
    return con


@asynccontextmanager
async def _session(
    target: Candidate | SourceRow, pinned: Pinned, password: str
) -> AsyncIterator[tuple[asyncpg.Connection | str, bool]]:
    """A connection for a check to `pinned`'s address, closed or given back to its pool
    after the block, or the login's refusal in fixed words (`_connect`), and whether the
    connection is borrowed. A login the role's connection limit refused borrows an idle
    connection of this process's pool for the same login, at an address the host still
    resolves to, instead (`_borrow`): Loom's own pools are what fill that limit. Such a
    connection reads the catalog, the role's stored settings among it, as a new login
    would, but proves nothing of a new login: the role may since have lost the right to
    log in, or its password may have changed. Raises `ConnectionsInUse` when there is
    none."""
    async with AsyncExitStack() as stack:
        borrowed = False
        try:
            con = await _connect(target, pinned.host, pinned.address, password)
        except checklist.ConnectionsInUse:
            con, borrowed = await _borrow(stack, target, password, pinned), True
        else:
            if not isinstance(con, str):
                stack.push_async_callback(_close, con)
        yield con, borrowed


async def _rows(con: asyncpg.Connection, sql: str, *args: Any) -> list[dict[str, Any]] | None:
    """`sql`'s rows in a savepoint of their own, so a statement that fails leaves the next
    to run; None when it failed, its SQLSTATE logged."""
    try:
        async with con.transaction():
            return [dict(r) for r in await con.fetch(sql, *args)]
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
        log.info(
            "live postgres check statement failed: %s", getattr(e, "sqlstate", type(e).__name__)
        )
        return None


def _first(rows: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    return rows[0] if rows else None


async def _catalog(con: asyncpg.Connection, objects: list[str]) -> tuple[pgcheck.Catalog, str]:
    """What items 4 to 13 judge, read on the login's connection in one read-only
    transaction that rolls back, under the checklist's statement bound, and the server's
    version."""
    tr = con.transaction(readonly=True)
    await tr.start()
    try:
        await _rows(con, _CHECK_TIMEOUT)
        version = _first(await _rows(con, _VERSION_SQL))
        number = int(version["n"]) if version else 0
        catalog = pgcheck.Catalog(
            settings=await _rows(con, pgcheck.SETTINGS_SQL, list(pgcheck.SETTINGS)),
            role=_first(await _rows(con, pgcheck.ROLE_SQL)),
            listed=await _rows(con, pgcheck.listed_roles_sql(number), list(pgcheck.LISTED_ROLES)),
            writes=await _rows(con, pgcheck.write_privileges_sql(number)),
            outside=await _rows(con, pgcheck.SELECT_OUTSIDE_SQL, objects),
            creates=await _rows(con, pgcheck.SCHEMA_CREATE_SQL),
            hosts=await _rows(con, pgcheck.OTHER_HOSTS_SQL, list(pgcheck.OTHER_HOST_FUNCTIONS)),
            tables=await _rows(con, pgcheck.OBJECTS_SQL, objects),
            columns=await _rows(con, pgcheck.COLUMNS_SQL, objects),
        )
    finally:
        await _rollback(tr)
    return catalog, str(version["v"]) if version else ""


async def check(
    c: Candidate, password: str, *, principal: str
) -> tuple[list[CheckResult], str, str]:
    """The Postgres checklist before the golden check, items 1 to 13: (results, the
    server's version, the objects' description as JSON). Items 3 to 13 share one
    connection (`_session`). A borrowed connection judges items 4 to 13 and answers the
    login (3) as not judged (`checks.LOGIN_UNJUDGED`): no new login ran. A login refused
    at the role's connection limit, with no idle connection of this process's pool to
    borrow, or a borrowed connection that fails, raises `ConnectionsInUse`: nothing was
    judged.
    `principal` is unused: Postgres counts a role's statements, never a principal's."""
    results, pinned = await checklist.reach(c)
    if pinned is None:
        return results, "", "[]"
    async with _session(c, pinned, password) as (con, borrowed):
        if isinstance(con, str):
            return [*results, checks.result("login", False, detail=con)], "", "[]"
        try:
            catalog, version = await _catalog(con, list(c.objects))
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
            log.info("live postgres checklist failed: %s", type(e).__name__)
            if borrowed:
                raise checklist.ConnectionsInUse() from None
            return [*results, checks.result("login", False, detail=checks.LOGIN_FAILED)], "", "[]"
    found, described = pgcheck.judge(
        catalog, login=c.login, objects=c.objects, max_execution_s=c.limits.max_execution_s
    )
    login = (
        checks.result("login", False, detail=checks.LOGIN_UNJUDGED)
        if borrowed
        else checks.result("login", True)
    )
    return [*results, login, *found], version, described


# ---- the spec and its golden check

parse_spec = functools.partial(spec.parse_spec, rules=spec.POSTGRES)


async def _golden(con: asyncpg.Connection, op: Operation, row: SourceRow) -> tuple[str, str] | None:
    """(code, subject) of one operation that fails the golden check, None when it passes:
    its statement prepared once, its header compared with the declared columns, then run
    with its golden parameters to its first row, in a savepoint of its own."""
    bound = bind(op, op.golden_params, utc_now(), limits=row.limits)
    if not isinstance(bound, Bound):
        return "golden_params_invalid", ""
    try:
        async with con.transaction():
            stmt = await con.prepare(statement_of(op))
            header = [(a.name, a.type.name) for a in stmt.get_attributes()]
            if checks.golden_result(op.columns, header) is not None:
                return "columns_mismatch", checks.column_difference(op.columns, header)
            async for _ in stmt.cursor(*args_of(op, bound.values), prefetch=1):
                break
    except asyncpg.PostgresError as e:
        if _unsent(e):
            return "golden_params_invalid", ""
        log.info("live postgres golden check: operation %s failed: sqlstate %s", op.id, e.sqlstate)
        return error_class(e), ""
    return None


async def check_spec(
    row: SourceRow, proposed: Spec, *, deadline: float, principal: str
) -> CheckResult:
    """The golden check of `proposed` on the stored registration `row`: each operation in
    id order on one connection to the pinned host, in a read-only transaction that rolls
    back, each statement bounded by `CHECK_STATEMENT_S`, until `deadline` (monotonic). It
    draws no budget and holds no result bytes. A failure names the first operation that
    failed and its fixed code; a deadline met once the connection is open reads `timeout`,
    naming the operation it cut, or the first when none had started. A connection that
    cannot be made fails the item of its cause instead: the host (1), TLS (2) for a plain
    connection to an address that is not loopback, or the login (3). A login refused at
    the role's connection limit, with no idle connection of this process's pool to
    borrow (`_session`), raises `ConnectionsInUse`. `principal` is unused."""
    pinned = await registrations.pin(row)
    if pinned.refusal:
        return checks.result("host", False, detail=pinned.refusal)
    if _plain_off_loopback(row, pinned):
        return checks.result("tls", False)
    password = unseal(CREDENTIAL_PURPOSE, row.credential_enc)
    if not password:
        return checks.result("login", False, detail=checks.CREDENTIAL_UNOPENED)
    ops = sorted(proposed.operations.values(), key=lambda o: o.id)
    # The operation running; before any runs, the first, which is not reached yet.
    current = ops[0].id if ops else ""
    failed: tuple[str, str] | None = None
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                session = _session(row, pinned, password)
                con, _ = await stack.enter_async_context(session)
        except TimeoutError:
            return checks.result("login", False, detail=checks.LOGIN_UNREACHABLE)
        if isinstance(con, str):
            return checks.result("login", False, detail=con)
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                tr = con.transaction(readonly=True)
                await tr.start()
                try:
                    await con.execute(_CHECK_TIMEOUT)
                    for op in ops:
                        current = op.id
                        if (failed := await _golden(con, op, row)) is not None:
                            break
                finally:
                    await _rollback(tr)
        except TimeoutError:
            failed = ("timeout", "")
        except Exception as e:  # noqa: BLE001 — the check fails by the error's class; the driver's text can name the target
            log.info("live postgres golden check failed: %s", type(e).__name__)
            failed = (error_class(e), "")
    if failed is not None:
        code, subject = failed
        return checks.result(
            "golden", False, engine="postgres", detail=code, operation=current, subject=subject
        )
    return checks.result("golden", True, engine="postgres")
