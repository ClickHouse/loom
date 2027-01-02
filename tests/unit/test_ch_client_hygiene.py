"""ClickHouse client hygiene and backpressure.

Every statement carries its class deadline; an INSERT is retried after a
dropped socket only under a per-batch deduplication token; a reconnect is a
generation change that no task can trigger twice and that never closes a
client under a statement still running on it, and a disconnect cut while a
client's close waits, or whose close fails, leaves no client open; the pool
has a slot gate that fails fast with 503 OVERLOADED and reports its waiters,
and best-effort work never waits for a slot.
"""

from __future__ import annotations

import asyncio
import gc
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import use_form_encoding
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

import server.core.ch as ch_mod
from server.core import ch_errors, ch_writes, rmt_carry, tenant_pool
from server.core.errors import BackendTimeoutError, BackendUnavailableError, OverloadedError
from server.core.tenant_pool import TenantPool
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time

_NET = "Network Error: Server disconnected"


class _Result:
    column_names = ("name", "type")
    result_rows = [("a", "Int64"), ("b", "String")]


class _FakeAsync:
    """One driver client. `plan` maps a statement prefix to a list of behaviours consumed
    per call: an exception instance (raised), a float (seconds to hang), an asyncio.Event
    (hang until it is set), or None (succeed)."""

    def __init__(self, gen: int = 0, plan: dict[str, list[Any]] | None = None) -> None:
        self.gen = gen
        self.plan = plan or {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.closed = self.forced = False

    async def _act(self, kind: str, key: str, settings: dict[str, Any] | None) -> None:
        self.calls.append((kind, key, dict(settings or {})))
        for prefix, steps in self.plan.items():
            if key.startswith(prefix) and steps:
                step = steps.pop(0)
                if isinstance(step, BaseException):
                    raise step
                if isinstance(step, asyncio.Event):
                    await step.wait()
                if isinstance(step, (int, float)) and step > 0:
                    await asyncio.sleep(float(step))
                return

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        await self._act("query", sql, settings)
        if sql == ch_mod.TOTAL_REPLICAS:
            return SimpleNamespace(column_names=("n",), result_rows=[(2,)])
        return _Result()

    async def command(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        await self._act("command", sql, settings)

    async def insert(
        self,
        table: str,
        data: Any,
        column_names: Any = None,
        column_type_names: Any = None,
        settings: Any = None,
    ) -> None:
        await self._act("insert", table, settings)

    async def raw_query(self, sql: str, parameters: Any = None, settings: Any = None) -> bytes:
        await self._act("raw_query", sql, settings)
        return b"body"

    async def raw_stream(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        await self._act("raw_stream", sql, settings)
        return _Stream()

    async def close(self) -> None:
        self.closed = True

    def _force_close(self) -> None:
        self.closed = self.forced = True


class _Stream:
    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None


def _client(monkeypatch: pytest.MonkeyPatch, fake: _FakeAsync, **over: Any) -> Any:
    for k, v in over.items():
        monkeypatch.setattr(settings, k, v)
    c = ch_mod.CHClient()
    c._client = fake
    c.fakes = [fake]

    async def _connect() -> None:
        nf = _FakeAsync(gen=len(c.fakes))
        c.fakes.append(nf)
        c._client = nf

    monkeypatch.setattr(c, "connect", _connect)
    return c


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    ch_mod.describe_cache_clear()
    yield
    ch_mod.describe_cache_clear()


# ---------------------------------------------------------------- classes


def test_statement_classes_follow_the_leading_keyword() -> None:
    assert ch_mod.statement_class("SELECT 1") == "read"
    assert ch_mod.statement_class("  -- note\n WITH a AS (SELECT 1) SELECT * FROM a") == "read"
    assert ch_mod.statement_class("DESCRIBE TABLE loom.memory") == "read"
    assert ch_mod.statement_class("INSERT INTO loom.t (a) VALUES (1)") == "write"
    assert ch_mod.statement_class("/* lw */ UPDATE loom.t SET a = 1 WHERE b = 2") == "write"
    assert ch_mod.statement_class("ALTER TABLE loom.t UPDATE a = 1 WHERE 1") == "ddl"
    assert ch_mod.statement_class("DELETE FROM loom.t WHERE 1") == "ddl"
    assert ch_mod.statement_class("OPTIMIZE TABLE loom.t FINAL") == "ddl"
    assert ch_mod.statement_class("CREATE TABLE IF NOT EXISTS x (a Int8) ENGINE = Memory") == "ddl"
    assert ch_mod.statement_class("SYSTEM FLUSH LOGS") == "ddl"


def test_class_deadlines_come_from_settings_and_a_scope_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    assert (
        ch_mod.class_timeout_s("read"),
        ch_mod.class_timeout_s("write"),
        ch_mod.class_timeout_s("ddl"),
    ) == (30.0, 60.0, 300.0)
    with ch_mod.statement_timeout(1800):
        assert ch_mod.class_timeout_s("read") == 1800.0
    assert ch_mod.class_timeout_s("read") == 30.0
    monkeypatch.setattr(settings, "ch_timeout_read_s", 0.0)
    assert ch_mod.class_timeout_s("read") == 0.0
    assert "max_execution_time" not in ch_mod.statement_settings("SELECT 1")


@pytest.mark.parametrize(
    ("read_s", "ceiling_s", "deadline_s"),
    [
        (30.0, 30.0, 30.0),
        (10.0, 30.0, 10.0),
        (30.0, 10.0, 10.0),
        (0.0, 30.0, 30.0),
        (30.0, 0.0, 30.0),
        (0.0, 0.0, 0.0),
    ],
)
def test_a_caller_shaped_reads_deadline_is_the_smaller_bound_that_is_set(
    monkeypatch: pytest.MonkeyPatch, read_s: float, ceiling_s: float, deadline_s: float
) -> None:
    """One attempt of a caller-shaped read ends at the smaller of the read class's
    deadline and the caller-shaped ceiling, a 0 setting bounding nothing, and 0 where
    neither is set. A `statement_timeout` scope stands in for the read class's."""
    monkeypatch.setattr(settings, "ch_timeout_read_s", read_s)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", ceiling_s)
    assert ch_mod.caller_shaped_read_deadline_s() == deadline_s
    with ch_mod.statement_timeout(5):
        assert ch_mod.caller_shaped_read_deadline_s() == 5.0


async def test_every_statement_sends_its_class_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAsync()
    c = _client(
        monkeypatch, fake, ch_timeout_read_s=30.0, ch_timeout_write_s=60.0, ch_timeout_ddl_s=300.0
    )
    await c.query_all("SELECT 1")
    await c.execute("ALTER TABLE loom.t UPDATE a = 1 WHERE 1")
    await c.insert("loom.t", [{"a": 1, "b": "x"}])
    by_kind = {k: s for k, _key, s in fake.calls if k != "query" or "DESCRIBE" not in _key}
    assert by_kind["query"]["max_execution_time"] == 30
    assert by_kind["command"]["max_execution_time"] == 300
    assert by_kind["insert"]["max_execution_time"] == 60
    describe = [s for k, key, s in fake.calls if key.startswith("DESCRIBE")]
    assert describe and describe[0]["max_execution_time"] == 30
    # A caller's own bound is kept.
    assert (
        ch_mod.statement_settings("SELECT 1", {"max_execution_time": 5})["max_execution_time"] == 5
    )


async def test_read_checks_are_scoped_separately_from_write_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _FakeAsync())
    checks: list[str] = []
    with (
        ch_mod.checked_attempts(lambda: checks.append("write")),
        ch_mod.checked_read_attempts(lambda: checks.append("outer")),
    ):
        await client.execute("ALTER TABLE loom.t UPDATE a = 1 WHERE 1")
        with ch_mod.checked_read_attempts(lambda: checks.append("inner")):
            await client.query_all("SELECT 1")
        with ch_mod.shared_work():
            await client.query_all("SELECT 2")
        await asyncio.create_task(client.query_all("SELECT 3"), context=ch_mod.shared_context())
        await client.query_one("SELECT 4")
    await client.query_all("SELECT 5")
    assert checks == ["write", "outer", "inner", "outer"]


async def test_the_driver_read_timeout_is_the_largest_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _fake_get_async_client(**kw: Any) -> Any:
        captured.update(kw)

        class _C:
            async def close(self) -> None: ...

        return _C()

    monkeypatch.setattr(ch_mod.clickhouse_connect, "get_async_client", _fake_get_async_client)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 300
    # A bound off (0) counts as the driver's own default, never 1 s.
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0.0)
    await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 300
    with ch_mod.statement_timeout(5):
        await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 300
    # A read bound above the ddl one is not cut short by the backstop.
    monkeypatch.setattr(settings, "ch_timeout_read_s", 600.0)
    await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 600
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 120.0)
    await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 120
    # A client rebuilt inside a short scope still serves every later caller.
    with ch_mod.statement_timeout(5):
        await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 120
    with ch_mod.statement_timeout(600):
        await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 600
    with ch_mod.statement_timeout(450.7):  # never below the statement's own deadline
        await ch_mod.CHClient().connect()
    assert captured["send_receive_timeout"] == 451


# ------------------------------------------------------------- retries


def test_transient_network_predicate_sees_the_driver_wrapper() -> None:
    assert ch_errors.is_transient_network_error(OperationalError(_NET))
    assert ch_errors.is_transient_network_error(ConnectionResetError("peer"))
    assert not ch_errors.is_transient_network_error(DatabaseError("Code: 60. Table missing"))
    assert not ch_errors.is_transient_network_error(OperationalError("Code: 241. Memory limit"))
    assert not ch_errors.is_transient_network_error(TimeoutError())  # loom's own deadline


