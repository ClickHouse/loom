"""A backfill that writes the first watermark moves a `queued` entry on.

`code.repo.add` sets the stage `queued` and the worker's first-build slices move it. A
namespace a backfill indexed first has a watermark, so no slice runs and
`maybe_finish_embedding` ignores `queued`: the backfill writes the stage itself, by the
rule the slices end on. An entry in any other stage keeps the stage its writer set.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.domain.index.state import STAGE_KEY
from tests.unit.test_cli_backfill_second_pass import _backfill, _harness


def _coverage(store: Any, embeddable: int, embedded: int) -> None:
    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        return embeddable, embedded

    store.chunk_embed_coverage = _embed_coverage


def test_a_queued_entry_leaves_queued_when_the_backfill_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "ready"


def test_a_queued_entry_with_vectors_missing_goes_to_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=0)
    assert _backfill() == 0
    assert store.state[STAGE_KEY] == "embedding"


@pytest.mark.parametrize("stage", ["cloning", "indexing", "embedding", "ready", "failed", ""])
def test_an_entry_in_another_stage_is_not_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, stage: str
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    if stage:
        store.state[STAGE_KEY] = stage
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state.get(STAGE_KEY, "") == stage


@pytest.mark.parametrize(
    "run",
    [{"paths_file": "repair.txt"}, {"embedding_model_suffix": "-twin"}],
    ids=["repair", "twin"],
)
def test_a_run_that_writes_no_watermark_leaves_queued_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, run: dict[str, Any]
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    if "paths_file" in run:
        (tmp_path / "repair.txt").write_text("a.py\n")
        run = {"paths_file": str(tmp_path / "repair.txt")}
    assert _backfill(**run) == 0
    assert store.state[STAGE_KEY] == "queued"


def _sample_of_two_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkout holds a.py and b.py; `--limit` cuts the listing as the real one does."""
    from server.cli import code_backfill

    async def _paths(_cfg: Any, args: Any, _head: str) -> tuple[list[str], list[str] | None]:
        paths = ["a.py", "b.py"]
        return (paths[: args.limit], None) if args.limit else (paths, list(paths))

    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)


def test_a_limited_first_backfill_writes_no_watermark_and_leaves_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state[STAGE_KEY] = "queued"
    # the one indexed file has no embeddable chunk: coverage reads as complete
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert plan["batches"] == ["a.py"]
    assert not store.state.get("git_head")
    assert store.state[STAGE_KEY] == "queued"


def test_a_limited_backfill_of_an_indexed_entry_keeps_its_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "queued"


def test_the_coverage_is_read_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.core.ch import sequential_reads_active

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    seen: list[bool] = []

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        seen.append(sequential_reads_active())
        return 10, 10

    store.chunk_embed_coverage = _embed_coverage
    assert _backfill() == 0
    assert seen == [True]


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_worker_pass_settles_the_stage_a_failed_coverage_read_left_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    from server.code.app.index.bootstrap import maybe_finish_embedding
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    reads = 0

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("replica unavailable")
        return 10, embedded

    store.chunk_embed_coverage = _embed_coverage
    with pytest.raises(RuntimeError, match="replica unavailable"):
        _backfill()
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "queued"

    cfg = repo_config(org="acme", namespace="code-x", git_dir="/nowhere.git", path_prefixes=())
    assert asyncio.run(maybe_finish_embedding(cfg, store)) == stage
    assert store.state[STAGE_KEY] == stage
