"""What keeps a repository's store: the ingest pass runs the daily freeing, the freeing's two
maps leave with the repositories and branches they name, and a store's vectors republish the
counts of the branches that read it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import entry_lock, ingest_pass, store_fill, store_sweep
from server.code.app.index.entry_lock import EntryLockHeld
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


async def test_a_store_that_was_held_or_failed_is_tried_again_on_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = ("o", "crs-" + "1" * 24)
    failed = ("o", "crs-" + "2" * 24)
    listed = AsyncMock(return_value=[held, failed])
    outcomes = {held: [EntryLockHeld("o", "s", "p"), 0], failed: [RuntimeError("x"), 0]}

    async def free_store(org: str, store: str) -> int:
        out = outcomes[(org, store)].pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(store_sweep, "held_stores", listed)
    monkeypatch.setattr(store_sweep, "free_store", free_store)
    monkeypatch.setattr(store_sweep, "_listed_at", -store_sweep._DAY_S)
    monkeypatch.setattr(store_sweep, "_due", [])
    monkeypatch.setattr(store_sweep.ch_core, "get_client", lambda: None)

    await store_sweep.sweep_when_due()
    assert store_sweep._due == [held, failed]
    await store_sweep.sweep_when_due()

    assert store_sweep._due == []
    assert listed.await_count == 1, "the listing is read once a day, not at each pass"


async def test_vectors_written_to_a_store_republish_the_branches_that_name_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch whose chunks are all embedded does not count as landed for the vectors of
    another's, and a stub that no branch names counts for none."""
    a = SimpleNamespace(org="o", namespace="a", content_store=STORE, embed_exclude=())
    b = SimpleNamespace(org="o", namespace="b", content_store=STORE, embed_exclude=())
    own = SimpleNamespace(org="o", namespace="own", content_store="", embed_exclude=())
    erased = SimpleNamespace(org="o", namespace="erased", content_store=STORE, embed_exclude=())
    monkeypatch.setattr(repos, "configured_repos", lambda: [a, b, own, erased])
    monkeypatch.setattr(store_fill, "store_of", lambda cfg: STORE if cfg is own else "")

    async def being_erased(org: str, ns: str) -> bool:
        return ns == "erased"

    monkeypatch.setattr(embed_recovery.erasing, "being_erased", being_erased)
    asked: list[Any] = []

    async def naming_branches(
        repo: Any, org: str, rows: list[dict[str, Any]], branches: Any
    ) -> dict[str, set[str]]:
        asked.append(sorted(branches))
        return {"1": {"b"}, "2": {"b", "own"}}

    monkeypatch.setattr(content_store, "naming_branches", naming_branches)
    rows = [
        {"embedding_model": "m", "path": "a.py", "chunk_id": "1", "embedding_dim": 3},
        {"embedding_model": "m", "path": "a.py", "chunk_id": "2", "embedding_dim": 0},
        {"embedding_model": "m", "path": "a.py", "chunk_id": "3", "embedding_dim": 3},
    ]

    kept, branches = await embed_recovery._named(None, "o", STORE, rows)

    assert asked == [["a", "b", "own"]], "the branches not being erased, the held index with them"
    assert kept == rows[:2], "a chunk no eligible branch names is dropped"
    assert branches == {"b"}, "the branches that name a vector, not a stub"