async def test_insert_retries_a_dropped_socket_under_one_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"loom.t": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)
    rows = [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
    await c.insert("loom.t", rows)
    first = [s for k, _t, s in fake.calls if k == "insert"]
    second = [s for k, _t, s in c.fakes[1].calls if k == "insert"]
    assert len(first) == 1 and len(second) == 1 and len(c.fakes) == 2
    assert first[0]["insert_deduplication_token"] == second[0]["insert_deduplication_token"]
    assert first[0]["insert_deduplicate"] == 1 and second[0]["insert_deduplicate"] == 1
    # A second batch of identical content is a different batch.
    await c.insert("loom.t", rows)
    third = [s for k, _t, s in c.fakes[1].calls if k == "insert"]
    assert third[1]["insert_deduplication_token"] != third[0]["insert_deduplication_token"]


async def test_exhausted_read_reconnect_is_an_actionable_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)

    async def _failed_reconnect(_seen: int) -> None:
        raise OperationalError(_NET)

    monkeypatch.setattr(c, "_reconnect", _failed_reconnect)
    with pytest.raises(BackendUnavailableError) as exc:
        await c.query_all("SELECT 1")
    assert exc.value.status_code == 503
    assert exc.value.code == "BACKEND_UNAVAILABLE"
    assert exc.value.extra["outcome_unknown"] is False


async def test_a_callers_token_names_every_attempt_of_the_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token naming the row's identity, not the batch, lands two writers of one
    row once; a retry still sends it unchanged."""
    fake = _FakeAsync(plan={"loom.t": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)
    await c.insert("loom.t", [{"a": 1}], settings={"insert_deduplication_token": "turn:1"})
    await c.insert("loom.t", [{"a": 2}], settings={"insert_deduplication_token": "turn:1"})
    sent = [s for f in c.fakes for k, _t, s in f.calls if k == "insert"]
    assert [s["insert_deduplication_token"] for s in sent] == ["turn:1"] * 3
    assert all(s["insert_deduplicate"] == 1 for s in sent)


async def test_async_batches_deduplicate_through_the_async_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    await c.insert(
        "loom.t", [{"a": 1, "b": "x"}], settings={"async_insert": 1, "wait_for_async_insert": 0}
    )
    s = [s for k, _t, s in fake.calls if k == "insert"][0]
    assert s["async_insert"] == 1 and s["async_insert_deduplicate"] == 1
    assert s["insert_deduplication_token"] and "insert_deduplicate" not in s


def test_a_token_the_caller_set_is_kept() -> None:
    # A replay names its batch itself, so a second attempt is dropped as a repeat.
    out = ch_writes.dedup_settings("nonce", {"insert_deduplication_token": "replay:t"})
    assert out["insert_deduplication_token"] == "replay:t" and out["insert_deduplicate"] == 1


def test_each_insert_draws_a_token_of_its_own() -> None:
    """Two inserts never share a token, so two of equal content both land; every attempt at
    one resends the token it drew (`test_insert_retries_a_dropped_socket_under_one_token`)."""
    first = ch_writes.insert_dedup_token()
    assert first != ch_writes.insert_dedup_token() and len(first) == 32


class _Unread:
    """A value the insert's token must not read."""

    def __repr__(self) -> str:
        raise AssertionError("the token read a value")


async def test_an_inserts_token_reads_none_of_its_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the token reads a row's values: each insert draws a token of its own,
    which already names it, and reading every cell of a large batch on the event loop cost
    a write about as much CPU as the driver's serialization of its rows."""
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    await c.insert("loom.t", [{"a": 1, "b": _Unread()}, {"a": 2, "b": _Unread()}])
    [sent] = [s for k, _t, s in fake.calls if k == "insert"]
    assert len(sent["insert_deduplication_token"]) == 32


async def test_each_part_of_a_carried_batch_takes_a_token_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the two inserts a carried batch is sent as, its rows with a stored
    version and those without, share their caller's token: ClickHouse would drop the
    second, of as many rows, as a retry of the first. Without a caller's token, each part
    draws its own (`test_insert_retries_a_dropped_socket_under_one_token`)."""
    sent: list[tuple[int, Any]] = []

    async def no_guard(*_a: Any, **_k: Any) -> None:
        return None

    async def batch(_self: Any, _table: str, rows: Any, settings: Any, *_a: Any) -> None:
        sent.append((len(rows), (settings or {}).get("insert_deduplication_token")))

    async def two_parts(_ch: Any, _table: str, rows: Any) -> Any:
        return [rows[:1], rows[1:]]

    monkeypatch.setattr(ch_mod, "guard_pending_schema", no_guard)
    monkeypatch.setattr(ch_mod.CHClient, "_insert_batch", batch)
    monkeypatch.setattr(rmt_carry, "carries", lambda table: table == "loom.t")
    monkeypatch.setattr(rmt_carry, "carry_unknown_columns", two_parts)
    rows = [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
    await ch_mod.CHClient().insert("loom.t", rows, settings={"insert_deduplication_token": "t"})
    assert sent == [(1, "t:0"), (1, "t:1")]


async def test_a_big_inserts_value_lists_leave_the_loop_free_between_slices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An insert's rows are checked and turned into value lists a slice at a time, and the
    other tasks run between two slices."""
    rows = [{"a": i, "b": str(i)} for i in range(2 * ch_mod._ROWS_A_TURN + 1)]
    ticks, seen = 0, []
    convert = ch_mod._insert_data

    def counted(some: Any, columns: Any, types: Any) -> list[tuple[Any, ...]]:
        seen.append((len(some), ticks))
        return convert(some, columns, types)

    async def tick() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    monkeypatch.setattr(ch_mod, "_insert_data", counted)
    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    data = await ch_mod._value_lists("loom.t", rows, ["a", "b"], ["Int64", "String"])
    ticker.cancel()
    with suppress(asyncio.CancelledError):
        await ticker
    assert data == [(r["a"], r["b"]) for r in rows]
    assert [n for n, _ in seen] == [ch_mod._ROWS_A_TURN, ch_mod._ROWS_A_TURN, 1]
    assert seen[0][1] < seen[1][1] < seen[2][1]


@pytest.mark.parametrize(
    ("columns", "types"),
    [(["a", "b", "t"], ["Int64", "String", "DateTime"]), (["a"], ["Int64"]), (["a", "t"], None)],
)
def test_an_inserts_value_rows_drop_out_of_the_collectors_walk(
    columns: list[str], types: list[str] | None
) -> None:
    """Fails when an insert's rows go to the driver as lists: the collector tracks a list for
    good, so every full collection walked each row of every large insert in flight, and while
    eight content batches sent their rows those walks were the loop's longest holds. A tuple
    of plain values is dropped from the collector's lists at its first pass."""
    rows = [{"a": i, "b": str(i), "t": datetime(2026, 1, 1)} for i in range(3)]
    data = ch_mod._insert_data(rows, columns, types)
    assert [len(values) for values in data] == [len(columns)] * 3
    assert [values[0] for values in data] == [0, 1, 2]
    gc.collect()
    assert [gc.is_tracked(values) for values in data] == [False] * 3


async def test_an_insert_row_of_other_keys_is_named_and_no_insert_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    rows: list[dict[str, Any]] = [{"a": i, "b": "x"} for i in range(ch_mod._ROWS_A_TURN + 2)]
    rows[-1] = {"a": 1, "c": "x"}
    late = ch_mod._ROWS_A_TURN + 1
    with pytest.raises(ValueError, match=rf"row {late} keys differ .* \['b'\], extra \['c'\]"):
        await c.insert("loom.t", rows)
    assert not [k for k, *_ in fake.calls if k == "insert"]


async def test_execute_insert_gets_a_token_and_a_mutation_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    await c.execute("INSERT INTO loom.t (a) SELECT 1")
    await c.execute("ALTER TABLE loom.t UPDATE a = 1 WHERE 1")
    ins, alt = (s for k, _t, s in fake.calls if k == "command")
    assert ins["insert_deduplicate"] == 1 and ins["insert_deduplication_token"]
    assert "insert_deduplication_token" not in alt


async def test_an_insert_sent_without_dedup_gets_no_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an `INSERT … SELECT` whose retry selects again what is left carries a
    token: ClickHouse names each block of it by its index, so a retry after a cut
    attempt would drop its first blocks as the attempt's, whatever they hold."""
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    bounds = {"min_insert_block_size_rows": 10}
    await c.execute("INSERT INTO loom.t (a) SELECT 1", settings=bounds, dedup=False)
    [sent] = (s for k, _t, s in fake.calls if k == "command")
    assert "insert_deduplication_token" not in sent and "insert_deduplicate" not in sent
    assert sent["min_insert_block_size_rows"] == 10


async def test_an_on_cluster_statement_fails_without_rows_and_is_read_whole_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an ON CLUSTER statement that names no output mode takes the server's
    'throw': the status rows of the replicas that finished go out first and the error of one
    that did not comes mid-body, which the client takes for a dropped connection and sends
    the statement again."""
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    for sql in (
        "SYSTEM FLUSH LOGS ON CLUSTER 'c' part_log",
        "KILL QUERY on cluster 'c' WHERE query_id = '1' SYNC",
        "SYSTEM SYNC REPLICA ON\nCLUSTER c db.t LIGHTWEIGHT",
    ):
        await c.execute(sql)
    await c.execute("SYSTEM FLUSH LOGS part_log")
    await c.execute("INSERT INTO loom.t (a) SELECT 1")
    sent = [s for k, _t, s in fake.calls if k == "command"]
    for cluster in sent[:3]:
        assert cluster["distributed_ddl_output_mode"] == "none"
        assert cluster["wait_end_of_query"] == 1
    for alone in sent[3:]:
        assert "distributed_ddl_output_mode" not in alone and "wait_end_of_query" not in alone


async def test_a_named_output_mode_is_kept_and_read_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller's own output mode is replaced, or when a mode that sends status
    rows is not read whole: its error would then come mid-body after the rows."""
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    mode = {"distributed_ddl_output_mode": "null_status_on_timeout_only_active"}
    await c.execute("SYSTEM FLUSH LOGS ON CLUSTER 'c' part_log", settings=mode)
    [sent] = (s for k, _t, s in fake.calls if k == "command")
    assert sent["distributed_ddl_output_mode"] == "null_status_on_timeout_only_active"
    assert sent["wait_end_of_query"] == 1


