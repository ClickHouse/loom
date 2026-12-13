"""A backfill that writes the first watermark moves a `queued` entry on.

`code.repo.add` sets the stage `queued` and the worker's first-build slices move it. A
namespace a backfill indexed first has a watermark, so no slice runs and
`maybe_finish_embedding` ignores `queued`: the backfill writes the stage itself, by the
rule the slices end on. An entry in any other stage keeps the stage its writer set.
"""

from __future__ import annotations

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