async def test_a_store_stub_is_embedded_when_one_branch_that_names_it_embeds_its_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`excl` leaves `test_x.py` unembedded and wrote its stub with the marker; `plain` names the
    same chunk and embeds it, so the recovery sends it whatever marker the store's row carries.
    A stub only `excl` names is not sent."""
    excl = SimpleNamespace(
        org="o", namespace="excl", content_store=STORE, embed_exclude=("test_*.py",)
    )
    plain = SimpleNamespace(org="o", namespace="plain", content_store=STORE, embed_exclude=())
    monkeypatch.setattr(repos, "configured_repos", lambda: [excl, plain])
    monkeypatch.setattr(embed_recovery.erasing, "being_erased", AsyncMock(return_value=False))

    async def naming_branches(
        repo: Any, org: str, rows: list[dict[str, Any]], branches: Any
    ) -> dict[str, set[str]]:
        return {"1": {"excl", "plain"}, "2": {"excl"}}

    monkeypatch.setattr(content_store, "naming_branches", naming_branches)
    marker = "unembedded by design: reference (embed_exclude)"
    rows = [
        {"path": "pkg/test_x.py", "chunk_id": "1", "embedding_dim": 0, "embed_last_error": marker},
        {"path": "pkg/test_y.py", "chunk_id": "2", "embedding_dim": 0, "embed_last_error": marker},
    ]

    kept, _branches = await embed_recovery._named(None, "o", STORE, rows)

    assert kept == rows[:1]


async def test_a_replacement_row_goes_to_the_store_only_when_a_member_row_names_its_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    leased: list[str] = []

    async def take_claim(org: str, namespace: str, name: str, **_: Any) -> Any:
        leased.append(name)
        return object()

    @asynccontextmanager
    async def holding(lease: Any) -> Any:
        yield

    monkeypatch.setattr("server.code.app.index.entry_lock.take_claim", take_claim)
    monkeypatch.setattr("server.code.app.index.entry_lock.holding", holding)
    named = {"embedding_model": "m", "chunk_id": "1"}

    async def named_in_store(
        repo: Any, org: str, store: str, rows: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], set[str]]:
        return [r for r in rows if r["chunk_id"] == "1"], {"b"}

    monkeypatch.setattr(embed_recovery, "_named", named_in_store)
    written: list[list[dict[str, Any]]] = []

    class _Repo:
        async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
            written.append(rows)

    own = {"org": "o", "namespace": "a", "chunk_id": "9"}
    kept = {"org": "o", "namespace": STORE, **named}
    erased = {"org": "o", "namespace": STORE, "embedding_model": "m", "chunk_id": "2"}

    inserted = await embed_recovery._insert_replacements(
        _Repo(), "code_chunks", [own, kept, erased]
    )
    unnamed = inserted.unnamed

    assert written == [[own], [kept]]
    assert unnamed == [erased], "a row no branch names is not written, and is not counted"
    assert leased == [entry_lock.pass_lease_name("code_store", "o", STORE)]
    assert inserted.landed == {("o", "b")}, "the branch that names the vector, no other"


def _shared(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An entry that shares its repository's store, by the snapshot."""
    monkeypatch.setitem(repos._content_stores, ("o", "n"), STORE)
    return SimpleNamespace(
        org="o",
        namespace="n",
        label="o/n",
        repo="r/x",
        content_store=STORE,
        pinned=False,
        classification="standard",
    )


def _registry(monkeypatch: pytest.MonkeyPatch, order: list[str], *, readable: bool = True) -> None:
    """The registry's strict read: `refresh_db_repos(strict=True)` raises when it cannot read."""
    from server.code.app.index import repo_registry

    async def refresh(*, force: bool = False, strict: bool = False, **_: Any) -> list[Any]:
        order.append(f"registry:{force}:{strict}")
        if strict and not readable:
            raise RuntimeError("ClickHouse is down")
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", refresh)