async def test_execute_answers_the_rows_its_summary_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an `INSERT … SELECT` caller cannot read what the statement wrote: the
    summary's `written_rows`, and 0 for an answer without one or with form parameters."""
    from types import SimpleNamespace

    fake = _FakeAsync()
    answers = iter([SimpleNamespace(summary={"written_rows": "12"}), None])

    async def command(sql: str, parameters: Any = None, settings: Any = None) -> Any:
        await fake._act("command", sql, settings)
        return next(answers)

    monkeypatch.setattr(fake, "command", command)
    c = _client(monkeypatch, fake)
    assert await c.execute("INSERT INTO loom.t (a) SELECT 1") == 12
    assert await c.execute("INSERT INTO loom.t (a) SELECT 1") == 0
    alter = "ALTER TABLE loom.t UPDATE a = {a:String} WHERE 1"
    assert await c.execute(alter, {"a": "x"}, form_params=True) == 0


async def test_form_params_send_long_parameters_in_the_body_under_the_class_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a statement asking for form parameters goes through `command`, which
    keeps every parameter in the URL, loses its class deadline, or when the driver stops
    moving parameters past 4 KiB into the body."""
    fake = _FakeAsync()
    c = _client(monkeypatch, fake, ch_timeout_ddl_s=300.0)
    alter = "ALTER TABLE loom.t UPDATE a = {a:String} WHERE 1"
    await c.execute(alter, {"a": "x"}, form_params=True)
    [(kind, sql, sent)] = fake.calls
    assert (kind, sql, sent["max_execution_time"]) == ("raw_query", alter, 300)
    # What `raw_query` asks before it moves the parameters into form fields.
    assert not use_form_encoding(alter, {"param_a": "x" * 1024})
    assert use_form_encoding(alter, {"param_a": "x" * 5 * 1024})


async def test_a_raw_insert_and_a_read_retry_a_dropped_socket_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"INSERT": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)
    await c.execute("INSERT INTO loom.t (a) SELECT 1")
    assert len(c.fakes) == 2
    first = [s for k, _t, s in fake.calls if k == "command"]
    second = [s for k, _t, s in c.fakes[1].calls if k == "command"]
    assert first[0]["insert_deduplication_token"] == second[0]["insert_deduplication_token"]
    # A read on the same failure is retried once on a fresh connection.
    c.fakes[1].plan = {"SELECT": [OperationalError(_NET)]}
    assert await c.query_all("SELECT 1") == [
        {"name": "a", "type": "Int64"},
        {"name": "b", "type": "String"},
    ]
    assert len(c.fakes) == 3


# ------------------------------------------------------------ deadlines


async def test_a_hung_statement_is_cut_at_the_class_deadline_and_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT": [5.0]})
    c = _client(monkeypatch, fake, ch_timeout_read_s=0.05, ch_pool_maxsize=4, ch_pool_wait_ms=500)
    before = ch_mod.pool_reading()["timeouts_total"]
    t0 = time.perf_counter()
    with pytest.raises(BackendTimeoutError) as ei:
        await c.query_all("SELECT sleep(5)")
    assert time.perf_counter() - t0 < 1.0
    assert ei.value.status_code == 504 and ei.value.code == "BACKEND_TIMEOUT"
    assert ei.value.to_detail()["statement_class"] == "read"
    assert len([1 for k, _t, _s in fake.calls if k == "query"]) == 1 and len(c.fakes) == 1
    r = ch_mod.pool_reading()
    assert r["in_use"] == 0 and r["timeouts_total"] == before + 1


async def _cut_once(sent: Any, run: Any) -> TimeoutError:
    """`run()` under a bound that ends once `sent()` holds: the TimeoutError it raises.
    When `sent()` never holds the bound ends all the same and the wait's failure is
    raised."""
    with pytest.raises(TimeoutError) as cut:
        async with asyncio.timeout(None) as bound:

            async def _cut() -> None:
                try:
                    await _until(sent)
                finally:
                    bound.reschedule(asyncio.get_running_loop().time())

            cutter = asyncio.create_task(_cut())
            await run()
    await cutter
    return cut.value


@pytest.mark.parametrize(
    ("statement", "may_run"),
    [
        ("INSERT INTO loom.t (a) SELECT 1", True),
        ("DELETE FROM loom.t WHERE a = 1", True),
        ("SELECT 1", False),
    ],
)
async def test_a_bound_that_cuts_a_sent_write_statement_knows_it_may_run(
    monkeypatch: pytest.MonkeyPatch, statement: str, may_run: bool
) -> None:
    """The server runs what it was sent whoever stopped waiting for the answer: a bound
    that cuts a write or DDL statement in flight reads that, and a read leaves nothing."""
    fake = _FakeAsync(plan={statement: [asyncio.Event()]})
    c = _client(monkeypatch, fake)
    send = c.execute if may_run else c.query_all
    cut = await _cut_once(lambda: fake.calls, lambda: send(statement))
    assert ch_mod.timeout_cut_a_write(cut) is may_run


async def test_a_bound_that_cuts_a_sent_insert_knows_it_may_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"loom.t": [asyncio.Event()]})
    c = _client(monkeypatch, fake)
    cut = await _cut_once(
        lambda: [k for k, _key, _s in fake.calls if k == "insert"],
        lambda: c.insert("loom.t", [{"a": 1}]),
    )
    assert ch_mod.timeout_cut_a_write(cut) is True


async def test_a_bound_that_cuts_a_write_still_waiting_for_a_slot_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that never reached the driver cannot land."""
    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=60_000)
    holder = asyncio.create_task(c.query_all("SELECT slow"))
    await _until(lambda: fake.calls)
    cut = await _cut_once(
        lambda: ch_mod.pool_reading()["waiters"],
        lambda: c.execute("INSERT INTO loom.t (a) SELECT 1"),
    )
    assert ch_mod.timeout_cut_a_write(cut) is False
    assert [k for k, _key, _s in fake.calls] == ["query"]
    held.set()
    await holder


@pytest.mark.parametrize(
    "failed",
    [
        OperationalError(_NET),
        DatabaseError("Code: 242. DB::Exception: Table is in readonly mode. (TABLE_IS_READ_ONLY)"),
    ],
    ids=["dropped", "replica-bound"],
)
async def test_a_bound_that_cuts_the_reconnect_after_a_failed_write_knows_it_may_run(
    monkeypatch: pytest.MonkeyPatch, failed: Exception
) -> None:
    """A write whose socket dropped may have reached the server before the drop, and the
    cut cannot tell a replica's refusal from a write it ran."""
    fake = _FakeAsync(plan={"INSERT": [failed]})
    c = _client(monkeypatch, fake)
    reconnecting = asyncio.Event()

    async def _never_connects() -> None:
        reconnecting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(c, "connect", _never_connects)
    cut = await _cut_once(reconnecting.is_set, lambda: c.execute("INSERT INTO loom.t (a) SELECT 1"))
    assert ch_mod.timeout_cut_a_write(cut) is True


async def test_a_bound_that_cuts_a_quorum_insert_between_its_two_sends_knows_it_may_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quorum insert whose status is unknown may be in force while the client reads the
    active replicas for its second send."""
    unknown = "Code: 319. DB::Exception: Unknown quorum status. (UNKNOWN_STATUS_OF_INSERT)"
    fake = _FakeAsync(
        plan={"loom.t": [DatabaseError(unknown)], ch_mod._ACTIVE_REPLICAS: [asyncio.Event()]}
    )
    c = _client(monkeypatch, fake)

    async def _insert() -> None:
        with ch_mod.quorum_writes():
            await c.insert("loom.t", [{"a": 1}])

    cut = await _cut_once(
        lambda: [k for _, k, _s in fake.calls if k == ch_mod._ACTIVE_REPLICAS], _insert
    )
    assert ch_mod.timeout_cut_a_write(cut) is True
    assert [k for k, _key, _s in fake.calls].count("insert") == 1


async def test_a_bound_that_cuts_an_insert_at_its_re_describe_knows_it_may_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An insert into a table whose rows are projected onto its live columns is sent again
    with the columns read anew: the insert that failed may be in force while the client
    reads them. The client does not tell a refusal from a lost answer there, so the cut
    is marked after either."""
    unknown = "Code: 319. DB::Exception: Unknown status of insert. (UNKNOWN_STATUS_OF_INSERT)"
    fake = _FakeAsync(plan={"loom.t": [DatabaseError(unknown)], "DESCRIBE": [asyncio.Event()]})
    c = _client(monkeypatch, fake)
    monkeypatch.setattr(ch_mod, "PROJECTED_TABLES", frozenset({"loom.t"}))
    # The columns are known, so the first send reads none.
    monkeypatch.setitem(ch_mod._COLUMN_TYPES, "loom.t", {"a": "Int64"})
    cut = await _cut_once(
        lambda: [k for _, k, _s in fake.calls if k.startswith("DESCRIBE")],
        lambda: c.insert("loom.t", [{"a": 1}]),
    )
    assert ch_mod.timeout_cut_a_write(cut) is True
    assert [k for k, _key, _s in fake.calls].count("insert") == 1


# ------------------------------------------------------------ slot gate


