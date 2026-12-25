"""The ingest pass's purge of a namespace's prefix twin.

On clickhouse-local, the purge leaves one row per key the twin and `loom.code_chunks` both
serve and the rows written since its cutoff, every column of a kept row as it was, and
another namespace's rows; a key the twin serves and the index dropped goes, and below the
ratio nothing is written. On fakes, each statement ends by the purge's stop and within its
usual deadline, a write is sent once and a failed one reports its send's error, a copy that
failed once sent returns once its bound has passed, and the pass step purges only in a
supervised pass, records its time before it purges, runs once an interval per namespace,
ends halfway through the tail the pass budget leaves before the pass's deadline and reports
a failed purge as a pass error. The interval setting refuses a value shorter than a pass."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.code.app.index import twin_purge
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.domain.index.prefix_twin import TWIN_COLUMNS
from server.code.store.index import CodeRepo
from server.code.store.index import prefix_twin as pt_store
from server.code.store.index.base import write_fence
from server.core import governance_journal
from server.core.ch import _check_attempt, statement_timeout_var
from server.core.errors import OverloadedError
from server.core.vectors import code_tables as vt
from server.settings import settings
from server.settings.catalog import CodeSettings
from server.workers import pass_context
from server.workers.registry import pass_deadline_seconds
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

BASE = "text-embedding-3-large"
LABEL = f"prefix:2:{BASE}"
_MAP = f'{{"{LABEL}": {{"table": "loom.code_chunks_prefix", "dim": 2}}}}'
CUTOFF = 1_000
local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def twin_configured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_vector_tables", _MAP)
    vt.reset()
    yield
    vt.reset()


def _key(chunk: str, ns: str) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": ns,
        "path": f"src/{chunk}.py",
        "chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, chunk)),
    }


def _row(chunk: str, version: int, *, dead: bool = False, ns: str = "n") -> dict[str, Any]:
    return {
        **_key(chunk, ns),
        "embedding_model": LABEL,
        "scope": f"v{version}",
        "kind": "function",
        "start_line": version % 97,
        "end_line": version % 97 + 3,
        "embedding": [0.6, 0.8],
        "embedding_dim": 2,
        "indexed_commit": f"{version:040d}",
        "tombstoned_at": "1970-01-02 00:00:00" if dead else None,
        "created_at": f"2020-01-01 00:00:{version % 60:02d}",
        "version": version,
    }


def _served(chunk: str, *, dead: bool = False, ns: str = "n") -> dict[str, Any]:
    """The key's newest row on `loom.code_chunks`, which the copy checks."""
    return {
        **_key(chunk, ns),
        "embedding_model": BASE,
        # The served table's quantized vectors take their full width.
        "embedding": [0.1] * 3072,
        "tombstoned_at": "1970-01-02 00:00:00" if dead else None,
    }


# Versions at or below CUTOFF are the purge's; 2000 is a row written since.
ROWS = [
    _row("kept", 100),
    _row("kept", 200),
    _row("dropped", 100),
    _row("dropped", 200, dead=True),
    _row("fresh", 100),
    _row("fresh", 2000),
    _row("revived", 100, dead=True),
    _row("revived", 200),
    _row("single", 300),
    _row("dying", 100),
    _row("dying", 2000, dead=True),
    # Its tombstone already masked by an earlier purge's delete, which the index applied.
    _row("masked", 300),
    _row("kept", 100, ns="other"),
    _row("kept", 200, ns="other"),
]
INDEXED = [
    *(_served(chunk) for chunk in ("kept", "fresh", "revived", "single")),
    *(_served(chunk, dead=True) for chunk in ("dropped", "dying", "masked")),
    _served("kept", ns="other"),
]
_COLUMNS = ", ".join(c for c in TWIN_COLUMNS if c != "version")
SERVED = (
    f"SELECT {_COLUMNS} FROM loom.code_chunks_prefix FINAL "
    "WHERE namespace = {ns:String} AND tombstoned_at IS NULL ORDER BY path"
)
STORED = (
    "SELECT path, version, tombstoned_at IS NOT NULL AS dead FROM loom.code_chunks_prefix "
    "WHERE namespace = {ns:String} ORDER BY path, version"
)


