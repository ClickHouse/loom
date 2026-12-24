"""The Postgres golden check proves each operation on one connection, in a read-only
transaction that rolls back: each statement prepared once, its header compared with the
declared columns, then run with its golden parameters. It runs no leg, so it draws no
budget and holds no result bytes. A plain connection to an address that is not loopback
is refused before any login, a deadline met once the login succeeded fails the golden
item, and a login refused at the role's connection limit runs on an idle connection of
this process's pool for the login at an address the host still resolves to, or, with
none, runs no check at all."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

import asyncpg
import pytest

from server.clients import upstream_draw
from server.live.app import broker, checklist, registrations
from server.live.app.engines import postgres
from server.live.app.registrations import Pinned
from server.live.domain import checks
from server.live.domain.model import SourceRow, Spec
from tests.fixtures.live.postgres import (
    FakeConnection,
    IdlePool,
    Script,
    hold_idle,
    pg_operation,
    pg_source_row,
    postgres_registration,
)

ROW = pg_source_row(postgres_registration())
_REAL_CONNECT = postgres._connect
# The pin itself, which the `con` fixture replaces with one that admits every address.
_REAL_PIN = registrations.pin


def _spec(*ops: Any) -> Spec:
    return Spec(
        digest="d1", namespace="team", source_name="orders", operations={o.id: o for o in ops}
    )


@pytest.fixture
def con(monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    held = FakeConnection(Script(rows=[(1, "a")]))

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(row.host, "203.0.113.9", "")

    async def connect(target: SourceRow, host: str, address: str, password: str) -> Any:
        assert (host, address, password) == ("pg.example.com", "203.0.113.9", "secret")
        return held

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a golden check runs no leg")

    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(postgres, "unseal", lambda purpose, sealed: "secret")
    monkeypatch.setattr(postgres, "_connect", connect)
    monkeypatch.setattr(upstream_draw, "draw", refuse)
    monkeypatch.setattr(broker, "reserve_result_bytes", refuse)
    return held


async def _check(spec: Spec) -> checks.CheckResult:
    return await postgres.check_spec(ROW, spec, deadline=time.monotonic() + 5, principal="p-alice")


async def test_each_operation_is_prepared_once_and_the_transaction_rolls_back(
    con: FakeConnection,
) -> None:
    result = await _check(_spec(pg_operation("b"), pg_operation("a")))
    assert (result.code, result.ok, result.item) == ("golden", True, 14)
    prepared = [c for c in con.calls if c[0] == "prepare"]
    assert len(prepared) == 2
    assert con.calls[:3] == [
        ("transaction", {"readonly": True}),
        ("begin",),
        ("execute", "SET LOCAL statement_timeout = '10s'"),
    ]
    assert ("cursor", (1,), 1) in con.calls
    assert con.calls[-2:] == [("rollback",), ("close",)]


async def test_a_type_other_than_declared_fails_with_the_operation(con: FakeConnection) -> None:
    con.script = Script(header=(("id", "int4"), ("note", "text")))
    drifted = pg_operation("b", columns=(("id", "int4"), ("note", "varchar")))
    result = await _check(_spec(pg_operation("a"), drifted))
    assert (result.ok, result.detail, result.operation, result.item) == (
        False,
        "columns_mismatch",
        "b",
        14,
    )
    assert result.subject == "column note: the target reports text, the spec declares varchar"
    assert checks.items_of([result])[0]["sentence"] == (
        "Operation b did not return its declared columns with its golden parameters "
        "(columns_mismatch)."
    )


async def test_golden_parameters_that_do_not_bind_fail_before_any_statement(
    con: FakeConnection,
) -> None:
    op = pg_operation()
    bad = type(op)(**{**{f: getattr(op, f) for f in op.__dataclass_fields__}, "golden_params": {}})
    result = await _check(_spec(bad))
    assert (result.ok, result.detail, result.operation) == (False, "golden_params_invalid", "by_id")
    assert not any(c[0] == "prepare" for c in con.calls)


async def test_a_refused_pin_fails_the_host_and_connects_nowhere(
    monkeypatch: pytest.MonkeyPatch, con: FakeConnection
) -> None:
    async def refused(row: Any, host: str | None = None) -> Pinned:
        return Pinned(row.host, "", "the host resolves to a private address")

    monkeypatch.setattr(registrations, "pin", refused)
    result = await _check(_spec(pg_operation()))
    assert (result.code, result.ok, result.item) == ("host", False, 1)
    assert con.calls == []


async def test_a_plain_connection_to_an_address_off_loopback_fails_tls_and_connects_nowhere(
    monkeypatch: pytest.MonkeyPatch, con: FakeConnection
) -> None:
    """The host resolved to loopback when the checklist ran, and elsewhere now: the login
    and its password are never sent in plain text."""

    async def vet(org: str, host: str) -> tuple[str, tuple[str, ...]]:
        return "", ("203.0.113.9",)

    monkeypatch.setattr(registrations, "vet", vet)
    monkeypatch.setattr(registrations, "pin", _REAL_PIN)
    plain = replace(ROW, secure=False)
    result = await postgres.check_spec(
        plain, _spec(pg_operation()), deadline=time.monotonic() + 5, principal="p-alice"
    )
    assert (result.code, result.ok, result.item) == ("tls", False, 2)
    assert con.calls == []


async def test_a_deadline_met_after_the_login_fails_the_golden_item(
    monkeypatch: pytest.MonkeyPatch, con: FakeConnection
) -> None:
    async def hang(sql: str, *args: Any) -> str:
        await asyncio.Event().wait()
        return ""

    monkeypatch.setattr(con, "execute", hang)
    result = await postgres.check_spec(
        ROW,
        _spec(pg_operation("b"), pg_operation("a")),
        deadline=time.monotonic() + 0.2,
        principal="p-alice",
    )
    # Cut before any operation started: the first, not reached, is named.
    assert (result.code, result.ok, result.detail, result.operation) == (
        "golden",
        False,
        "timeout",
        "a",
    )
    assert con.calls[-2:] == [("rollback",), ("close",)]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        # The driver could not encode a golden parameter: nothing reached the server.
        (asyncpg.DataError("invalid input for query argument $1"), "golden_params_invalid"),
        # The server's own data exception: the statement failed, not its parameters.
        (asyncpg.PostgresError.new({"C": "22012", "M": "division by zero", "S": "ERROR"}), "other"),
    ],
)
async def test_a_data_exception_is_told_apart_from_a_value_the_driver_refused(
    con: FakeConnection, error: BaseException, code: str
) -> None:
    con.script = Script(error=error, raise_at="cursor")
    result = await _check(_spec(pg_operation()))
    assert (result.ok, result.detail, result.operation) == (False, code, "by_id")


async def test_a_login_refused_at_the_connection_limit_runs_no_check(
    monkeypatch: pytest.MonkeyPatch, con: FakeConnection
) -> None:
    async def busy(**_: Any) -> Any:
        raise asyncpg.TooManyConnectionsError("too many connections for role")

    monkeypatch.setattr(postgres, "_connect", _REAL_CONNECT)
    monkeypatch.setattr(asyncpg, "connect", busy)
    with pytest.raises(checklist.ConnectionsInUse) as e:
        await _check(_spec(pg_operation()))
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("connections_in_use", 10)
    assert con.calls == []


async def test_a_login_at_the_connection_limit_runs_on_an_idle_pooled_connection(
    monkeypatch: pytest.MonkeyPatch, con: FakeConnection
) -> None:
    """Loom's own pools hold every connection the role may: the check runs on an idle one
    of the pool this process holds for the login, and gives it back, reset, unclosed."""

    async def busy(**_: Any) -> Any:
        raise asyncpg.TooManyConnectionsError("too many connections for role")

    monkeypatch.setattr(postgres, "_connect", _REAL_CONNECT)
    monkeypatch.setattr(asyncpg, "connect", busy)
    pool = IdlePool(con)
    await hold_idle(monkeypatch, ROW, pool)
    result = await _check(_spec(pg_operation()))
    assert (result.code, result.ok) == ("golden", True)
    assert ("cursor", (1,), 1) in con.calls and con.calls[-1] == ("rollback",)
    assert pool.lent == ["acquire", "release"]
    # Another password is another login: its check does not borrow.
    monkeypatch.setattr(postgres, "unseal", lambda purpose, sealed: "another")
    with pytest.raises(checklist.ConnectionsInUse):
        await _check(_spec(pg_operation()))
    assert pool.lent == ["acquire", "release"]
    # A pool built at an address the host no longer resolves to is another server's.
    monkeypatch.setattr(postgres, "unseal", lambda purpose, sealed: "secret")
    elsewhere = IdlePool(con)
    await hold_idle(monkeypatch, ROW, elsewhere, address="203.0.113.10")
    with pytest.raises(checklist.ConnectionsInUse):
        await _check(_spec(pg_operation()))
    assert elsewhere.lent == []

    # A resolver that rotates its answer still holds the pool's address, as for a call.
    async def rotated(row: Any, host: str | None = None) -> Pinned:
        return Pinned(row.host, "203.0.113.9", "", ("203.0.113.9", "203.0.113.10"))

    monkeypatch.setattr(registrations, "pin", rotated)
    result = await _check(_spec(pg_operation()))
    assert (result.code, result.ok) == ("golden", True)
    assert elsewhere.lent == ["acquire", "release"]