async def test_slot_gate_fails_fast_with_503_and_counts_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT slow": [0.4, 0.4]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=60, ch_timeout_read_s=30.0)
    holder = asyncio.create_task(c.query_all("SELECT slow 1"))
    await asyncio.sleep(0.02)
    assert ch_mod.pool_reading()["in_use"] == 1
    seen_waiters: list[int] = []

    async def _watch() -> None:
        for _ in range(10):
            await asyncio.sleep(0.005)
            seen_waiters.append(ch_mod.pool_reading()["waiters"])

    watcher = asyncio.create_task(_watch())
    t0 = time.perf_counter()
    with pytest.raises(OverloadedError) as ei:
        await c.query_all("SELECT 2")
    waited = time.perf_counter() - t0
    await watcher
    assert 0.05 <= waited < 0.5
    assert ei.value.status_code == 503 and ei.value.code == "OVERLOADED"
    assert ei.value.to_detail()["retry_after_s"] == 1
    assert max(seen_waiters) == 1
    await holder
    r = ch_mod.pool_reading()
    assert r["in_use"] == 0 and r["waiters"] == 0
    # The refused statement never reached the driver.
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow 1"]


async def _until(condition: Any) -> None:
    """Wait for `condition`, failing in 2 s rather than hanging."""
    async with asyncio.timeout(2):
        while True:
            if condition():
                return
            await asyncio.sleep(0.001)


async def test_pool_has_room_counts_free_slots_and_refuses_behind_a_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when optional work is told that the pool has room for statements that would
    wait for a slot: more than are free, or any while another statement waits."""
    fake = _FakeAsync(plan={"SELECT slow": [0.3, 0.3, 0.3]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    assert ch_mod.pool_has_room(2) and not ch_mod.pool_has_room(3)
    holders = [asyncio.create_task(c.query_all("SELECT slow 1"))]
    await _until(lambda: ch_mod.pool_reading()["in_use"] == 1)
    assert ch_mod.pool_has_room(1) and not ch_mod.pool_has_room(2)
    holders += [asyncio.create_task(c.query_all(f"SELECT slow {n}")) for n in (2, 3)]
    await _until(lambda: ch_mod.pool_reading()["waiters"] == 1)
    assert not ch_mod.pool_has_room(0)
    await asyncio.gather(*holders)
    assert ch_mod.pool_has_room(2)
    # With the gate off no statement waits for a slot.
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 0)
    assert ch_mod.pool_has_room(1000)


def test_a_read_in_a_stops_when_cut_block_is_sent_read_only() -> None:
    """Fails when a read of the block lacks `readonly = 2`, without which ClickHouse does
    not stop a statement whose client closed its connection, when a write of the block
    carries it and is refused, or when it outlives the block."""
    write = "INSERT INTO loom.t (a) VALUES (1)"
    assert "readonly" not in ch_mod.statement_settings("SELECT 1")
    with ch_mod.stops_when_cut():
        assert ch_mod.statement_settings("SELECT 1")["readonly"] == 2
        assert ch_mod.statement_settings("WITH 1 AS a SELECT a")["readonly"] == 2
        assert "readonly" not in ch_mod.statement_settings(write)
        # The caller's own value stands.
        assert ch_mod.statement_settings("SELECT 1", {"readonly": 1})["readonly"] == 1
    assert "readonly" not in ch_mod.statement_settings("SELECT 1")


def test_shared_work_started_in_a_stops_when_cut_block_is_sent_as_any_read() -> None:
    """Fails when a cache fill or a task other requests join, started inside the block,
    carries the block's `readonly = 2`: that work's answer is every request's, so a
    profile that refuses the setting would fail a read every request shares."""
    with ch_mod.stops_when_cut():
        with ch_mod.shared_work():
            assert "readonly" not in ch_mod.statement_settings("SELECT 1")
        assert "readonly" not in ch_mod.shared_context().run(ch_mod.statement_settings, "SELECT 1")
        assert ch_mod.statement_settings("SELECT 1")["readonly"] == 2


async def test_the_fact_legs_shared_probes_are_not_sent_as_a_cut_callers_read() -> None:
    """Fails when the key-axis probe or the patch-part probe, awaited inside a
    `stops_when_cut()` block, carries the block's `readonly = 2`: each keeps a refused
    read as every search's reading."""
    from server.core.vectors import patch_parts
    from server.memory.app.retrieval import key_axis

    sent: list[bool] = []

    class _Probe:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append("readonly" in ch_mod.statement_settings("SELECT 1"))
            return []

    with ch_mod.stops_when_cut():
        await key_axis.key_axis_auto("org", "ns-read-when-cut", ch=_Probe())
        await patch_parts.probe_patch_parts(_Probe())
    assert sent == [False, False]


