"""Under the Postgres authority an org's search statements run under scan slots counted
across the cell in loom.org_scan_slots (server/core/scan_slots.py): a request's concurrent
statements share one claim, which lingers after its last statement and is then released by
token; an org past its own rows claims the cell's pool, a first claim past the pool answers
429 and a later one polls; each statement waits for one of its request's permits, carries
the slot's `max_threads` and ends inside the hold. Under the ClickHouse authority nothing
of it runs.

Postgres is an in-memory stand-in for the table that answers the module's four statements
as the table would; ClickHouse is a driver stand-in behind the real client."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import pg, scan_slots, tenant_slots
from server.core.errors import RateLimitedError
from server.core.pg import PostgresUnavailableError
from server.settings import settings

_SLEEP = asyncio.sleep


class _Table:
    """loom.org_scan_slots in memory: (org, slot) -> [holder, holder_org, held_until], with
    `held_until` on this process's monotonic clock, and each statement's kind as sent."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], list[Any]] = {}
        self.sent: list[str] = []
        self.released: list[tuple[str, int, int]] = []
        self.down = False

    def seed(self, org: str, base: int, pool: int) -> None:
        for key in [*((org, s) for s in range(base)), *(("", s) for s in range(pool))]:
            self.rows.setdefault(key, [0, "", float("-inf")])

    def hold(self, org: str, slot: int, holder: int = 999) -> None:
        self.rows[(org, slot)] = [holder, org, time.monotonic() + scan_slots.HOLD_S]

    def holder(self, org: str, slot: int) -> int:
        return int(self.rows[(org, slot)][0])

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if self.down:
            raise PostgresUnavailableError("Postgres did not answer")
        now = time.monotonic()
        if sql == scan_slots.CLAIM_SQL:
            self.sent.append("claim")
            org, base, pool, token = args
            for owner, size in ((org, base), ("", pool)):
                free = sorted(
                    s for (o, s), r in self.rows.items() if o == owner and s < size and r[2] < now
                )
                if free:
                    self.rows[(owner, free[0])] = [token, org, now + scan_slots.HOLD_S]
                    return [{"org": owner, "slot": free[0]}]
            return []
        if sql == scan_slots.SEED_SQL:
            self.sent.append("seed")
            before = len(self.rows)
            self.seed(*args)
            return [{"slot": 0}] * (len(self.rows) - before)
        if sql == scan_slots.RENEW_SQL:
            self.sent.append("renew")
            org, slot, token = args
            row = self.rows.get((org, slot))
            if row is None or row[0] != token:
                return []
            row[2] = now + scan_slots.HOLD_S
            return [{"slot": slot}]
        raise AssertionError(f"unexpected statement: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == scan_slots.RELEASE_SQL
        self.sent.append("release")
        org, slot, token = args
        self.released.append((org, slot, token))
        row = self.rows[(org, slot)]
        if row[0] == token:
            row[2] = float("-inf")
        return "UPDATE 1"


class _Result:
    column_names = ("n",)
    result_rows = [(1,)]
    summary: dict[str, Any] = {}


class _Driver:
    """ClickHouse stand-in: each query records its settings and how many ran at once, sets
    `reached` once `want` run at once, and waits for `gate` when one is set."""

    def __init__(self) -> None:
        self.settings: list[dict[str, Any]] = []
        self.running = 0
        self.most = 0
        self.gate: asyncio.Event | None = None
        self.want = 0
        self.reached = asyncio.Event()

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        self.settings.append(dict(settings or {}))
        self.running += 1
        self.most = max(self.most, self.running)
        if self.want and self.running >= self.want:
            self.reached.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
            return _Result()
        finally:
            self.running -= 1

    async def close(self) -> None:
        pass


@pytest.fixture
async def table(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Table]:
    from server.core import ch_schema_guard

    async def _nothing_pending(**_kw: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(ch_schema_guard, "pending_tables", _nothing_pending)
    ch_mod.describe_cache_clear()
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 2)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 0)
    monkeypatch.setattr(settings, "memory_search_slot_linger_ms", 25)
    monkeypatch.setattr(settings, "memory_search_slot_statements", 0)
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 0)
    fake = _Table()
    monkeypatch.setattr(pg, "fetch", fake.fetch)
    monkeypatch.setattr(pg, "fetchrow", fake.fetchrow)
    monkeypatch.setattr(pg, "execute", fake.execute)
    yield fake
    # Every claim the test left lingering is released into its own table (with the real
    # sleep: a test may stand in for asyncio's).
    await _SLEEP(0.06)
    for _ in range(5):
        await _SLEEP(0)


def _client() -> tuple[ch_mod.CHClient, _Driver]:
    driver = _Driver()
    client = ch_mod.CHClient()
    client._client = driver  # type: ignore[assignment]
    return client, driver


