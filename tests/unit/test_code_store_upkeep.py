"""What keeps a repository's store: the ingest pass runs the daily freeing, the freeing's two
maps leave with the repositories and branches they name, and a store's vectors republish the
counts of the branches that read it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import ingest_pass, store_sweep
from server.code.domain.index import repos
from server.code.store.index import CodeRepo, content_store
from server.code.workers import embed_recovery

STORE = "crs-0123456789abcdef01234567"


async def test_the_ingest_pass_runs_the_daily_freeing_and_a_single_entry_refresh_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = AsyncMock()
    monkeypatch.setattr(store_sweep, "sweep_when_due", sweep)
    monkeypatch.setattr(ingest_pass, "_run", AsyncMock())
    monkeypatch.setattr(ingest_pass, "_record_tier_health", AsyncMock())

    await ingest_pass.run_pass()
    assert sweep.await_count == 1

    await ingest_pass.run_pass("org", "code-x")
    assert sweep.await_count == 1, "a code.refresh of one entry frees nothing"


async def test_a_branch_that_left_the_registry_is_forgotten_by_the_freeing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "org": "o",
            "namespace": "kept",
            "repo": "r/x",
            "active": True,
            "content_store": "",
            "pinned": True,
        }
    ]

    async def registry_rows(self: Any) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    monkeypatch.setattr(store_sweep, "_own_since", {("o", "kept"): 1.0, ("o", "gone"): 1.0})

    await store_sweep._dropped(None, "o", STORE)

    assert set(store_sweep._own_since) == {("o", "kept")}


async def test_the_store_of_a_repository_that_left_the_registry_is_forgotten_by_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = SimpleNamespace(org="o", repo="r/x")
    kept = ("o", store_sweep.content_stores.store_namespace("o", "r/x"))
    monkeypatch.setattr(repos, "registry_repos", lambda: [listed])
    monkeypatch.setattr(store_sweep, "free_store", AsyncMock(return_value=0))
    monkeypatch.setattr(store_sweep, "_freed", {kept: 0.0, ("o", "crs-" + "1" * 24): 0.0})

    await store_sweep.sweep_when_due()

    assert set(store_sweep._freed) == {kept}


def test_vectors_written_to_a_store_republish_the_branches_that_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = SimpleNamespace(org="o", namespace="a", content_store=STORE)
    b = SimpleNamespace(org="o", namespace="b", content_store=STORE)
    own = SimpleNamespace(org="o", namespace="own", content_store="")
    monkeypatch.setattr(repos, "configured_repos", lambda: [a, b, own])

    landed = embed_recovery._branches_of({("o", STORE), ("o", "own")})

    assert landed == {("o", "a"), ("o", "b"), ("o", "own")}


async def test_a_replacement_row_goes_to_the_store_only_when_a_member_row_names_its_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    leased: list[str] = []

    @asynccontextmanager
    async def lease(kind: str, org: str, namespace: str) -> Any:
        leased.append(f"{kind}:{namespace}")
        yield

    monkeypatch.setattr("server.code.app.index.entry_lock.pass_lease", lease)
    named = {"embedding_model": "m", "chunk_id": "1"}

    async def named_rows(repo: Any, org: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in rows if r["chunk_id"] == "1"]

    monkeypatch.setattr(content_store, "named_rows", named_rows)
    written: list[list[dict[str, Any]]] = []

    class _Repo:
        async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
            written.append(rows)

    own = {"org": "o", "namespace": "a", "chunk_id": "9"}
    kept = {"org": "o", "namespace": STORE, **named}
    erased = {"org": "o", "namespace": STORE, "embedding_model": "m", "chunk_id": "2"}

    await embed_recovery._insert_replacements(_Repo(), "code_chunks", [own, kept, erased])

    assert written == [[own], [kept]]
    assert leased == [f"code_store:{STORE}"]


async def test_the_registry_is_read_again_once_the_pass_holds_its_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin that finished since the pass chose its entries routes their writes to the
    branch's own rows: the snapshot that routes them is read after the leases are taken, which
    a pin holds while it copies."""
    from server.code.app.index import repo_registry
    from server.core import leases

    order: list[str] = []

    async def take(name: str, **_: Any) -> Any:
        order.append("lease")
        return SimpleNamespace(name=name)

    async def refresh(*, force: bool = False, **_: Any) -> list[Any]:
        order.append(f"registry:{force}")
        return []

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(repo_registry, "refresh_db_repos", refresh)
    cfg = SimpleNamespace(org="o", namespace="n", label="o/n")

    async with ingest_pass._refresh_leases([cfg], SimpleNamespace(errors=[])) as leased:
        assert list(leased) == [("o", "n")]

    assert order == ["lease", "registry:True"]
