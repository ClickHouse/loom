"""The ingest pass's purge of a namespace's prefix twin.

On clickhouse-local, the purge leaves one row per live key and the rows written since its
cutoff, FINAL answers as it did, and another namespace keeps its rows; below the ratio it
writes nothing. On fakes, the pass step runs once an interval per namespace, and a failed
purge is a pass error that leaves the time of the last one as it was."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import twin_purge
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.store.index import CodeRepo
from server.code.store.index import prefix_twin as pt_store
from server.core.vectors import code_tables as vt
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

LABEL = "prefix:2:text-embedding-3-large"
_MAP = f'{{"{LABEL}": {{"table": "loom.code_chunks_prefix", "dim": 2}}}}'
CUTOFF = 1_000
local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def twin_configured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_vector_tables", _MAP)
    vt.reset()
    yield
    vt.reset()


def _row(chunk: str, version: int, *, dead: bool = False, ns: str = "n") -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": ns,
        "embedding_model": LABEL,
        "path": f"src/{chunk}.py",
        "chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, chunk)),
        "scope": f"v{version}",
        "embedding": [0.6, 0.8],
        "embedding_dim": 2,
        "tombstoned_at": "1970-01-02 00:00:00" if dead else None,
        "version": version,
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
    _row("kept", 100, ns="other"),
    _row("kept", 200, ns="other"),
]
SERVED = (
    "SELECT path, scope, embedding FROM loom.code_chunks_prefix FINAL "
    "WHERE namespace = {ns:String} AND tombstoned_at IS NULL ORDER BY path"
)
STORED = (
    "SELECT path, version, tombstoned_at IS NOT NULL AS dead FROM loom.code_chunks_prefix "
    "WHERE namespace = {ns:String} ORDER BY path, version"
)


async def _twin(path: Path) -> KeptCH:
    ch = KeptCH(path, ddl("code_chunks_prefix"))
    for row in ROWS:
        await ch.insert("loom.code_chunks_prefix", [row])
    return ch


def _stored(rows: list[dict[str, Any]]) -> list[tuple[str, int, bool]]:
    return [(r["path"], int(r["version"]), bool(r["dead"])) for r in rows]


@local_only
async def test_the_purge_leaves_one_row_per_live_key_and_the_rows_since_its_cutoff(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    served = await ch.query_all(SERVED, {"ns": "n"})
    other = await ch.query_all(STORED, {"ns": "other"})

    assert await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 1.5)

    assert await ch.query_all(SERVED, {"ns": "n"}) == served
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
    assert not await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF + 10, 1.5)
    assert _stored(await ch.query_all(STORED, {"ns": "n"})) == stored


@local_only
async def test_below_the_ratio_the_purge_writes_nothing(
    twin_configured: None, tmp_path: Path
) -> None:
    ch = await _twin(tmp_path)
    stored = await ch.query_all(STORED, {"ns": "n"})
    # 11 rows over 4 live keys
    assert not await CodeRepo(ch).purge_twin("o", "n", LABEL, CUTOFF, 3.0)
    assert await ch.query_all(STORED, {"ns": "n"}) == stored


async def test_the_purge_refuses_a_label_that_is_not_a_twin(twin_configured: None) -> None:
    with pytest.raises(ValueError, match="not a configured prefix twin"):
        await CodeRepo(SimpleNamespace()).purge_twin("o", "n", "text-embedding-3-large", 1, 1.5)


def test_the_copy_names_every_twin_column_once_and_aliases_none() -> None:
    copy, delete = pt_store.purge_sql("loom.code_chunks_prefix")
    cols = copy.split("(", 1)[1].split(")", 1)[0].split(", ")
    select = copy.split("\nSELECT ", 1)[1].split("\nFROM", 1)[0].split(", ")
    assert len(cols) == len(select)
    assert select[cols.index("version")] == "{cutoff:UInt64} + 1"
    assert " AS " not in copy
    assert "lightweight_deletes_sync = 0" in delete and "SELECT" not in delete


class _Repo:
    """The state rows and purges the pass step reads and sends."""

    def __init__(self, last: str | None = None, fails: bool = False) -> None:
        self.last, self.fails = last, fails
        self.purges: list[tuple[str, str, str, int, float]] = []
        self.states: list[tuple[str, str, str, str]] = []

    async def get_state_or_none(self, org: str, ns: str, key: str) -> str | None:
        return self.last

    async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
        self.states.append((org, ns, key, value))

    async def purge_twin(self, org: str, ns: str, label: str, cutoff: int, ratio: float) -> bool:
        if self.fails:
            raise RuntimeError("down")
        self.purges.append((org, ns, label, cutoff, ratio))
        return True


CFG = SimpleNamespace(org="o", namespace="n", label="o/n")


async def _step(repo: _Repo) -> CodeIngestResult:
    result = CodeIngestResult()
    await twin_purge.maybe_purge(repo, CFG, "head", result)
    return result


async def test_the_step_purges_each_twin_once_an_interval(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    before = time.time_ns()
    repo = _Repo(last=str(int(time.time()) - 7200))
    assert not (await _step(repo)).errors
    ((org, ns, label, cutoff, ratio),) = repo.purges
    assert (org, ns, label, ratio) == ("o", "n", LABEL, settings.code_compact_min_ratio)
    assert before - 3600 * 10**9 <= cutoff <= time.time_ns() - 3600 * 10**9
    assert [state[:3] for state in repo.states] == [("o", "n", "twin_purge")]

    recent = _Repo(last=str(int(time.time()) - 60))
    await _step(recent)
    assert not recent.purges and not recent.states


@pytest.mark.parametrize("interval, twin", [(0, True), (3600, False)])
async def test_the_step_does_nothing_when_off_or_without_a_twin(
    monkeypatch: pytest.MonkeyPatch, interval: int, twin: bool
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", interval)
    monkeypatch.setattr(settings, "code_vector_tables", _MAP if twin else "")
    vt.reset()
    repo = _Repo()
    await _step(repo)
    vt.reset()
    assert not repo.purges and not repo.states


async def test_a_failed_purge_is_a_pass_error_and_keeps_the_last_time(
    twin_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_twin_purge_interval_seconds", 3600)
    repo = _Repo(fails=True)
    result = await _step(repo)
    assert result.errors == ["o/n: twin_purge: RuntimeError: down"]
    assert not repo.states