async def test_best_effort_work_holds_its_kinds_slots_and_never_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A best-effort statement (the code ops' lead block) past its kind's slots is refused
    at once with BusyError, before it is sent, while a request's own read still runs."""
    fake = _FakeAsync(plan={"SELECT slow": [0.3]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    slots = ch_mod.BestEffortSlots(limit=1)
    first, second = (ch_mod.BestEffortClaim(slots, asyncio.Semaphore(1)) for _ in range(2))

    async def _held() -> None:
        with ch_mod.best_effort(first):
            await c.query_all("SELECT slow")

    holder = asyncio.create_task(_held())
    await asyncio.sleep(0.02)
    assert slots.in_use == 1
    with ch_mod.best_effort(second), pytest.raises(ch_mod.BusyError) as ei:
        await c.query_all("SELECT refused")
    assert ei.value.status_code == 503
    assert second.refused and not first.refused
    await c.query_all("SELECT own")
    await holder
    assert slots.in_use == 0
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow", "SELECT own"]


async def test_best_effort_work_is_refused_at_once_when_the_pool_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full pool refuses a best-effort statement without the `ch_pool_wait_ms` wait a
    request's own read takes, so it never queues for the slot that read is waiting on."""
    fake = _FakeAsync(plan={"SELECT slow": [0.3]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    holder = asyncio.create_task(c.query_all("SELECT slow"))
    await asyncio.sleep(0.02)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=8), asyncio.Semaphore(4))
    with ch_mod.best_effort(claim), pytest.raises(ch_mod.BusyError):
        await c.query_all("SELECT refused")
    assert claim.refused and not claim.held
    await holder
    with ch_mod.best_effort(claim):
        await c.query_all("SELECT later")
    assert claim.held and claim.slots.in_use == 0
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow", "SELECT later"]


async def test_a_cancelled_best_effort_statement_gives_its_slots_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT slow": [5.0]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=1), asyncio.Semaphore(1))

    async def _leg() -> None:
        with ch_mod.best_effort(claim):
            await c.query_all("SELECT slow")

    leg = asyncio.create_task(_leg())
    await asyncio.sleep(0.02)
    assert claim.slots.in_use == 1 and ch_mod.pool_reading()["in_use"] == 1
    leg.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leg
    assert claim.slots.in_use == 0 and ch_mod.pool_reading()["in_use"] == 0
    assert not claim.refused


async def test_a_cancelled_statement_gives_back_only_the_width_it_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A statement cancelled while it waits for its caller's width releases nothing; one
    cancelled in flight gives its width back with its share."""
    fake = _FakeAsync(plan={"SELECT slow": [5.0]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    slots, width = ch_mod.BestEffortSlots(limit=4), asyncio.Semaphore(1)

    async def _leg(sql: str) -> None:
        with ch_mod.best_effort(ch_mod.BestEffortClaim(slots, width)):
            await c.query_all(sql)

    running = asyncio.create_task(_leg("SELECT slow"))
    await asyncio.sleep(0.02)
    waiting = asyncio.create_task(_leg("SELECT waits"))
    await asyncio.sleep(0.02)
    assert width.locked() and slots.in_use == 1
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert width.locked() and slots.in_use == 1
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not width.locked() and slots.in_use == 0
    assert ch_mod.pool_reading()["in_use"] == 0
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow"]


async def test_a_callers_statements_past_its_width_wait_for_its_own_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claims sharing a `width` hold at most that many slots at once: a statement past it
    waits for one of them and is not refused, so one caller's own gather never reads busy."""
    fake = _FakeAsync(plan={"SELECT slow": [0.1, 0.1]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=8, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    slots, width = ch_mod.BestEffortSlots(limit=2), asyncio.Semaphore(1)
    claims = [ch_mod.BestEffortClaim(slots, width) for _ in range(2)]
    peak = 0

    async def _leg(claim: Any) -> None:
        nonlocal peak
        with ch_mod.best_effort(claim):
            await asyncio.sleep(0)
            peak = max(peak, slots.in_use)
            await c.query_all("SELECT slow")

    async def _watch() -> None:
        nonlocal peak
        for _ in range(20):
            peak = max(peak, slots.in_use)
            await asyncio.sleep(0.01)

    await asyncio.gather(*(_leg(claim) for claim in claims), _watch())
    assert peak == 1 and slots.in_use == 0 and not any(cl.refused for cl in claims)
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow"] * 2


def test_a_best_effort_statement_is_bounded_by_what_is_left_of_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(ch_mod.time, "monotonic", clock.monotonic)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=1), asyncio.Semaphore(1), 0.75)
    with ch_mod.statement_timeout(5.0), ch_mod.best_effort(claim):
        assert ch_mod.class_timeout_s("read") == 0.75
        clock.advance(0.25)
        assert ch_mod.class_timeout_s("read") == 0.5
        clock.advance(1.0)
        assert ch_mod.class_timeout_s("read") == ch_mod._PAST_DEADLINE_S


def test_a_best_effort_deadline_caps_the_class_default_and_never_raises_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(ch_mod.time, "monotonic", clock.monotonic)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=1), asyncio.Semaphore(1), 5.0)
    with ch_mod.best_effort(claim):
        monkeypatch.setattr(settings, "ch_timeout_read_s", 0.25)
        assert ch_mod.class_timeout_s("read") == 0.25
        monkeypatch.setattr(settings, "ch_timeout_read_s", 0.0)
        assert ch_mod.class_timeout_s("read") == 5.0


async def test_work_shared_beyond_a_best_effort_block_runs_outside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred write or a held task a best-effort block starts outlives it, and a
    process-wide cache it fills inline is every request's: none takes the block's pool slots
    or its deadline, while a `statement_timeout()` around the block (a claim's bound) still
    reaches them."""
    from server.core.background import TaskSet, create_deferred_task

    async def _scope() -> tuple[Any, float]:
        return ch_mod._best_effort_var.get(), ch_mod.class_timeout_s("write")

    monkeypatch.setattr(ch_mod.time, "monotonic", ManualClock().monotonic)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=1), asyncio.Semaphore(1), 0.75)
    with ch_mod.statement_timeout(5.0), ch_mod.best_effort(claim):
        inside = await asyncio.ensure_future(_scope())
        held = await TaskSet().spawn(_scope(), name="t")
        deferred = await create_deferred_task(_scope(), name="d")
        with ch_mod.shared_work():
            inline = await _scope()
        after = ch_mod._best_effort_var.get()
    assert inside == (claim, 0.75)
    assert held == deferred == inline == (None, 5.0)
    assert after is claim


async def _free_stream_slots(c: Any) -> int:
    """How many streams open at once before the gate refuses one; all of them are closed
    again. It tries one past `STREAM_SLOTS`, so a slot given back twice shows too."""
    free = 0
    async with AsyncExitStack() as stack:
        for _ in range(ch_mod.STREAM_SLOTS + 1):
            try:
                await stack.enter_async_context(c.raw_stream("SELECT data FORMAT RawBLOB"))
            except OverloadedError:
                break
            free += 1
    return free


async def _hold_a_stream(c: Any, org: str, opened: list[str], leave: asyncio.Event) -> None:
    """Open a stream as `org`, note the org in `opened` and hold the stream until `leave`."""
    before = tenant_pool.set_key(org)
    try:
        async with c.raw_stream("SELECT data FORMAT RawBLOB"):
            opened.append(org)
            await leave.wait()
    finally:
        tenant_pool.set_key(before)


async def _open_a_stream(c: Any, org: str) -> None:
    """Open a stream as `org` and close it at once. A stream a case expects refused is
    opened this way: it waits on no event, so a case that is wrong fails and never hangs."""
    before = tenant_pool.set_key(org)
    try:
        async with c.raw_stream("SELECT data FORMAT RawBLOB"):
            pass
    finally:
        tenant_pool.set_key(before)


async def test_an_open_stream_holds_no_pool_slot_and_streams_have_their_own_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A download the client reads slowly cannot take the pool from every
    other request: it waits on `STREAM_SLOTS`, which refuse with 503 when full."""
    c = _client(monkeypatch, _FakeAsync(), ch_pool_maxsize=1, ch_pool_wait_ms=60)
    async with AsyncExitStack() as stack:
        for _ in range(ch_mod.STREAM_SLOTS):
            await stack.enter_async_context(c.raw_stream("SELECT data FORMAT RawBLOB"))
        assert ch_mod.pool_reading()["in_use"] == 0
        assert await c.raw_bytes("SELECT data FORMAT RawBLOB") == b"body"
        with pytest.raises(OverloadedError):
            async with c.raw_stream("SELECT data FORMAT RawBLOB"):
                pass
    async with c.raw_stream("SELECT data FORMAT RawBLOB"):
        pass
    assert await _free_stream_slots(c) == ch_mod.STREAM_SLOTS


async def test_under_a_reserve_one_org_holds_three_streams_and_an_org_holding_none_opens_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The four stream slots keep one at a reserve of a quarter: an org opens a stream while
    the slots, with it, hold at most three, and past that only an org that holds none."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    fake = _FakeAsync()
    c = _client(monkeypatch, fake, tenant_pool_reserve=0.25, ch_pool_wait_ms=100)
    opened: list[str] = []
    leave = asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(3)]
    await _until(lambda: len(opened) == 3)
    sent = len(fake.calls)
    t0 = time.perf_counter()
    with pytest.raises(OverloadedError) as refused:
        await _open_a_stream(c, "org-a")
    assert time.perf_counter() - t0 >= 0.05  # after its wait
    assert refused.value.status_code == 503
    assert refused.value.to_detail() == {
        "code": "OVERLOADED",
        "message": "every streaming read of this process is busy; retry shortly",
        "retry_after_s": 1,
    }
    assert len(fake.calls) == sent  # refused before its statement is sent
    # No stream closes meanwhile, so a stream that opens found its slot free.
    holders.append(asyncio.create_task(_hold_a_stream(c, "org-b", opened, leave)))
    await _until(lambda: opened == ["org-a", "org-a", "org-a", "org-b"])
    # All four slots are held: this stream finds the slots full.
    with pytest.raises(OverloadedError):
        await _open_a_stream(c, "org-b")
    assert c._stream_slots.held == {"org-a": 3, "org-b": 1}
    leave.set()
    await asyncio.gather(*holders)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


async def test_past_the_unreserved_slots_only_an_org_that_holds_no_stream_takes_the_free_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the unreserved part of the slots an org that holds a stream gets none while a
    slot is free, and an org that holds none takes it."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    c = _client(monkeypatch, _FakeAsync(), tenant_pool_reserve=0.25, ch_pool_wait_ms=100)
    opened: list[str] = []
    leave = asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(2)]
    holders.append(asyncio.create_task(_hold_a_stream(c, "org-b", opened, leave)))
    await _until(lambda: len(opened) == 3)
    assert c._stream_slots.held == {"org-a": 2, "org-b": 1}
    assert c._stream_slots.has_room()  # three of the four are held
    t0 = time.perf_counter()
    with pytest.raises(OverloadedError):
        await _open_a_stream(c, "org-b")
    assert time.perf_counter() - t0 >= 0.05  # after its wait
    assert c._stream_slots.has_room()
    # No stream closes meanwhile, so a stream that opens found its slot free.
    holders.append(asyncio.create_task(_hold_a_stream(c, "org-c", opened, leave)))
    await _until(lambda: len(opened) == 4)
    assert c._stream_slots.held == {"org-a": 2, "org-b": 1, "org-c": 1}
    leave.set()
    await asyncio.gather(*holders)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


async def test_a_freed_stream_slot_goes_to_the_waiting_org_that_holds_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a reserve a freed slot goes to the waiting org that holds the fewest, not to
    the oldest waiter, which is refused after its wait."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    c = _client(monkeypatch, _FakeAsync(), tenant_pool_reserve=0.25, ch_pool_wait_ms=300)
    opened: list[str] = []
    leave, first_of_b = asyncio.Event(), asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(3)]
    holders.append(asyncio.create_task(_hold_a_stream(c, "org-b", opened, first_of_b)))
    await _until(lambda: len(opened) == 4)
    # The older waiter is the org that holds three, the newer one the org left with none.
    waiting_a = asyncio.create_task(_open_a_stream(c, "org-a"))
    await asyncio.sleep(0.01)
    waiting_b = asyncio.create_task(_hold_a_stream(c, "org-b", opened, leave))
    await asyncio.sleep(0.01)
    first_of_b.set()
    await _until(lambda: len(opened) == 5)
    assert opened == ["org-a", "org-a", "org-a", "org-b", "org-b"]
    with pytest.raises(OverloadedError):
        await asyncio.wait_for(waiting_a, 1)
    leave.set()
    await asyncio.gather(*holders, waiting_b)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


@pytest.mark.parametrize(("reserve", "at_once"), [(0.25, 3), (0.5, 2)])
async def test_streams_of_one_org_past_its_part_wait_for_one_of_its_own(
    monkeypatch: pytest.MonkeyPatch, reserve: float, at_once: int
) -> None:
    """A stream past the org's part of the slots waits for one of its own to close: three
    at a time at a reserve up to a quarter, two above it, and every stream is read."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    c = _client(monkeypatch, _FakeAsync(), tenant_pool_reserve=reserve, ch_pool_wait_ms=500)
    open_now: list[int] = []
    most = 0

    async def _read(n: int) -> int:
        nonlocal most
        before = tenant_pool.set_key("org-a")
        try:
            async with c.raw_stream("SELECT data FORMAT RawBLOB"):
                open_now.append(n)
                most = max(most, len(open_now))
                await asyncio.sleep(0.03)
                open_now.remove(n)
        finally:
            tenant_pool.set_key(before)
        return n

    assert await asyncio.gather(*(_read(n) for n in range(5))) == [0, 1, 2, 3, 4]
    assert most == at_once
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


@pytest.mark.parametrize(("serving", "reserve"), [(True, 0.0), (False, 0.25)])
async def test_without_a_reserve_the_stream_slots_admit_on_room_alone(
    monkeypatch: pytest.MonkeyPatch, serving: bool, reserve: float
) -> None:
    """At a reserve of 0, and in a process that serves no request whatever the setting
    says, the slots admit on room alone: four streams of one org, and the fifth waits."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: serving)
    c = _client(monkeypatch, _FakeAsync(), tenant_pool_reserve=reserve, ch_pool_wait_ms=60)
    opened: list[str] = []
    leave = asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(4)]
    await _until(lambda: len(opened) == 4)
    assert c._stream_slots.held == {"org-a": 4}
    with pytest.raises(OverloadedError):
        await _open_a_stream(c, "org-b")
    leave.set()
    await asyncio.gather(*holders)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


