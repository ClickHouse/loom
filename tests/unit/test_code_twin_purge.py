"""The ingest pass's purge of a namespace's prefix twin.

On clickhouse-local, the purge leaves one row per key the twin and `loom.code_chunks` both
serve and the rows written since its cutoff, every column of a kept row as it was, and
another namespace's rows; a key the twin serves and the index dropped goes, and below the
ratio nothing is written. On fakes, the pass step records its time before it purges, runs
once an interval per namespace, and reports a failed purge as a pass error. The interval
setting refuses a value shorter than a pass."""

from __future__ import annotations

import json
import time
import uuid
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
from server.core.ch import statement_timeout_var
from server.core.vectors import code_tables as vt
from server.settings import settings
from server.settings.catalog import CodeSettings
from server.workers.registry import DEADLINE_CAP_SECONDS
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


@local_only
async def test_the_purge_leaves_one_row_per_served_key_and_the_rows_since_its_cutoff(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    served = await ch.query_all(SERVED, {"ns": "n"})
    other = await ch.query_all(STORED, {"ns": "other"})

    assert await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 1.5) == (12, 5)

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
    assert await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF + 10, 1.5) is None
    assert _stored(await ch.query_all(STORED, {"ns": "n"})) == stored


@local_only
async def test_below_the_ratio_the_purge_writes_nothing(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    stored = await ch.query_all(STORED, {"ns": "n"})
    # 12 rows over 5 live keys
    assert await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 3.0) is None
    assert await ch.query_all(STORED, {"ns": "n"}) == stored


async def test_the_purge_refuses_a_label_that_is_not_a_twin(twin_configured: None) -> None:
    with pytest.raises(ValueError, match="not a configured prefix twin"):
        await CodeRepo(SimpleNamespace()).purge_twin("o", "n", BASE, 1, 1.5)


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
    """The statements a purge sends, over a twin heavy enough to purge."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int]:
        return {"rows": 12, "live": 5}

    async def execute(self, sql: str, params: dict[str, Any], **_: Any) -> None:
        self.sent.append(sql)


async def test_the_copy_keeps_the_keys_the_base_labels_own_table_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = f'"{BASE}": {{"table": "loom.code_chunks_large", "dim": 3072}}'
    monkeypatch.setattr(settings, "code_vector_tables", _MAP[:-1] + ", " + own + "}")
    vt.reset()
    ch = _Statements()
    try:
        assert await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 1.5) == (12, 5)
    finally:
        vt.reset()
    copy, delete = ch.sent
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
            await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 1.5)
    finally:
        write_fence.reset(token)
    (copy,) = ch.sent
    assert copy.startswith("INSERT INTO loom.code_chunks_prefix")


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
        self, org: str, ns: str, label: str, cutoff: int, ratio: float
    ) -> tuple[int, int] | None:
        # The deadline its statements run under.
        self.calls.append(("purge", org, ns, label, cutoff, ratio, statement_timeout_var.get()))
        if self.fails:
            raise RuntimeError("down")
        return 12, 5


CFG = SimpleNamespace(org="o", namespace="n", label="o/n")
NOW = 1_800_000_000.0


async def _step(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, budget: PassBudget | None = None
) -> CodeIngestResult:
    monkeypatch.setattr(twin_purge.time, "time", ManualClock(NOW).time)
    result = CodeIngestResult()
    await twin_purge.maybe_purge(repo, CFG, "head", result, budget=budget)
    return result


async def test_the_step_records_its_time_then_purges_each_twin_once_an_interval(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo(last=str(int(NOW) - 7200))
    with caplog.at_level("INFO", logger=twin_purge.__name__):
        assert not (await _step(repo, monkeypatch)).errors
    ratio, deadline = settings.code_twin_purge_min_ratio, settings.code_compaction_timeout_s
    assert repo.calls == [
        ("state", "o", "n", "twin_purge", str(int(NOW))),
        ("purge", "o", "n", LABEL, int((NOW - 3600) * 1e9), ratio, deadline),
    ]
    assert f"purged twin {LABEL} of o/n: 12 rows over 5 live keys" in caplog.text

    recent = _Repo(last=str(int(NOW) - 60))
    await _step(recent, monkeypatch)
    assert not recent.calls


async def test_the_statements_end_by_the_pass_budgets_stop(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    started = time.monotonic()
    repo = _Repo()
    await _step(repo, monkeypatch, PassBudget(started, started + 100))
    (state, purge) = repo.calls
    assert state[0] == "state" and 0 < purge[-1] <= 100
    # A budget already spent leaves the purge, and its time, to a later pass.
    spent = _Repo()
    await _step(spent, monkeypatch, PassBudget(started, started - 1))
    assert not spent.calls


@pytest.mark.parametrize("interval, twin", [(0, True), (3600, False)])
async def test_the_step_does_nothing_when_off_or_without_a_twin(
    monkeypatch: pytest.MonkeyPatch, interval: int, twin: bool
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", interval)
    monkeypatch.setattr(settings, "code_vector_tables", _MAP if twin else "")
    vt.reset()
    repo = _Repo()
    await _step(repo, monkeypatch)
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
    # The hour covers the other chunk writers, which stop at the supervisor's cap.
    assert DEADLINE_CAP_SECONDS < 3600