async def _released() -> None:
    """Let the release task a linger spawned run."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_concurrent_statements_share_one_claim_that_lingers_then_is_released(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_slot_linger_ms", 200)
    table.seed("acme", 2, 0)
    client, driver = _client()
    driver.gate, driver.want = asyncio.Event(), 2
    with scan_slots.counting("acme"):
        both = asyncio.gather(client.query_all("SELECT 1"), client.query_all("SELECT 2"))
        await driver.reached.wait()
        driver.gate.set()
        await both
        assert table.sent == ["claim"]
        token = table.holder("acme", 0)
        # Inside the linger the next statement takes the claim back: no statement is sent.
        await client.query_all("SELECT 3")
        assert table.sent == ["claim"]
        await asyncio.sleep(0.3)
        await _released()
    assert table.sent == ["claim", "release"]
    assert table.released == [("acme", 0, token)]
    # The release freed the row: the next request claims it again.
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 4")
    assert table.sent == ["claim", "release", "claim"]


async def test_a_released_claim_is_not_reused(table: _Table) -> None:
    table.seed("acme", 2, 0)
    client, _ = _client()
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 1")
        await asyncio.sleep(0.06)
        await _released()
        await client.query_all("SELECT 2")
    assert table.sent == ["claim", "release", "claim"]
    assert table.released[0][2] != table.holder("acme", 0)


async def test_an_empty_table_is_filled_by_the_first_claim(table: _Table) -> None:
    client, _ = _client()
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 1")
    assert table.sent == ["claim", "seed", "claim"]
    assert sorted(table.rows) == [("acme", 0), ("acme", 1)]


async def test_past_its_own_rows_an_org_claims_the_pool_and_then_answers_429(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 1)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 1)
    table.seed("acme", 1, 1)
    table.seed("quiet", 1, 1)
    table.hold("acme", 0)
    client, _ = _client()
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 1")
    assert table.rows[("", 0)][1] == "acme"  # the pool row names the org holding it
    assert scan_slots.pool_held() == 1
    await asyncio.sleep(0.06)
    await _released()
    assert scan_slots.pool_held() == 0
    table.hold("", 0)
    with scan_slots.counting("acme"), pytest.raises(RateLimitedError):
        await client.query_all("SELECT 2")
    # An org within its own rows is never refused because another holds the pool.
    with scan_slots.counting("quiet"):
        await client.query_all("SELECT 3")
    assert table.rows[("quiet", 0)][1] == "quiet"


async def test_an_admitted_requests_claim_polls_from_20_to_500_ms(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    table.seed("acme", 2, 0)
    table.hold("acme", 0)
    table.hold("acme", 1)
    waits: list[float] = []
    sleep = asyncio.sleep

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 7:
            table.rows[("acme", 1)][2] = float("-inf")  # another request released it
        await sleep(0)

    monkeypatch.setattr(scan_slots.asyncio, "sleep", _sleep)
    client, _ = _client()
    with tenant_slots.hold("acme"):
        tenant_slots.admit_vector_scans("acme")  # an assistant answer, admitted at its start
        with scan_slots.counting("acme"):
            await client.query_all("SELECT 1")
    assert waits == [0.02, 0.04, 0.08, 0.16, 0.32, 0.5, 0.5]
    assert table.rows[("acme", 1)][0] != 999


async def test_a_waiting_claim_answers_429_at_the_statement_bound(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_timeout_read_s", 0.1)
    table.seed("acme", 2, 0)
    table.hold("acme", 0)
    table.hold("acme", 1)
    client, driver = _client()
    with tenant_slots.hold("acme"):
        tenant_slots.admit_vector_scans("acme")
        with scan_slots.counting("acme"), pytest.raises(RateLimitedError):
            await client.query_all("SELECT 1")
    assert driver.settings == []


async def test_each_statement_takes_a_permit_and_carries_the_pin(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_slot_statements", 2)
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 2)
    table.seed("acme", 2, 0)
    client, driver = _client()
    driver.gate = asyncio.Event()
    with scan_slots.counting("acme"):
        three = asyncio.gather(*(client.query_all(f"SELECT {n}") for n in range(3)))
        for _ in range(20):
            await asyncio.sleep(0)
        assert driver.running == 2  # the third waits for a permit
        driver.gate.set()
        await three
    assert driver.most == 2
    assert [s["max_threads"] for s in driver.settings] == [2, 2, 2]
    assert table.sent == ["claim"]


async def test_with_the_defaults_no_statement_is_pinned_or_held_back(table: _Table) -> None:
    table.seed("acme", 2, 0)
    client, driver = _client()
    driver.gate, driver.want = asyncio.Event(), 3
    with scan_slots.counting("acme"):
        three = asyncio.gather(*(client.query_all(f"SELECT {n}") for n in range(3)))
        await driver.reached.wait()
        driver.gate.set()
        await three
    assert all("max_threads" not in s for s in driver.settings)
    assert all(s["max_execution_time"] == settings.ch_timeout_read_s for s in driver.settings)


async def test_the_clickhouse_authority_counts_nothing(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 2)
    monkeypatch.setattr(settings, "memory_search_slot_statements", 1)
    client, driver = _client()
    with scan_slots.counting("acme"):
        assert scan_slots.ACCOUNT.get() is None
        await asyncio.gather(client.query_all("SELECT 1"), client.query_all("SELECT 2"))
    assert table.sent == []
    assert all("max_threads" not in s for s in driver.settings)


async def test_a_renewal_that_finds_the_row_taken_ends_the_hold(table: _Table) -> None:
    table.seed("acme", 2, 0)
    client, _ = _client()
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 1")
        account = scan_slots.ACCOUNT.get()
        assert account is not None
        account.confirmed -= scan_slots.RENEW_AFTER_S  # the hold is 10 s old
        table.hold("acme", 0, holder=7)  # it lapsed, and another request took the row
        await client.query_all("SELECT 2")
        assert table.sent == ["claim", "renew", "claim"]
        assert account.row == ("acme", 1)
        account.confirmed -= scan_slots.RENEW_AFTER_S
        await client.query_all("SELECT 3")  # still its row: renewed, not claimed
    assert table.sent == ["claim", "renew", "claim", "renew"]


async def test_a_statement_ends_a_second_before_its_hold(table: _Table) -> None:
    table.seed("acme", 2, 0)
    client, driver = _client()
    with scan_slots.counting("acme"):
        await client.query_all("SELECT 1")
        account = scan_slots.ACCOUNT.get()
        assert account is not None
        account.confirmed -= 9.5  # 30.5 s of the hold are left
        await client.query_all("SELECT 2", settings={"max_execution_time": 60})
    first, second = (float(s["max_execution_time"]) for s in driver.settings)
    assert first == settings.ch_timeout_read_s
    assert second <= scan_slots.HOLD_S - 9.5 - scan_slots.END_MARGIN_S
    assert table.sent == ["claim"]


async def test_a_claim_postgres_does_not_answer_fails_every_waiting_statement(
    table: _Table,
) -> None:
    table.down = True
    client, driver = _client()
    with scan_slots.counting("acme"):
        results = await asyncio.gather(
            client.query_all("SELECT 1"), client.query_all("SELECT 2"), return_exceptions=True
        )
        assert scan_slots.ACCOUNT.get().running == 0  # type: ignore[union-attr]
    assert all(isinstance(r, PostgresUnavailableError) for r in results)
    assert driver.settings == []


async def test_shared_work_counts_on_no_request(table: _Table) -> None:
    client, _ = _client()
    with scan_slots.counting("acme"), ch_mod.shared_work():
        await client.query_all("SELECT 1")
    assert table.sent == []


async def test_the_per_process_share_refuses_nothing_under_postgres(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 1)
    monkeypatch.setattr(settings, "replica_count", 1)
    with tenant_slots.hold("acme"):
        with tenant_slots.vector_scan("acme"):
            pass
        assert not tenant_slots.admitted("acme")
    with tenant_slots.hold("acme"), tenant_slots.vector_scan("acme"):
        with tenant_slots.hold("acme"), tenant_slots.vector_scan("acme"):
            tenant_slots.check_vector_scan("acme")
    assert tenant_slots._VECTOR_SCANS == {}


async def test_every_search_counts_its_reads_on_the_org(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import knowledge_search, session_search
    from server.memory.app.search import handler

    seen: list[str] = []

    async def _note(*_args: Any, **_kw: Any) -> Any:
        account = scan_slots.ACCOUNT.get()
        seen.append(account.org if account is not None else "")
        raise LookupError

    monkeypatch.setattr(handler, "_memory_search", _note)
    monkeypatch.setattr(knowledge_search, "_knowledge_search", _note)
    monkeypatch.setattr(session_search, "session_reach", _note)
    with pytest.raises(LookupError):
        await handler.handle_memory_search(type("In", (), {"org": "acme"})())  # type: ignore[arg-type]
    with pytest.raises(LookupError):
        await knowledge_search.handle_knowledge_search(type("In", (), {"org": "beta"})())  # type: ignore[arg-type]
    query = type("Q", (), {"org": "gamma", "mode": "hybrid", "namespaces": []})()
    with pytest.raises(LookupError):
        await session_search.search(query)  # type: ignore[arg-type]
    assert seen == ["acme", "beta", "gamma"]