async def test_a_stream_wait_that_is_cancelled_holds_no_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait for a stream slot that is cancelled leaves no waiter and no unit behind."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    c = _client(monkeypatch, _FakeAsync(), tenant_pool_reserve=0.25, ch_pool_wait_ms=5000)
    opened: list[str] = []
    leave = asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(3)]
    await _until(lambda: len(opened) == 3)
    fourth = asyncio.create_task(_open_a_stream(c, "org-a"))
    await _until(lambda: c._stream_slots.waiters == 1)
    fourth.cancel()
    await asyncio.wait({fourth}, timeout=1)
    assert fourth.cancelled()
    assert c._stream_slots.waiters == 0 and c._stream_slots.held == {"org-a": 3}
    leave.set()
    await asyncio.gather(*holders)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


async def test_a_stream_slot_is_given_back_under_the_org_that_took_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slot goes back to the org that opened the stream, whatever tenant key the
    context holds when the block exits."""
    c = _client(monkeypatch, _FakeAsync(), ch_pool_wait_ms=60)
    before = tenant_pool.set_key("org-a")
    try:
        async with c.raw_stream("SELECT data FORMAT RawBLOB"):
            assert c._stream_slots.held == {"org-a": 1}
            tenant_pool.set_key("org-b")
    finally:
        tenant_pool.set_key(before)
    assert c._stream_slots.in_use == 0 and c._stream_slots.held == {}


async def test_with_the_slot_wait_off_a_fifth_stream_waits_for_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a `ch_pool_wait_ms` of 0 a stream past the four waits until one closes and is
    never refused."""
    c = _client(monkeypatch, _FakeAsync(), ch_pool_wait_ms=0)
    opened: list[str] = []
    first, leave = asyncio.Event(), asyncio.Event()
    holders = [asyncio.create_task(_hold_a_stream(c, "org-a", opened, first))]
    holders += [asyncio.create_task(_hold_a_stream(c, "org-a", opened, leave)) for _ in range(3)]
    await _until(lambda: len(opened) == 4)
    fifth = asyncio.create_task(_hold_a_stream(c, "org-b", opened, leave))
    await asyncio.sleep(0.3)
    assert not fifth.done() and opened == ["org-a"] * 4
    first.set()
    await _until(lambda: opened == [*["org-a"] * 4, "org-b"])
    leave.set()
    await asyncio.gather(*holders, fifth)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 20)  # the count below ends on a refusal
    assert await _free_stream_slots(c) == ch_mod.STREAM_SLOTS


async def test_slot_gate_off_queues_instead_of_refusing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAsync(plan={"SELECT slow": [0.1]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=0)
    a = asyncio.create_task(c.query_all("SELECT slow"))
    await asyncio.sleep(0.01)
    await c.query_all("SELECT 2")  # no gate: runs alongside
    await a
    assert ch_mod.pool_reading()["in_use"] == 0


# ---------------------------------------------------------------- the pool's share


class _CountingAsync(_FakeAsync):
    """A driver that records the most statements it ran at once."""

    def __init__(self, plan: dict[str, list[Any]] | None = None) -> None:
        super().__init__(plan=plan)
        self.running = 0
        self.most = 0

    async def _act(self, kind: str, key: str, settings: dict[str, Any] | None) -> None:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await super()._act(kind, key, settings)
        finally:
            self.running -= 1


async def _in_share(c: Any, sql: str) -> Any:
    with ch_mod.bulk_share():
        return await c.query_all(sql)


async def test_share_statements_past_the_share_wait_and_are_never_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fan-out wider than the pool waits for the share's slots instead of being refused
    after `ch_pool_wait_ms`; the same fan-out outside the share is refused."""
    gate = asyncio.Event()
    fake = _CountingAsync(plan={"SELECT slow": [0.2] * 8 + [gate] * 4})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=30.0)
    refused = ch_mod.pool_reading()["overloaded_total"]
    fan = asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(8)))
    out = await asyncio.wait_for(fan, timeout=5.0)
    assert len(out) == 8
    assert fake.most == 2  # half the pool
    assert ch_mod.pool_reading()["overloaded_total"] == refused
    r = ch_mod.pool_reading()
    assert r["share_in_use"] == 0 and r["share_waiters"] == 0 and r["in_use"] == 0
    outside = [asyncio.create_task(c.query_all(f"SELECT slow {i}")) for i in range(8)]
    with pytest.raises(OverloadedError):
        await asyncio.gather(*outside)
    gate.set()
    await asyncio.wait_for(asyncio.gather(*outside, return_exceptions=True), timeout=2.0)


async def test_a_request_read_takes_a_slot_at_once_while_the_share_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held] * 10})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=5.0)
    fan = asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(10)))
    await asyncio.sleep(0.02)
    assert ch_mod.pool_reading()["share_waiters"] == 8
    await asyncio.wait_for(c.query_all("SELECT own"), timeout=1.0)  # while the share is full
    held.set()
    await asyncio.wait_for(fan, timeout=5.0)
    sent = [key for k, key, _s in fake.calls if k == "query"]
    assert sent[2] == "SELECT own"


async def test_shared_work_inside_a_share_is_outside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process-wide fill a share statement's request awaits, inline or in a task other
    requests join, never queues behind that request's share."""
    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held] * 2})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=5.0)
    fan = asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(2)))
    await asyncio.sleep(0.02)
    assert ch_mod.pool_reading()["share_in_use"] == 2
    with ch_mod.bulk_share():
        with ch_mod.shared_work():
            await c.query_all("SELECT inline fill")
        joined = ch_mod.shared_context().run(asyncio.ensure_future, c.query_all("SELECT load"))
        await joined
        assert ch_mod.pool_reading()["share_in_use"] == 2  # both ran beside the holders
        assert ch_mod._bulk_share_var.get()
    held.set()
    await fan


async def test_a_refusal_counts_on_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import request_work

    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=30, ch_timeout_read_s=5.0)
    bag = request_work.RequestWork()
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=8), asyncio.Semaphore(4))
    with request_work.bind(bag):
        holder = asyncio.create_task(c.query_all("SELECT slow"))
        await asyncio.sleep(0.02)
        with pytest.raises(OverloadedError):
            await c.query_all("SELECT refused")
        assert bag.ch_refused == 1
        with ch_mod.best_effort(claim), pytest.raises(ch_mod.BusyError):
            await c.query_all("SELECT lead")
        held.set()
        await holder
    assert bag.ch_refused == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_a_share_holder_tries_its_pool_wait_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A share statement that finds the pool full of other requests' reads waits for it a
    second time, as long, after the refusal's retry-after, and is refused, counted once,
    only when that wait runs out too. The loop runs on an idle clock, so the waits are exact
    and CPU load cannot stretch them."""
    from server.core import request_work

    first, second = asyncio.Event(), asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [first, first, second, second]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=700, ch_timeout_read_s=30.0)
    loop = asyncio.get_running_loop()
    waits: list[tuple[float, float]] = []  # when each of `c`'s pool waits started, how long
    real_acquire = ch_mod._Waiting.acquire

    async def _counted(waiting: Any, pool: Any, key: str, timeout_s: float) -> bool:
        if pool is c._slots:  # not another client's, such as the schema guard's ledger read
            waits.append((loop.time(), timeout_s))
            if len(waits) == 2 and not first.is_set():
                first.set()  # the first holders end before the second wait starts
                await asyncio.gather(*holders)
        return await real_acquire(waiting, pool, key, timeout_s)

    refused = ch_mod.pool_reading()["overloaded_total"]
    bag = request_work.RequestWork()
    with idle_time(loop, ManualClock(t=loop.time())), request_work.bind(bag):
        holders = [asyncio.create_task(c.query_all("SELECT slow")) for _ in range(2)]
        await asyncio.sleep(0.02)
        monkeypatch.setattr(ch_mod._Waiting, "acquire", _counted)
        await asyncio.wait_for(_in_share(c, "SELECT after"), timeout=10.0)
        (t0, w0), (t1, w1) = waits  # the pool wait, the retry-after, the same wait again
        assert (w0, w1) == (0.7, 0.7) and t1 - t0 == pytest.approx(1.7)
        await asyncio.gather(*holders)
        assert ch_mod.pool_reading()["overloaded_total"] == refused
        assert bag.ch_refused == 0
        holders = [asyncio.create_task(c.query_all("SELECT slow")) for _ in range(2)]
        await asyncio.sleep(0.02)
        waits.clear()
        with pytest.raises(OverloadedError):
            await asyncio.wait_for(_in_share(c, "SELECT refused"), timeout=10.0)
        (t0, w0), (t1, w1) = waits  # once more, not again and again
        assert (w0, w1) == (0.7, 0.7) and t1 - t0 == pytest.approx(1.7)
        second.set()
        await asyncio.gather(*holders)
    assert ch_mod.pool_reading()["overloaded_total"] == refused + 1
    assert bag.ch_refused == 1
    assert ch_mod.pool_reading()["share_in_use"] == 0


def _reconnects_with(monkeypatch: pytest.MonkeyPatch, c: Any, probe: Any) -> None:
    """Make `c` reconnect through the real `connect()`, onto a new fake driver each time,
    with `probe` as its vector probe."""

    async def _driver(_configuration: Any, *, connector_limit: int) -> _FakeAsync:
        nf = _FakeAsync(gen=len(c.fakes))
        c.fakes.append(nf)
        return nf

    async def _nothing(_client: Any) -> None:
        return None

    monkeypatch.delattr(c, "connect")  # back to the real CHClient.connect
    monkeypatch.setattr(ch_mod, "_make_driver", _driver)
    monkeypatch.setattr(ch_mod, "connection_kwargs", dict)
    monkeypatch.setattr(ch_mod, "_turn_off_unsafe_condition_cache", _nothing)
    monkeypatch.setattr(ch_mod, "_probe_vector_state", probe)


async def test_a_reconnect_inside_a_full_share_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reconnect runs the vector probe inside a statement that holds a share slot: the
    probe runs as shared work, so it never waits on a share its own caller holds."""

    class _DropsBoth(_FakeAsync):
        """Both statements fail only once both hold their share slots."""

        async def _act(self, kind: str, key: str, settings: dict[str, Any] | None) -> None:
            await asyncio.sleep(0.02)
            raise OperationalError(_NET)

    c = _client(monkeypatch, _DropsBoth(), ch_pool_maxsize=4, ch_pool_wait_ms=500)

    async def _probe(client: Any) -> None:
        assert c._share_slots.full()  # both share slots are held by the probe's callers
        await client.query_all("SELECT probe")

    _reconnects_with(monkeypatch, c, _probe)
    out = await asyncio.wait_for(
        asyncio.gather(_in_share(c, "SELECT x 1"), _in_share(c, "SELECT x 2")), timeout=10.0
    )
    assert len(out) == 2 and c.generation == 1
    assert [key for k, key, _s in c.fakes[1].calls if k == "query"][0] == "SELECT probe"
    assert ch_mod.pool_reading()["share_in_use"] == 0