def _leases(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    from server.core import leases

    async def take(name: str, **_: Any) -> Any:
        order.append("lease")
        return SimpleNamespace(name=name)

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(leases, "release_shielded", AsyncMock())


@pytest.mark.parametrize("readable", [True, False], ids=["read", "unread"])
async def test_the_registry_is_read_again_once_the_pass_holds_its_leases(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    """A pin that finished since the pass chose its entries routes their writes to the
    branch's own rows: the snapshot that routes them is read after the leases are taken, which
    a pin holds while it copies, and an entry whose registry could not be read is served by
    no write: it waits for the next pass."""
    order: list[str] = []
    _leases(monkeypatch, order)
    _registry(monkeypatch, order, readable=readable)
    cfg = _shared(monkeypatch)
    result = SimpleNamespace(errors=[], tier_failed=lambda *a: order.append("failed"))

    async with ingest_pass._refresh_leases([cfg], result) as leased:
        assert list(leased) == ([("o", "n")] if readable else [])

    assert order == ["lease", "registry:True:True", *([] if readable else ["failed"])]
    assert bool(result.errors) is not readable


@pytest.mark.parametrize("pg_mode", [True, False], ids=["postgres", "clickhouse"])
@pytest.mark.parametrize("single", [True, False], ids=["code.refresh", "worker pass"])
async def test_no_write_starts_on_a_registry_snapshot_that_could_not_be_read_again(
    monkeypatch: pytest.MonkeyPatch, single: bool, pg_mode: bool
) -> None:
    """The targeted pass of a code.refresh and a worker pass without per-entry leases read
    the registry again before serving, and serve nothing when the read fails."""
    from server.code.app.index import entry_lock, shards
    from server.code.domain.index import repos as domain_repos

    if pg_mode and not single:
        pytest.skip("the Postgres worker pass reads under its leases, above")
    cfg = _shared(monkeypatch)
    order: list[str] = []
    _registry(monkeypatch, order, readable=False)
    served = AsyncMock()
    monkeypatch.setattr(ingest_pass, "_serve", served)
    monkeypatch.setattr(ingest_pass, "selected_repos", lambda *_: [cfg])
    monkeypatch.setattr(ingest_pass, "_inactive_namespaces", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        ingest_pass, "_without_indexed_elsewhere", AsyncMock(side_effect=lambda r: r)
    )
    monkeypatch.setattr(ingest_pass, "_without_unsandboxed", lambda r, _res: r)
    monkeypatch.setattr(ingest_pass, "sync_restricted_page_branches", AsyncMock(), raising=False)
    monkeypatch.setattr(
        "server.code.app.index.maintainers.sync_restricted_page_branches", AsyncMock()
    )
    monkeypatch.setattr(ingest_pass.org_registry, "work_refused", AsyncMock(return_value=set()))
    monkeypatch.setattr(ingest_pass.pg, "enabled", lambda: pg_mode)
    monkeypatch.setattr(shards, "owned", AsyncMock(side_effect=lambda r: r))
    result = ingest_pass.CodeIngestResult()

    await ingest_pass._run(result, *(("o", "n") if single else ("", "")))

    assert order == ["registry:False:False", "registry:True:True"]  # the pass reads, then again
    assert served.await_count == 0
    assert len(result.errors) == 1 and result.errors[0].startswith("o/n: registry unread")
    assert entry_lock and domain_repos  # imported for the monkeypatches above


@pytest.mark.parametrize("pg_mode", [True, False], ids=["postgres", "clickhouse"])
async def test_a_pass_over_entries_no_store_holds_serves_them_on_the_last_snapshot(
    monkeypatch: pytest.MonkeyPatch, pg_mode: bool
) -> None:
    """Upstream's entries, none of which shares or is held in a store, are served as on main:
    the registry is not read again under their leases, and a registry that cannot be read
    leaves them to the last snapshot."""
    order: list[str] = []
    _leases(monkeypatch, order)
    _registry(monkeypatch, order, readable=False)
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    cfg = SimpleNamespace(
        org="o",
        namespace="n",
        label="o/n",
        repo="r/x",
        content_store="",
        pinned=False,
        classification="standard",
    )
    result = SimpleNamespace(errors=[], tier_failed=lambda *a: order.append("failed"))

    if pg_mode:
        async with ingest_pass._refresh_leases([cfg], result) as leased:
            assert list(leased) == [("o", "n")]
    else:
        assert await ingest_pass._registry_read_again([cfg], result)

    assert "registry:True:True" not in order and "failed" not in order
    assert result.errors == []
