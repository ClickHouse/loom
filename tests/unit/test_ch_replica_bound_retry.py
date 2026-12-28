"""CHClient retries a replica-bound server error (code 10) on a fresh connection,
`ch_replica_bound_retries` times; other database errors are not retried."""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.core import ch_errors


def _client() -> Any:
    c = ch_mod.CHClient.__new__(ch_mod.CHClient)
    c._client = None
    c.reconnects = 0

    async def _reconnect(seen: int | None = None) -> None:  # Generation arg
        c.reconnects += 1

    c._reconnect = _reconnect  # type: ignore[method-assign]
    return c


async def test_code_10_is_retried_once_after_reconnect() -> None:
    c = _client()
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DatabaseError(
                "Received ClickHouse exception, code: 10, server response: Code: 10. DB::Exception: Not found column org: in block ..."
            )
        return "ok"

    assert await c._with_retry("query_all", fn) == "ok"
    assert calls["n"] == 2 and c.reconnects == 1


async def test_code_10_on_every_connection_is_raised_after_three() -> None:
    c = _client()

    async def fn() -> str:
        raise DatabaseError("Code: 10. DB::Exception: Not found column org")

    with pytest.raises(DatabaseError):
        await c._with_retry("query_all", fn)
    assert c.reconnects == 2


async def test_the_retry_count_is_its_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_replica_bound_retries", 4)
    c = _client()

    async def fn() -> str:
        raise DatabaseError("Code: 10. DB::Exception: Not found column org")

    with pytest.raises(DatabaseError):
        await c._with_retry("query_all", fn)
    assert c.reconnects == 4


async def test_other_database_errors_are_not_retried() -> None:
    c = _client()
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        raise DatabaseError("Code: 43. DB::Exception: A value of illegal type was provided")

    with pytest.raises(DatabaseError):
        await c._with_retry("query_all", fn)
    assert calls["n"] == 1 and c.reconnects == 0


def test_predicate_matches_only_listed_codes() -> None:
    assert ch_errors.is_replica_bound_error(DatabaseError("x Code: 10. y"))
    assert not ch_errors.is_replica_bound_error(DatabaseError("x Code: 100. y"))
    assert not ch_errors.is_replica_bound_error(RuntimeError("Code: 10."))


@pytest.mark.asyncio
async def test_code_10_twice_then_ok_is_served_on_the_third_connection() -> None:
    """Cloud's balancer can hand the reconnect the same replica
    tries up to three connections before giving up."""
    c = _client()
    calls = {"n": 0}

    async def fn():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise DatabaseError("Code: 10. DB::Exception: Not found column org")
        return "ok"

    assert await c._with_retry("query_all", fn) == "ok"
    assert calls["n"] == 3 and c.reconnects == 2


@pytest.mark.parametrize("code", [242, 999])
def test_read_only_and_keeper_session_errors_are_replica_bound(code: int) -> None:
    """A replica that lost its Keeper session answers 242 or
    999; the others still serve, so reconnect and retry."""

    assert ch_errors.is_replica_bound_error(
        DatabaseError(
            f"Received ClickHouse exception, code: {code}, server response: Code: {code}. x"
        )
    )


@pytest.mark.parametrize(
    "msg",
    [
        "Code: 999. DB::Exception: Coordination error: Node exists. (KEEPER_EXCEPTION)",
        "Code: 999. DB::Exception: Coordination error: Bad version. (KEEPER_EXCEPTION)",
        "Code: 999. DB::Exception: Coordination::Exception: Transaction failed (No node): "
        "Op #0, path: /keeper_map_tables/loom/oauth_signin_state/data/BXQ6bm4x. (KEEPER_EXCEPTION)",
    ],
)
def test_a_strict_keepermap_answer_is_not_retried(msg: str) -> None:
    assert not ch_errors.is_replica_bound_error(DatabaseError(msg))


def test_a_missing_node_elsewhere_is_still_retried() -> None:
    msg = (
        "Code: 999. DB::Exception: Coordination::Exception: Transaction failed (No node): "
        "Op #0, path: /clickhouse/tables/01/loom/memory/replicas/r1. (KEEPER_EXCEPTION)"
    )
    assert ch_errors.is_replica_bound_error(DatabaseError(msg))


async def test_the_retry_line_quotes_the_error_through_error_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The log line gives ClickHouse's words, not the driver's prefix, with each
    `BY '<password>'` after an IDENTIFIED cut out: a CREATE USER or ALTER USER can fail on
    a replica that lost its Keeper session."""
    import logging

    from tests.unit.ch_fake import server_error

    c = _client()
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise server_error("Session expired: ALTER USER `u` IDENTIFIED BY 'Aa1-pw'", 999)
        return "ok"

    caplog.set_level(logging.WARNING, logger="server.core.ch")
    assert await c._with_retry("execute", fn) == "ok"
    (line,) = [r.getMessage() for r in caplog.records if "replica-bound" in r.getMessage()]
    assert "(Code: 999. DB::Exception: Session expired: ALTER USER" in line
    assert "Aa1-" not in caplog.text