async def test_a_reconnect_inside_a_best_effort_claim_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconnect inside a best-effort statement runs the vector probe as shared work, so
    the probe never waits on the claim's width slot its own caller holds."""

    class _Drops(_FakeAsync):
        async def _act(self, kind: str, key: str, settings: dict[str, Any] | None) -> None:
            raise OperationalError(_NET)

    c = _client(monkeypatch, _Drops(), ch_pool_maxsize=4, ch_pool_wait_ms=500)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=8), asyncio.Semaphore(1))

    async def _probe(client: Any) -> None:
        assert claim.width.locked()  # the probe's caller holds the claim's only width slot
        await client.query_all("SELECT probe")

    _reconnects_with(monkeypatch, c, _probe)
    with ch_mod.best_effort(claim):
        await asyncio.wait_for(c.query_all("SELECT lead"), timeout=10.0)
    assert c.generation == 1
    assert [key for k, key, _s in c.fakes[1].calls if k == "query"] == [
        "SELECT probe",
        "SELECT lead",
    ]
    assert claim.slots.in_use == 0 and not claim.width.locked()


async def test_a_share_wait_past_the_class_deadline_is_refused_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each share holder is bounded by its own deadlines, but the queue in front of a waiter
    can outlast its deadline: the wait is refused there, counted as a pool refusal, and kept
    as the request's longest share wait."""
    from server.core import request_work

    done = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [done, done]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=500, ch_timeout_read_s=0.4)
    refused = ch_mod.pool_reading()["overloaded_total"]
    bag = request_work.RequestWork()
    with ch_mod.statement_timeout(30.0):  # the statements ahead outlast the queued one
        ahead = [asyncio.create_task(_in_share(c, "SELECT slow")) for _ in range(2)]
    await asyncio.sleep(0.01)
    with request_work.bind(bag):  # the queued statement's wait alone
        t0 = time.perf_counter()
        with pytest.raises(OverloadedError) as ei:
            await asyncio.wait_for(_in_share(c, "SELECT queued"), timeout=10.0)
        waited = time.perf_counter() - t0
    done.set()
    await asyncio.wait_for(asyncio.gather(*ahead), timeout=2.0)
    assert waited >= 0.35
    assert ei.value.code == "OVERLOADED"
    assert ch_mod.pool_reading()["overloaded_total"] == refused + 1
    assert bag.ch_refused == 1
    assert bag.ch_share_wait_ms >= 350
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow", "SELECT slow"]


async def test_a_share_wait_has_no_ceiling_when_its_class_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [release]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=60, ch_timeout_read_s=0)
    held = asyncio.create_task(_in_share(c, "SELECT slow"))
    await asyncio.sleep(0.01)
    queued = asyncio.create_task(_in_share(c, "SELECT queued"))
    await asyncio.sleep(0.2)
    assert not queued.done()  # still waiting for the share, past ch_pool_wait_ms
    release.set()
    await asyncio.wait_for(asyncio.gather(held, queued), timeout=2.0)
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT slow", "SELECT queued"]


async def test_a_pool_of_one_slot_has_a_share_of_one(monkeypatch: pytest.MonkeyPatch) -> None:
    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT a": [held]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=1, ch_pool_wait_ms=60, ch_timeout_read_s=5.0)
    first = asyncio.create_task(_in_share(c, "SELECT a"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_in_share(c, "SELECT b"))
    await asyncio.sleep(0.2)  # past ch_pool_wait_ms: the second waits on the share, unrefused
    r = ch_mod.pool_reading()
    assert (r["share_in_use"], r["share_waiters"]) == (1, 1)
    held.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=2.0)
    assert [key for k, key, _s in fake.calls if k == "query"] == ["SELECT a", "SELECT b"]


async def test_an_unbounded_pool_has_no_share(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _CountingAsync(plan={"SELECT slow": [0.1] * 4})
    c = _client(monkeypatch, fake, ch_pool_maxsize=0, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    await asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(4)))
    assert c._share_slots is None and fake.most == 4


async def test_a_heartbeat_inside_a_share_takes_no_share_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync()
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=30.0)
    c._share_slots = TenantPool(lambda: 1)
    assert c._share_slots.take()  # a share that never frees
    with ch_mod.bulk_share(), ch_mod.heartbeat_slot():
        await asyncio.wait_for(c.query_all("SELECT beat"), timeout=1.0)


