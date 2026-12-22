"""The Postgres golden check proves each operation on one connection, in a read-only
transaction that rolls back: each statement prepared once, its header compared with the
declared columns, then run with its golden parameters. It runs no leg, so it draws no
budget and holds no result bytes."""

from __future__ import annotations

import time
from typing import Any

import pytest

from server.clients import upstream_draw
from server.live.app import broker, registrations
from server.live.app.engines import postgres
from server.live.app.registrations import Pinned
from server.live.domain import checks
from server.live.domain.model import SourceRow, Spec
from tests.fixtures.live.postgres import (
    FakeConnection,
    Script,
    pg_operation,
    pg_source_row,
    postgres_registration,
)

ROW = pg_source_row(postgres_registration())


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