async def _twin(path: Path) -> KeptCH:
    ch = KeptCH(
        path, "SET enable_quantized_codec = 1", ddl("code_chunks_prefix"), ddl("code_chunks")
    )
    # One part holding every version: a merge of parts, or of the block on insert, would
    # keep only each key's newest row before the purge reads them.
    cols = ", ".join(ROWS[0])
    data = "\n".join(json.dumps(row) for row in ROWS)
    await ch.execute(
        f"INSERT INTO loom.code_chunks_prefix ({cols}) SETTINGS optimize_on_insert = 0 "
        f"SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
    )
    await ch.insert("loom.code_chunks", INDEXED)
    return ch


def _stored(rows: list[dict[str, Any]]) -> list[tuple[str, int, bool]]:
    return [(r["path"], int(r["version"]), bool(r["dead"])) for r in rows]


def _purge(
    ch: Any, cutoff: int = CUTOFF, ratio: float = 1.5, *, stop_at: float | None = None
) -> Any:
    """The test twin's purge, with ten minutes to run unless `stop_at` says otherwise."""
    stop = time.monotonic() + 600 if stop_at is None else stop_at
    return CodeRepo(ch).purge_twin("o", "n", LABEL, cutoff, ratio, stop_at=stop)


@local_only
async def test_the_purge_leaves_one_row_per_served_key_and_the_rows_since_its_cutoff(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    served = await ch.query_all(SERVED, {"ns": "n"})
    other = await ch.query_all(STORED, {"ns": "other"})

    assert await _purge(ch) == (12, 5)

    # Every column of each kept key as it was; the key the index dropped is gone.
    assert await ch.query_all(SERVED, {"ns": "n"}) == [
        row for row in served if row["path"] != "src/masked.py"
    ]
    stored = _stored(await ch.query_all(STORED, {"ns": "n"}))
    assert stored == [
        ("src/dying.py", 2000, True),
        ("src/fresh.py", 2000, False),
        ("src/kept.py", CUTOFF + 1, False),
        ("src/revived.py", CUTOFF + 1, False),
        ("src/single.py", CUTOFF + 1, False),
    ]
    assert await ch.query_all(STORED, {"ns": "other"}) == other
    # Five rows over four live keys are below the ratio: nothing is written.
    assert await _purge(ch, CUTOFF + 10) is None
    assert _stored(await ch.query_all(STORED, {"ns": "n"})) == stored


@local_only
async def test_below_the_ratio_the_purge_writes_nothing(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    stored = await ch.query_all(STORED, {"ns": "n"})
    # 12 rows over 5 live keys
    assert await _purge(ch, ratio=3.0) is None
    assert await ch.query_all(STORED, {"ns": "n"}) == stored


async def test_the_purge_refuses_a_label_that_is_not_a_twin(twin_configured: None) -> None:
    with pytest.raises(ValueError, match="not a configured prefix twin"):
        await CodeRepo(SimpleNamespace()).purge_twin(
            "o", "n", BASE, 1, 1.5, stop_at=time.monotonic() + 600
        )


def test_the_copy_names_every_twin_column_once_and_aliases_none() -> None:
    copy, delete = pt_store.purge_sql("loom.code_chunks_prefix", "loom.code_chunks")
    cols = copy.split("(", 1)[1].split(")", 1)[0].split(", ")
    select = copy.split("\nSELECT ", 1)[1].split("\nFROM", 1)[0].split(", ")
    assert len(cols) == len(select)
    assert select[cols.index("version")] == "{cutoff:UInt64} + 1"
    assert " AS " not in copy
    assert "embedding_model = {base:String} AND tombstoned_at IS NULL" in copy
    assert "lightweight_deletes_sync = 0" in delete and "SELECT" not in delete


class _Statements:
    """The statements a purge sends, over a twin in `database` of `engine` heavy enough to
    purge with `stalled` mutations queued before the cutoff, and the deadline each runs
    under; each takes `takes` seconds of `clock`. `system.tables` and `system.mutations`
    name the twin only under `database`."""

    def __init__(
        self,
        clock: ManualClock | None = None,
        takes: float = 0.0,
        engine: str = "ReplacingMergeTree",
        stalled: int = 0,
        database: str = "loom",
    ) -> None:
        self.sent: list[str] = []
        self.bounds: list[float | None] = []
        self.clock, self.takes, self.engine, self.stalled = clock, takes, engine, stalled
        self.database = database

    def _send(self, sql: str) -> None:
        self.sent.append(sql)
        self.bounds.append(statement_timeout_var.get())
        if self.clock is not None:
            self.clock.advance(self.takes)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self._send(sql)
        twin = (params["twin_db"], params["twin_name"])
        named = twin == (self.database, "code_chunks_prefix")
        return {
            "rows": 12,
            "live": 5,
            "engine": self.engine if named else "",
            "stalled": self.stalled if named else 0,
        }

    async def execute(self, sql: str, params: dict[str, Any], **_: Any) -> None:
        self._send(sql)


@pytest.mark.parametrize(
    "engine, logged",
    [
        ("ReplicatedReplacingMergeTree", {logging.INFO}),
        ("", {logging.WARNING}),
        ("SharedReplacingMergeTree", None),
        ("ReplacingMergeTree", None),
    ],
)
async def test_a_self_hosted_replicated_twin_or_one_of_no_engine_is_never_purged(
    twin_configured: None,
    engine: str,
    logged: set[int] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a purge copies or deletes on a self-hosted replicated twin, where the copy
    can read a replica that has not fetched every part, or on one whose engine it did not
    find, or skips one on shared storage or one server; and when a skip is not logged at
    info for a replicated engine, or at warning for a twin its lookup did not find."""
    ch = _Statements(engine=engine)
    with caplog.at_level(logging.INFO, logger=pt_store.__name__):
        assert (await _purge(ch) is None) == (logged is not None)
    assert len(ch.sent) == (1 if logged else 3)
    levels = {r.levelno for r in caplog.records if "not purged" in r.getMessage()}
    assert levels == (logged or set())


async def test_the_twin_is_looked_up_in_the_database_it_lives_in(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the purge looks its twin up in `system.tables` and `system.mutations`
    under the schema's alias, where a deployment with its own database finds no engine and
    no mutation."""
    monkeypatch.setattr(settings, "ch_database", "loom_prod")
    ch = _Statements(database="loom_prod")
    assert await _purge(ch) == (12, 5)
    assert len(ch.sent) == 3


async def test_a_twin_whose_mutations_stall_is_not_purged(
    twin_configured: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a purge copies while a mutation on the twin queued before the cutoff is
    not done: the last purge's delete may be among them, and each copy would add the live
    rows once more. Fails as well when it holds without a warning."""
    ch = _Statements(stalled=1)
    with caplog.at_level(logging.WARNING, logger=pt_store.__name__):
        assert await _purge(ch) is None
    assert len(ch.sent) == 1
    assert "queued before the cutoff and not done: 1" in caplog.text


async def test_the_copy_keeps_the_keys_the_base_labels_own_table_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = f'"{BASE}": {{"table": "loom.code_chunks_large", "dim": 3072}}'
    monkeypatch.setattr(settings, "code_vector_tables", _MAP[:-1] + ", " + own + "}")
    vt.reset()
    ch = _Statements()
    try:
        assert await _purge(ch) == (12, 5)
    finally:
        vt.reset()
    _weight, copy, delete = ch.sent
    assert "SELECT path, chunk_id FROM loom.code_chunks_large FINAL" in copy
    assert delete.startswith("DELETE FROM loom.code_chunks_prefix")


async def test_a_lease_lost_after_the_copy_stops_the_delete(twin_configured: None) -> None:
    checks: list[int] = []

    def fence() -> None:
        checks.append(1)
        if len(checks) > 1:
            raise RuntimeError("lease lost")

    ch = _Statements()
    token = write_fence.set(fence)
    try:
        with pytest.raises(RuntimeError, match="lease lost"):
            await _purge(ch)
    finally:
        write_fence.reset(token)
    _weight, copy = ch.sent
    assert copy.startswith("INSERT INTO loom.code_chunks_prefix")


async def test_the_delete_runs_on_its_journal_path(
    twin_configured: None, census_guard: Callable[[Any], None]
) -> None:
    """Fails when the purge's delete runs outside the `code.twin_purge` housekeeping path: the
    guard refuses it, where a server counts a governance bypass and fails its health check."""
    ch = _Statements()
    census_guard(ch)
    assert await _purge(ch) == (12, 5)
    delete = ch.sent[-1]
    assert delete.startswith("DELETE FROM loom.code_chunks_prefix")
    # Outside the path, the guard checks the same statement and refuses it.
    with pytest.raises(governance_journal.GovernanceBypass):
        governance_journal.observe_statement(delete)


def _clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """A manual monotonic clock the purge also sleeps on, with the usual 30 s read and
    300 s DDL deadlines."""
    clock = ManualClock(0.0)
    monkeypatch.setattr(pt_store.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(pt_store, "sleep", clock.async_sleep)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    return clock


async def test_each_statement_ends_by_the_purges_stop(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _clock(monkeypatch)
    ch = _Statements(clock, takes=30.0)
    await _purge(ch, stop_at=350.0)
    # The time left when each is sent, within its deadline: the read's 30 s, the DDL class's
    # 300 s for the copy, then the 290 s left for the delete.
    assert ch.bounds == [30.0, 300.0, 290.0]

    late = _Statements(clock, takes=30.0)
    with pytest.raises(TimeoutError, match="ran out"):
        await _purge(late, stop_at=clock.monotonic() + 50.0)
    # The delete is not sent once the stop has passed.
    assert len(late.sent) == 2


class _Failed(_Statements):
    """Sends each statement once after the check the client runs before each attempt, and
    raises `error` for the one that starts with `kind`, or, with `retried`, raises it into
    the client's retry, which runs its check inside the handler of that error and sends the
    statement again, as `CHClient` does."""

    def __init__(
        self,
        clock: ManualClock,
        takes: float,
        error: Exception,
        *,
        kind: str = "INSERT",
        retried: bool = False,
    ) -> None:
        super().__init__(clock, takes)
        self.error, self.kind, self.retried = error, kind, retried

    async def execute(self, sql: str, params: dict[str, Any], **_: Any) -> None:
        _check_attempt()
        self._send(sql)
        if not sql.startswith(self.kind):
            return
        try:
            raise self.error
        except Exception:
            if not self.retried:
                raise
            _check_attempt()
            self._send(sql)


@pytest.mark.parametrize(
    "kind, sent", [("INSERT", ["SELECT", "INSERT"]), ("DELETE", ["SELECT", "INSERT", "DELETE"])]
)
async def test_the_client_does_not_retry_a_write(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch, kind: str, sent: list[str]
) -> None:
    clock = _clock(monkeypatch)
    error = ConnectionError("peer closed")
    ch = _Failed(clock, takes=10.0, error=error, kind=kind, retried=True)
    with pytest.raises(ConnectionError) as caught:
        await _purge(ch, stop_at=1000.0)
    # The pass reports the one send's error, not the refused retry.
    assert caught.value is error
    assert [sql.split()[0] for sql in ch.sent] == sent


def _wrapped(text: str) -> Exception:
    """The client's own error raised from ClickHouse's, as its 503 for a shared memory
    limit is."""
    e = OverloadedError("ClickHouse is short of memory")
    e.__cause__ = RuntimeError(text)
    return e


def _after_reconnect(text: str) -> Exception:
    """The error of the client's reconnect after a dropped connection, raised while it
    handles the send's."""
    e = RuntimeError(text)
    e.__context__ = ConnectionError("peer closed")
    return e


# The copy is sent 10 s in with the DDL class's 300 s: it writes until 310 s and its tail.
_RUNS_ON = 310.0 + pt_store._SERVER_TAIL_S


@pytest.mark.parametrize("retried", [False, True])
@pytest.mark.parametrize(
    "make",
    [
        # The client gave up on the copy, as a dropped connection does.
        pytest.param(lambda: ConnectionError("peer closed"), id="dropped"),
        # The server's own error for the copy, or the reconnect's after a dropped
        # connection: the error does not say which, so the purge waits for either.
        pytest.param(
            lambda: _wrapped("Code: 241. DB::Exception: Memory limit (total) exceeded"),
            id="memory",
        ),
        pytest.param(
            lambda: RuntimeError("Code: 242. DB::Exception: Table is in readonly mode"),
            id="readonly",
        ),
        pytest.param(
            lambda: _after_reconnect("Code: 202. DB::Exception: Too many simultaneous queries"),
            id="reconnect",
        ),
    ],
)
async def test_a_failed_copy_returns_once_its_bound_has_passed(
    twin_configured: None,
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[[], Exception],
    retried: bool,
) -> None:
    clock = _clock(monkeypatch)
    error = make()
    ch = _Failed(clock, takes=10.0, error=error, retried=retried)
    with pytest.raises(type(error)) as caught:
        await _purge(ch, stop_at=1000.0)
    assert caught.value is error
    assert clock.monotonic() == _RUNS_ON
    # The delete is not sent.
    assert [sql.split()[0] for sql in ch.sent] == ["SELECT", "INSERT"]


async def test_a_copy_refused_before_it_is_sent_returns_at_once(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _clock(monkeypatch)
    checks: list[int] = []

    def fence() -> None:
        # The purge's own check passes; the client's before the copy's attempt refuses.
        checks.append(1)
        if len(checks) > 1:
            raise RuntimeError("lease lost")

    ch = _Failed(clock, takes=10.0, error=ConnectionError("peer closed"))
    token = write_fence.set(fence)
    try:
        with pytest.raises(RuntimeError, match="lease lost"):
            await _purge(ch, stop_at=1000.0)
    finally:
        write_fence.reset(token)
    assert [sql.split()[0] for sql in ch.sent] == ["SELECT"]
    assert clock.monotonic() == 10.0


class _Repo:
    """The state rows and purges the pass step reads and sends, in order."""

    def __init__(self, last: str | None = None, fails: bool = False) -> None:
        self.last, self.fails = last, fails
        self.calls: list[tuple[Any, ...]] = []

    async def get_state_or_none(self, org: str, ns: str, key: str) -> str | None:
        return self.last

    async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
        self.calls.append(("state", org, ns, key, value))

    async def purge_twin(
        self, org: str, ns: str, label: str, cutoff: int, ratio: float, *, stop_at: float
    ) -> tuple[int, int] | None:
        # The seconds its statements have left.
        left = round(stop_at - time.monotonic())
        self.calls.append(("purge", org, ns, label, cutoff, ratio, left))
        if self.fails:
            raise RuntimeError("down")
        return 12, 5


CFG = SimpleNamespace(org="o", namespace="n", label="o/n")
NOW = 1_800_000_000.0


async def _step(
    repo: _Repo,
    monkeypatch: pytest.MonkeyPatch,
    budget_left: float | None = 450.0,
    *,
    left: float | None = 600.0,
) -> CodeIngestResult:
    """The step on a manual clock in a supervised pass `left` seconds before its deadline,
    or in a pass with no deadline, as a refresh's is, when `left` is None; with a budget
    that stops `budget_left` seconds on, or none when `budget_left` is None."""
    clock = ManualClock(NOW)
    monkeypatch.setattr(twin_purge.time, "time", clock.time)
    monkeypatch.setattr(twin_purge.time, "monotonic", clock.monotonic)
    now = clock.monotonic()
    budget = None if budget_left is None else PassBudget(now, now + budget_left)
    result = CodeIngestResult()
    ctx = pass_context.begin("code_ingest")
    try:
        ctx.deadline_at = None if left is None else now + left
        await twin_purge.maybe_purge(repo, CFG, "head", result, budget=budget)
    finally:
        pass_context.clear()
    return result


async def test_the_step_records_its_time_then_purges_each_twin_once_an_interval(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo(last=str(int(NOW) - 7200))
    with caplog.at_level("INFO", logger=twin_purge.__name__):
        assert not (await _step(repo, monkeypatch)).errors
    # Its statements stop halfway through the 150 s the budget leaves before the pass's
    # deadline, 525 s on.
    ratio = settings.code_twin_purge_min_ratio
    assert repo.calls == [
        ("state", "o", "n", "twin_purge", str(int(NOW))),
        ("purge", "o", "n", LABEL, int((NOW - 3600) * 1e9), ratio, 525),
    ]
    assert f"purged twin {LABEL} of o/n: 12 rows over 5 live keys" in caplog.text

    recent = _Repo(last=str(int(NOW) - 60))
    await _step(recent, monkeypatch)
    assert not recent.calls


async def test_a_purge_started_by_the_budgets_stop_leaves_the_pass_half_the_tail(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo()
    # Two seconds before the budget's stop, the purge still has half the deadline's tail.
    await _step(repo, monkeypatch, budget_left=2, left=200)
    (state, purge) = repo.calls
    assert state[0] == "state" and purge[-1] == 101


@pytest.mark.parametrize("left, budget_left", [(None, 450.0), (0.0, 450.0), (600.0, None)])
async def test_a_pass_with_no_deadline_time_left_or_budget_purges_nothing(
    twin_configured: None,
    monkeypatch: pytest.MonkeyPatch,
    left: float | None,
    budget_left: float | None,
) -> None:
    """A refresh's pass has no deadline, and erasure does not wait for a statement it left
    running; at its deadline a pass has no time for one, and with no budget no tail to
    leave the pass."""
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo()
    await _step(repo, monkeypatch, budget_left, left=left)
    assert not repo.calls


@pytest.mark.parametrize("interval, twin", [(0, True), (3600, False)])
async def test_the_step_does_nothing_when_off_or_without_a_twin(
    monkeypatch: pytest.MonkeyPatch, interval: int, twin: bool
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", interval)
    monkeypatch.setattr(settings, "code_vector_tables", _MAP if twin else "")
    vt.reset()
    repo = _Repo()
    try:
        await _step(repo, monkeypatch)
    finally:
        vt.reset()
    assert not repo.calls


async def test_a_failed_purge_is_a_pass_error_and_waits_an_interval(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo(fails=True)
    result = await _step(repo, monkeypatch)
    # The kind only: a ClickHouse error's text carries the statement.
    assert result.errors == ["o/n: twin_purge: RuntimeError"]
    # The time was recorded before the purge, so the next pass does not try again.
    assert repo.calls[0] == ("state", "o", "n", "twin_purge", str(int(NOW)))


@pytest.mark.parametrize(
    "interval, max_pass, accepted",
    [
        (0, 900, True),
        (3599, 900, False),
        (3600, 900, True),
        (3600, 7200, False),
        (7200, 7200, True),
    ],
)
def test_the_interval_is_off_or_at_least_an_hour_and_a_pass(
    interval: int, max_pass: int, accepted: bool
) -> None:
    def load() -> CodeSettings:
        return CodeSettings(
            code_twin_purge_interval_seconds=interval, code_ingest_max_pass_seconds=max_pass
        )

    if accepted:
        assert load().code_twin_purge_interval_seconds == interval
    else:
        with pytest.raises(ValidationError, match="must be 0, or at least 3600"):
            load()


@pytest.mark.parametrize("worker", ["code_embed_recovery", "code_paths_apply"])
def test_the_hour_covers_the_other_chunk_writers_passes(worker: str) -> None:
    assert pass_deadline_seconds(worker) < 3600