async def test_the_share_is_off_while_the_pool_gate_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ch_pool_wait_ms` is read at each wait, as the pool reads it: at 0 no statement waits
    on the share either."""
    fake = _CountingAsync(plan={"SELECT slow": [0.1] * 4})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 0)
    await asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(4)))
    assert fake.most == 4
    assert ch_mod.pool_reading()["share_in_use"] == 0


async def test_a_best_effort_statement_inside_a_share_skips_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held] * 2})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=500, ch_timeout_read_s=5.0)
    fan = asyncio.gather(*(_in_share(c, f"SELECT slow {i}") for i in range(2)))
    await asyncio.sleep(0.02)
    claim = ch_mod.BestEffortClaim(ch_mod.BestEffortSlots(limit=8), asyncio.Semaphore(4))
    with ch_mod.bulk_share(), ch_mod.best_effort(claim):
        await asyncio.wait_for(c.query_all("SELECT lead"), timeout=1.0)
        assert ch_mod.pool_reading()["share_in_use"] == 2  # it ran beside the holders
    held.set()
    await fan


async def test_a_cancelled_share_statement_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a share holder or a share waiter leaves the share as it found it."""
    fake = _FakeAsync(plan={"SELECT slow": [asyncio.Event()]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=2, ch_pool_wait_ms=500, ch_timeout_read_s=30.0)
    holder = asyncio.create_task(_in_share(c, "SELECT slow"))
    await asyncio.sleep(0.02)
    waiter = asyncio.create_task(_in_share(c, "SELECT waiting"))
    await asyncio.sleep(0.02)
    assert ch_mod.pool_reading()["share_waiters"] == 1
    waiter.cancel()
    holder.cancel()
    for task in (waiter, holder):
        with pytest.raises(asyncio.CancelledError):
            await task
    r = ch_mod.pool_reading()
    assert r["share_in_use"] == 0 and r["share_waiters"] == 0 and r["in_use"] == 0
    # a leaked slot would hold the second statement for its 30 s class deadline
    await asyncio.wait_for(
        asyncio.gather(_in_share(c, "SELECT a"), _in_share(c, "SELECT b")), timeout=1.0
    )


async def test_the_share_peak_is_the_requests_own(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import request_work

    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT other": [held]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=5.0)
    other = asyncio.create_task(_in_share(c, "SELECT other"))  # another request's holder
    await asyncio.sleep(0.01)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        await asyncio.wait_for(_in_share(c, "SELECT own"), timeout=1.0)
    held.set()
    await asyncio.wait_for(other, timeout=1.0)
    assert bag.ch_share_peak == 1


class _Meter:
    """Keeps each observable gauge's callback by name."""

    def __init__(self) -> None:
        self.callbacks: dict[str, Any] = {}

    def create_observable_gauge(self, name: str, callbacks: list[Any], **_: Any) -> None:
        self.callbacks[name] = callbacks[0]


async def test_share_waits_show_in_pool_reading_and_on_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import request_work
    from server.observability import metrics_gauges

    meter = _Meter()
    metrics_gauges._register_process_gauges(meter)

    held = asyncio.Event()
    fake = _FakeAsync(plan={"SELECT slow": [held] * 6})
    c = _client(monkeypatch, fake, ch_pool_maxsize=4, ch_pool_wait_ms=60, ch_timeout_read_s=5.0)
    seen: list[dict[str, int]] = []
    waits: list[float] = []

    async def _timed(i: int) -> None:
        t0 = time.perf_counter()
        await _in_share(c, f"SELECT slow {i}")
        waits.append((time.perf_counter() - t0) * 1000.0)

    async def _watch() -> None:
        await asyncio.sleep(0.02)
        seen.append(ch_mod.pool_reading())
        for key in ("share_in_use", "share_waiters"):
            [reading] = meter.callbacks[f"loom.ch.pool.{key}"](None)
            seen[0][f"gauge_{key}"] = reading.value
        held.set()

    bag = request_work.RequestWork()
    with request_work.bind(bag):
        await asyncio.wait_for(asyncio.gather(_watch(), *(_timed(i) for i in range(6))), 5.0)
    assert seen[0]["share_waiters"] == 4 and seen[0]["waiters"] == 0
    assert seen[0]["share_in_use"] == 2
    assert (seen[0]["gauge_share_in_use"], seen[0]["gauge_share_waiters"]) == (2, 4)
    assert 0 < bag.ch_share_wait_ms <= max(waits) + 0.05  # the bag rounds to 0.1 ms
    assert bag.ch_share_peak == 2 and bag.ch_share_in_use == 0


# ---------------------------------------------------------- generations


async def test_many_tasks_failing_together_cost_one_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT": [OperationalError(_NET)] * 5})
    c = _client(monkeypatch, fake, ch_pool_maxsize=16, ch_pool_wait_ms=500)
    out = await asyncio.gather(*(c.query_all(f"SELECT {i}") for i in range(5)))
    assert len(out) == 5 and len(c.fakes) == 2  # one reconnect, not five
    assert c.generation == 1
    retried = [key for k, key, _s in c.fakes[1].calls if k == "query"]
    assert sorted(retried) == [f"SELECT {i}" for i in range(5)]


async def test_a_reconnect_for_a_generation_already_replaced_is_a_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _client(monkeypatch, _FakeAsync())
    await c._reconnect(seen=0)
    assert c.generation == 1 and len(c.fakes) == 2
    await c._reconnect(seen=0)  # stale view of the world: nothing happens
    assert c.generation == 1 and len(c.fakes) == 2
    await c._reconnect()  # unconditional (boot-time callers) still works
    assert c.generation == 2 and len(c.fakes) == 3


async def test_the_old_client_closes_after_its_last_statement_not_under_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT slow": [0.2], "SELECT fail": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake, ch_pool_maxsize=8, ch_pool_wait_ms=500)
    slow = asyncio.create_task(c.query_all("SELECT slow"))
    await asyncio.sleep(0.02)
    await c.query_all("SELECT fail")  # fails on generation 0, retried on 1
    assert c.generation == 1 and len(c.fakes) == 2
    assert not fake.closed, "generation 0 is still serving the slow statement"
    await slow
    assert fake.closed, "generation 0 closes when its last statement finishes"
    assert c._retired == {}


async def test_a_reconnect_with_no_statement_in_flight_closes_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsync(plan={"SELECT": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)
    await c.query_all("SELECT 1")
    assert fake.closed and c.generation == 1


async def test_disconnect_closes_retired_and_current(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAsync(plan={"SELECT slow": [0.2], "SELECT fail": [OperationalError(_NET)]})
    c = _client(monkeypatch, fake)
    slow = asyncio.create_task(c.query_all("SELECT slow"))
    await asyncio.sleep(0.02)
    await c.query_all("SELECT fail")
    await c.disconnect()
    assert fake.closed and c.fakes[1].closed and c._client is None
    await slow


async def test_a_cut_in_a_retired_close_leaves_no_driver_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired driver's close waits for the statement still running on it, so a cut
    can land there: every retired driver and the current one are force-closed."""
    c = _client(monkeypatch, _FakeAsync())
    slow = []
    for generation in range(2):  # each is retired under a slow statement
        c.fakes[generation].plan = {"SELECT slow": [0.5], "SELECT fail": [OperationalError(_NET)]}
        slow.append(asyncio.create_task(c.query_all("SELECT slow")))
        await asyncio.sleep(0.02)
        await c.query_all("SELECT fail")
    first, later, current = c.fakes
    assert list(c._retired.values()) == [first, later]
    monkeypatch.setattr(first, "close", asyncio.Event().wait)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await c.disconnect()
    assert (first.forced, later.forced, current.forced, c.connected) == (True, True, True, False)
    await asyncio.gather(*slow)


async def _close_hangs() -> None:
    await asyncio.Event().wait()


async def _close_fails() -> None:
    raise OSError("closing failed")


@pytest.mark.parametrize(
    ("close", "error", "cut_s"),
    [(_close_hangs, TimeoutError, 0.05), (_close_fails, OSError, None)],
    ids=["hangs", "fails"],
)
async def test_a_cut_or_failed_current_close_leaves_no_driver_set(
    monkeypatch: pytest.MonkeyPatch,
    close: Callable[[], Awaitable[None]],
    error: type[Exception],
    cut_s: float | None,
) -> None:
    """As after a cut in a retired close: the current driver is force-closed and cleared,
    so `connected` answers False."""
    current = _FakeAsync()
    c = _client(monkeypatch, current)
    monkeypatch.setattr(current, "close", close)
    with pytest.raises(error):
        async with asyncio.timeout(cut_s):
            await c.disconnect()
    assert (current.forced, c.connected) == (True, False)


async def test_a_refused_insert_is_not_rerun_by_the_redescribe_ladder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import OverloadedError

    fake = _FakeAsync(plan={"loom.t": [OverloadedError("pool full")]})
    c = _client(monkeypatch, fake)
    with pytest.raises(OverloadedError):
        await c.insert("loom.t", [{"a": 1, "b": "x"}])
    assert len([k for k, _t, _s in fake.calls if k == "insert"]) == 1


async def test_a_graph_table_insert_notes_its_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import graph_write_marks

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(graph_write_marks, "note_write", lambda org, ns: noted.append((org, ns)))
    fake = _FakeAsync()
    c = _client(monkeypatch, fake)
    await c.insert("loom.entity_edges", [{"org": "o", "namespace": "n", "a": 1}])
    assert noted == [("o", "n")]


class _OwnedStream:
    """A response that knows its client and notes whether that client was
    closed when the caller entered it."""

    def __init__(self, owner: _GatedAsync) -> None:
        self.owner = owner
        self.closed_on_enter: bool | None = None

    async def __aenter__(self) -> _OwnedStream:
        self.closed_on_enter = self.owner.closed
        self.owner.open_streams += 1
        return self

    async def __aexit__(self, *_a: Any) -> None:
        self.owner.open_streams -= 1
        if not self.owner.open_streams:
            self.owner.drained.set()


class _GatedAsync(_FakeAsync):
    """A driver whose stream opening waits on `gate`; with `drain`, close()
    waits until no stream of it is open, as a pooled HTTP client does."""

    def __init__(self, gen: int = 0, *, drain: bool = False) -> None:
        super().__init__(gen)
        self.gate = asyncio.Event()
        self.opening = asyncio.Event()
        self.drain = drain
        self.open_streams = 0
        self.drained = asyncio.Event()
        self.drained.set()

    async def raw_stream(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        self.opening.set()
        await self.gate.wait()
        self.drained.clear()
        return _OwnedStream(self)

    async def close(self) -> None:
        if self.drain:
            await self.drained.wait()
        self.closed = True


@pytest.mark.parametrize("drain", [False, True], ids=["plain-close", "drain-on-close"])
async def test_a_stream_keeps_the_client_it_opened_on_through_a_reconnect(
    monkeypatch: pytest.MonkeyPatch, drain: bool
) -> None:
    """A reconnect lands while the stream's opening call is suspended: the
    response is read from the client that opened it, which closes only once
    the stream ends (a draining close must not stall the caller either)."""
    fake = _GatedAsync(drain=drain)
    c = _client(monkeypatch, fake)

    async def _read() -> _OwnedStream:
        async with c.raw_stream("SELECT data FORMAT RawBLOB") as s:
            assert not fake.closed, "the stream's client closed under it"
            return s

    reader = asyncio.create_task(_read())
    await asyncio.wait_for(fake.opening.wait(), 1)
    await c._reconnect()  # generation 0 is retired while it opens the stream
    assert c.generation == 1 and not fake.closed
    fake.gate.set()
    stream = await asyncio.wait_for(reader, 2)
    assert stream.owner is fake and stream.closed_on_enter is False
    assert fake.closed and c._retired == {}, "generation 0 closes once its stream ends"


class _ClosingAsync(_FakeAsync):
    """A driver whose close() raises `error`, or with none waits on an event nothing sets."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.error = error
        self.closing = asyncio.Event()

    async def close(self) -> None:
        self.closing.set()
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()


async def _leave_a_stream_on_a_retired_client(c: Any, fake: _ClosingAsync) -> asyncio.Task[None]:
    """A task whose stream opened on `fake`, which a reconnect retired while the stream was
    open, and whose block has exited as far as `fake.close()`."""
    opened, leave = asyncio.Event(), asyncio.Event()

    async def _read() -> None:
        async with c.raw_stream("SELECT data FORMAT RawBLOB"):
            opened.set()
            await leave.wait()

    reader = asyncio.create_task(_read())
    await asyncio.wait_for(opened.wait(), 1)
    await c._reconnect()
    assert c._retired == {0: fake}, "generation 0 stays open under its stream"
    leave.set()
    await asyncio.wait_for(fake.closing.wait(), 1)
    return reader


async def test_a_stream_cancelled_while_a_retired_client_closes_releases_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation delivered while the retired client closes reaches the caller with
    the stream slot and every in-flight count given back."""
    fake = _ClosingAsync()
    c = _client(monkeypatch, fake, ch_pool_wait_ms=20)
    reader = await _leave_a_stream_on_a_retired_client(c, fake)
    reader.cancel()
    await asyncio.wait({reader}, timeout=1)
    assert reader.cancelled(), "the cancellation reaches the caller"
    assert not any(count > 0 for count in c._inflight.values())
    assert await _free_stream_slots(c) == ch_mod.STREAM_SLOTS


async def test_a_stream_whose_retired_client_fails_to_close_releases_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _ClosingAsync(OSError("connection reset by peer"))
    c = _client(monkeypatch, fake, ch_pool_wait_ms=20)
    reader = await _leave_a_stream_on_a_retired_client(c, fake)
    await asyncio.wait_for(reader, 1)  # a failed close is not the caller's error
    assert not any(count > 0 for count in c._inflight.values())
    assert await _free_stream_slots(c) == ch_mod.STREAM_SLOTS
