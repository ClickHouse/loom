"""The server's page step and the source worker's copy of it ask a failing page again at
the same sizes after the same pauses, and bound the claim's values as the settings do."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from types import ModuleType

import annotated_types
import pytest
from pydantic import BaseModel

from server.clients import page_step
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerTurn
from server.settings import Settings

# The worker package is not installed beside the server's unit tests: it is imported from
# its directory, and needs nothing the server's environment lacks.
_WORKER = Path(__file__).resolve().parents[2] / "source_worker"


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(_WORKER))
    return importlib.import_module("loom_source_worker.page_step")


def _server_steps(
    monkeypatch: pytest.MonkeyPatch, size: int, floor: int, retries: int
) -> tuple[list[int], list[float]]:
    sizes: list[int] = []
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    async def failing(asked: int) -> None:
        sizes.append(asked)
        raise OSError("no answer")

    monkeypatch.setattr(page_step, "_sleep", sleep)
    monkeypatch.setattr(page_step, "_clock", lambda: 0.0)
    policy = page_step.StepPolicy(floor=floor, retries=retries)
    with pytest.raises(page_step.PageStuck):
        asyncio.run(
            page_step.fetch_stepping(
                failing, size=size, policy=policy, position="p", transient=lambda e: True
            )
        )
    return sizes, pauses


def _worker_steps(
    worker: ModuleType, size: int, floor: int, retries: int
) -> tuple[list[int], list[float]]:
    sizes: list[int] = []
    pauses: list[float] = []
    errors = importlib.import_module("loom_source_worker.sync_types")

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    async def failing(asked: int) -> None:
        sizes.append(asked)
        raise errors.ReaderError("upstream_unavailable")

    step = worker.PageStep(floor, retries)
    with pytest.raises(errors.ReaderError):
        asyncio.run(
            worker.call_stepping(
                failing, size=size, step=step, deadline=1e9, clock=lambda: 0.0, sleep=sleep
            )
        )
    return sizes, pauses


@pytest.mark.parametrize(
    ("size", "floor", "retries"),
    [(100, 1, 6), (100, 1, 10), (100, 12, 6), (1000, 1, 10), (7, 7, 3), (5, 10, 2), (64, 1, 0)],
)
def test_both_copies_step_through_the_same_sizes_and_pauses(
    monkeypatch: pytest.MonkeyPatch, worker: ModuleType, size: int, floor: int, retries: int
) -> None:
    """Fails when the worker's copy of the page step asks a failing page at another
    size, after another pause, or another number of times than the server's."""
    server = _server_steps(monkeypatch, size, floor, retries)
    assert _worker_steps(worker, size, floor, retries) == server
    assert worker.MAX_PAUSE_S == page_step.MAX_PAUSE_S


def _bounds(model: type[BaseModel], field: str) -> tuple[int, int]:
    """The least and the greatest value `model` admits for `field`."""
    metadata = model.model_fields[field].metadata
    low = next(m.ge for m in metadata if isinstance(m, annotated_types.Ge))
    high = next(m.le for m in metadata if isinstance(m, annotated_types.Le))
    return low, high


@pytest.mark.parametrize(
    ("key", "field"),
    [("page_size_floor", "knowledge_page_size_floor"), ("page_retries", "knowledge_page_retries")],
)
def test_the_claim_is_bounded_as_the_settings_are(worker: ModuleType, key: str, field: str) -> None:
    """Fails when the claim or the worker admits a floor or a retry count the settings
    refuse, or the worker refuses one they admit: a claim the server sends would ask no
    failing page again."""
    low, high = _bounds(Settings, field)
    assert _bounds(KnowledgeSourceWorkerTurn, key) == (low, high)
    for value in (low, high):
        claim = {"page_size_floor": 2, "page_retries": 1, key: value}
        step = worker.PageStep.from_claim(claim)
        assert (step.floor, step.retries) == (claim["page_size_floor"], claim["page_retries"])
    for value in (low - 1, high + 1):
        claim = {"page_size_floor": 2, "page_retries": 1, key: value}
        assert worker.PageStep.from_claim(claim) == worker.PageStep()
