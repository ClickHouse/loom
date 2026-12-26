"""The `copy/documents` row of each document namespace: the index worker's pass counts
every namespace's copy rows once a day, and an embedding rebuild's publication at once.

A defect these fail on: a count written for a derived shadow, which has no copy, or for
an org that takes no work; a row written again when it already says the count; a key
of the row lost to the count other than a walk's; the ready time stamped again on a
row that was already ready; one namespace's failed write costing the others theirs; rows
written one after another, or all at once; a count read every pass, or a failed read
retried every pass or failing the worker's pass.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import org_registry
from server.core.naming import shadow_of
from server.core.vectors.index import build
from server.core.vectors.index import domain as vi
from server.knowledge.app import vector_copy_state as copy_state

MODEL = "fake-ngram-4"


class _World:
    """The counts `copy_repo.copy_namespaces` reads, the copy rows `read_slots` reads,
    and the `ready` rows the pass writes."""

    def __init__(self) -> None:
        self.counts: dict[tuple[str, str], int] = {("o", "docs"): 7, ("o", "notes"): 2}
        self.rows: list[dict[str, Any]] = []
        self.written: list[tuple[str, str, dict[str, Any], tuple[str, ...]]] = []
        self.reads = 0
        self.fail_read: Exception | None = None
        self.fail_write: set[str] = set()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def copy_namespaces(*, model: str, ch: Any = None) -> dict[tuple[str, str], int]:
        assert model == MODEL
        w.reads += 1
        if w.fail_read:
            raise w.fail_read
        return dict(w.counts)

    async def read_slots(spec: Any, slots: list[str], **kw: Any) -> list[dict[str, Any]]:
        assert slots == [copy_state.COPY_SLOT]
        return w.rows

    async def write_ready(
        org: str, ns: str, detail: dict[str, Any], *, actor: str, stamp: tuple[str, ...] = ()
    ) -> None:
        if ns in w.fail_write:
            raise RuntimeError("refused")
        w.written.append((org, ns, dict(detail), stamp))

    class _Embedder:
        model_name = MODEL

    async def nothing_refused() -> list[str]:
        return []

    monkeypatch.setattr(copy_state.copy_repo, "copy_namespaces", copy_namespaces)
    monkeypatch.setattr(copy_state.index_state, "read_slots", read_slots)
    monkeypatch.setattr(copy_state, "write_ready", write_ready)
    monkeypatch.setattr(copy_state, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(org_registry, "work_refused", nothing_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    copy_state.reset()
    return w


def _after(refused: list[str] | None = None) -> build.AfterPass:
    return build.AfterPass(states=[], started=0.0, refused=refused, flights=None)  # type: ignore[arg-type]


def test_a_count_keeps_every_key_but_a_walks_and_is_none_when_the_row_says_it() -> None:
    detail = {"model": MODEL, "copied": 7, "total": 7, "generation": 3, "phase": "walk"}
    assert copy_state.counted(vi.READY, detail, model=MODEL, rows=7) == {}
    assert copy_state.counted(vi.READY, detail, model=MODEL, rows=8) == {
        "model": MODEL,
        "copied": 8,
        "total": 8,
        "generation": 3,
    }
    assert copy_state.counted(vi.READY, detail, model="other", rows=7)["model"] == "other"
    assert copy_state.counted(vi.BACKFILLING, detail, model=MODEL, rows=7)["total"] == 7


async def test_the_pass_writes_each_namespace_its_count_once_a_day(world: _World) -> None:
    assert await copy_state.run_once(_after([])) == {"copy.counted": 2}
    assert world.written == [
        ("o", "docs", {"model": MODEL, "copied": 7, "total": 7}, (vi.READY_AT,)),
        ("o", "notes", {"model": MODEL, "copied": 2, "total": 2}, (vi.READY_AT,)),
    ]
    assert await copy_state.run_once(_after([])) == {} and world.reads == 1


async def test_a_pass_whose_orgs_are_unread_counts_nothing(world: _World) -> None:
    assert await copy_state.run_once(_after(None)) == {}
    assert world.reads == 0


async def test_a_shadow_and_an_org_that_takes_no_work_get_no_row(world: _World) -> None:
    world.counts[("o", shadow_of("docs"))] = 4
    world.counts[("held", "docs")] = 5
    assert await copy_state.run_once(_after(["held"])) == {"copy.counted": 2}
    assert [(org, ns) for org, ns, _, _ in world.written] == [("o", "docs"), ("o", "notes")]


async def test_a_row_of_the_count_is_left_and_a_ready_one_keeps_its_time(world: _World) -> None:
    world.rows = [
        {
            "org": "o",
            "namespace": "docs",
            "value": vi.READY,
            "detail": {"model": MODEL, "copied": 7, "total": 7},
        },
        {
            "org": "o",
            "namespace": "notes",
            "value": vi.READY,
            "detail": {"model": MODEL, "copied": 1, "total": 1, "generation": 2},
        },
    ]
    assert await copy_state.run_once(_after([])) == {"copy.counted": 1}
    assert world.written == [
        ("o", "notes", {"model": MODEL, "copied": 2, "total": 2, "generation": 2}, ()),
    ]


async def test_one_failed_write_costs_no_other_namespace_its_row(world: _World) -> None:
    world.fail_write = {"docs"}
    assert await copy_state.run_once(_after([])) == {"copy.failed": 1, "copy.counted": 1}
    assert [ns for _, ns, _, _ in world.written] == ["notes"]


async def test_an_unread_count_is_tried_again_after_its_retry_wait(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(copy_state.time, "monotonic", lambda: now[0])
    world.fail_read = RuntimeError("timeout")
    assert await copy_state.run_once(_after([])) == {}
    now[0] += copy_state.COUNT_RETRY_SECONDS - 1
    assert await copy_state.run_once(_after([])) == {} and world.reads == 1
    world.fail_read = None
    now[0] += 1
    assert await copy_state.run_once(_after([])) == {"copy.counted": 2}
    now[0] += copy_state.COUNT_SECONDS - 1
    assert await copy_state.run_once(_after([])) == {} and world.reads == 2


async def test_a_publication_counts_its_model_at_once(world: _World) -> None:
    assert await copy_state.run_once(_after([])) == {"copy.counted": 2}
    world.rows = []
    world.counts[("o", "docs")] = 9
    assert await copy_state.recount(MODEL) == {"copy.counted": 2}
    assert world.reads == 2 and world.written[-2][2]["total"] == 9


async def test_a_count_writes_a_bounded_number_of_rows_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.counts = {("o", f"ns{i:02d}"): 1 for i in range(3 * copy_state.WRITES_AT_ONCE)}
    open_now, most = [0], [0]

    async def write_ready(
        org: str, ns: str, detail: dict[str, Any], *, actor: str, stamp: tuple[str, ...] = ()
    ) -> None:
        open_now[0] += 1
        most[0] = max(most[0], open_now[0])
        await asyncio.sleep(0)
        open_now[0] -= 1
        world.written.append((org, ns, dict(detail), stamp))

    monkeypatch.setattr(copy_state, "write_ready", write_ready)
    assert await copy_state.recount(MODEL) == {"copy.counted": len(world.counts)}
    assert most[0] == copy_state.WRITES_AT_ONCE
    assert sorted(ns for _, ns, _, _ in world.written) == sorted(n for _, n in world.counts)


class _Ledger:
    def __init__(self, n: int) -> None:
        self.n = n

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert "_chunk_vectors_in_copy.sql" in sql and "FROM loom._migrations FINAL" in sql
        return {"n": self.n}


@pytest.mark.parametrize(("n", "whole"), [(0, False), (1, True)])
async def test_the_copies_are_whole_once_the_ledger_records_the_migration(
    n: int, whole: bool
) -> None:
    assert await copy_state.copies_whole(ch=_Ledger(n)) is whole
