"""How the store's operations hold the claim on a branch: one test for each way it can go wrong,
over every operation that writes a shared branch's rows (`grants`, `content_store.routed`).

1. A claim lost in the middle of an operation: nothing is written or published after it.
2. A pin between the registry snapshot and the write: the write follows the route the claim
   read, and without a claim a write of a shared branch is refused.
3. A refusal after which nothing has changed.
4. Two writers of one branch: the second is refused busy and changes nothing.

Both authorities run the same tests (`LOOM_STORAGE_AUTHORITY`). `test_code_repo_remove.py` and
`test_code_repo_access.py` hold the same four tests for the removal and the access change."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import (
    entry_lock,
    grants,
    ingest_pass,
    store_fill,
    store_pin,
    store_sweep,
)
from server.code.app.index import repo_registry as reg
from server.code.app.index.entry_lock import EntryLockLost
from server.code.app.index.pass_budget import CodeIngestResult, pass_budget
from server.code.app.ingest import refresh_lease_name
from server.code.domain.index import repos
from server.code.store.index import CodeRepo, content_store
from server.core.ch import CHClient
from server.core.errors import ValidationError
from server.core.leases import LeaseLost
from server.settings import settings
from tests.integration.store_writes import write_chunk_rows
from tests.integration.test_code_content_store_live import MODEL
from tests.integration.test_code_store_fill import (  # noqa: F401 (a fixture and its helpers)
    _members,
    _own,
    _registry_of,
    _store_rows,
    _worker_pass,
    env,
)
from tests.unit.code_fixtures import repo_config

Driver = Callable[[Any], Awaitable[None]]


@pytest.fixture
async def scene(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Any:
    """The fill tests' index (`own`) and shared branch (`shared`), the leases the code takes as
    claims, in order (`held`), and what a pin needs of the registry."""
    repo, org, store, own, entries = env
    held: list[Any] = []
    take = entry_lock.take_claim

    async def recording(org_: str, namespace: str, name: str, **kwargs: Any) -> Any:
        held.append(await take(org_, namespace, name, **kwargs))
        return held[-1]

    monkeypatch.setattr(entry_lock, "take_claim", recording)
    published: list[dict[str, Any]] = []

    async def insert_row(self: Any, row: dict[str, Any]) -> None:
        published.append(row)

    monkeypatch.setattr(CodeRepo, "insert_code_repo_row", insert_row)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path))
    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda _name: 0.3)
    monkeypatch.setattr(reg, "refresh_db_repos", AsyncMock(return_value=[]))

    async def live_row(cfg: Any, _ch: Any = None) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": cfg.namespace,
            "repo": cfg.repo,
            "content_store": cfg.content_store,
        }

    monkeypatch.setattr(reg, "live_row", live_row)
    await repo.set_state(org, "shared", "git_head", "a" * 40)
    return SimpleNamespace(
        repo=repo,
        org=org,
        store=store,
        own=own,
        shared=entries[1],
        entries=entries,
        mp=monkeypatch,
        held=held,
        published=published,
    )


def _lose(held: list[Any]) -> None:
    for lease in held:
        lease.lost = True


def _strictly_read_as(s: Any, store: str) -> None:
    """The registry, read strictly under a claim, says `shared` reads from `store` now."""

    async def read(**_: Any) -> list[Any]:
        s.mp.setitem(repos._content_stores, (s.org, "shared"), store)
        return []

    s.mp.setattr(reg, "refresh_db_repos", read)


async def _count(s: Any, table: str, ns: str) -> int:
    row = await s.repo._ch.query_one(
        f"SELECT count() AS n FROM loom.{table} FINAL WHERE org = {{o:String}}"
        " AND namespace = {n:String}",
        {"o": s.org, "n": ns},
    )
    return int(row["n"])


async def _put(s: Any, ns: str = "shared") -> None:
    """A chunk written as an index writes it: by the claim's route."""
    await write_chunk_rows(s.repo, s.org, ns, new=[_own(s.org, "a.py", "f", "alpha", ns=ns)])


async def _written_by_claim(s: Any, ns: str = "shared") -> None:
    await content_store.write_chunk_rows(
        s.repo, s.org, ns, new=[_own(s.org, "a.py", "f", "alpha", ns=ns)]
    )


# -- 1. A claim lost in the middle of an operation --------------------------------------------


async def _pin_loses_its_claim(s: Any) -> None:
    await _put(s)
    copy = content_store.own_chunk_rows

    async def losing(*args: Any, **kwargs: Any) -> int:
        copied = await copy(*args, **kwargs)
        _lose(s.held)  # the claim lapses after the copy of the first table
        return copied

    s.mp.setattr(content_store, "own_chunk_rows", losing)
    with pytest.raises(EntryLockLost):
        await store_pin.pin(s.shared)
    assert s.published == [], "the registry row is not published after the loss"


async def _pin_loses_its_claim_as_it_reads_the_row_it_publishes(s: Any) -> None:
    await _put(s)
    live_row, reads = reg.live_row, 0

    async def losing(cfg: Any, ch: Any = None) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        row = await live_row(cfg, ch)
        if reads == 2:  # the read under the account claim, the last before the write
            _lose(s.held)
        return row

    s.mp.setattr(reg, "live_row", losing)
    with pytest.raises(EntryLockLost):
        await store_pin.pin(s.shared)
    assert reads == 2 and s.published == [], "nothing is published after the loss"


def _lose_as_a_delete_is_sent(s: Any, table: str) -> None:
    """Every lease lapses inside the client's call, after the caller's last check."""
    guard = CHClient._guard_schema

    async def losing(self: Any, op: str, sql: str, *args: Any, **kwargs: Any) -> None:
        await guard(self, op, sql, *args, **kwargs)
        if sql.startswith(f"DELETE FROM {table} "):
            _lose(s.held)

    s.mp.setattr(CHClient, "_guard_schema", losing)


async def _pin_loses_its_claim_as_it_clears_an_earlier_copy(s: Any) -> None:
    await _put(s)
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha", ns="shared")])
    _lose_as_a_delete_is_sent(s, "loom.code_chunks")
    with pytest.raises(EntryLockLost):
        await store_pin.pin(s.shared)
    assert await _count(s, "code_chunks", "shared") == 1, "the next holder's rows may be these"


async def _pin_loses_its_claim_before_it_fills_the_twin(s: Any) -> None:
    import json

    from server.core.vectors import code_tables

    twin = {f"prefix:3:{MODEL}": {"table": "loom.code_chunks_prefix", "dim": 3}}
    s.mp.setattr(settings, "code_vector_tables", json.dumps(twin))
    code_tables.reset()
    try:
        await _put(s)
        retire = content_store.own_tombstones

        async def losing(*args: Any, **kwargs: Any) -> int:
            written = await retire(*args, **kwargs)
            _lose(s.held)  # after the last write before the fill
            return written

        s.mp.setattr(content_store, "own_tombstones", losing)
        with pytest.raises(EntryLockLost):
            await store_pin.pin(s.shared)
        assert await _count(s, "code_chunks_prefix", s.store) == 1, "the write filled the store's"
        assert await _count(s, "code_chunks_prefix", "shared") == 0, "no twin row after the loss"
        assert s.published == []
    finally:
        code_tables.reset()


async def _freeing_loses_its_claim_as_it_deletes(s: Any) -> None:
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha", ns=s.store)])
    _registry_of(s.mp, s.org, {})
    _lose_as_a_delete_is_sent(s, "loom.code_chunks")
    with pytest.raises(EntryLockLost):
        await store_sweep.free_store(s.org, s.store)
    assert await _count(s, "code_chunks", s.store) == 1


async def _recovery_loses_the_stores_lease(s: Any) -> None:
    from server.code.workers import embed_recovery

    named = embed_recovery._named

    async def losing(*args: Any, **kwargs: Any) -> Any:
        found = await named(*args, **kwargs)
        _lose(s.held)  # after the read under the lease, before the vectors are written
        return found

    async def not_erased(*_: Any) -> bool:
        return False

    s.mp.setattr(embed_recovery, "_named", losing)
    s.mp.setattr(embed_recovery.erasing, "being_erased", not_erased)
    await write_chunk_rows(
        s.repo, s.org, "shared", new=[_own(s.org, "a.py", "f", "alpha", ns="shared", stub=True)]
    )
    assert await _store_rows(s.repo, s.org, s.store) == {"alpha": 0}
    vector = {**_own(s.org, "a.py", "f", "alpha", ns="shared"), "namespace": s.store}
    with pytest.raises(EntryLockLost):
        await embed_recovery._insert_replacements(s.repo, "code_chunks", [vector])
    assert await _store_rows(s.repo, s.org, s.store) == {"alpha": 0}


async def _writer_loses_its_claim(s: Any) -> None:
    async with grants.branch_claim(s.org, "shared"):
        _lose(s.held)
        with pytest.raises(EntryLockLost):
            await _written_by_claim(s)
    assert await _count(s, "code_chunk_members", "shared") == 0
    assert await _store_rows(s.repo, s.org, s.store) == {}


async def _a_worker_process_holds_the_parents_lease(s: Any) -> None:
    """A `--workers` process writes under the lease its parent took: it renews it itself, and
    once the lease is another's, no write of it is sent, without a word from the parent."""
    from server.cli import code_backfill, code_backfill_workers

    async def opened(*_: Any) -> None:
        return None

    async def serve(_run: Any, _worker: Any) -> int:
        await _written_by_claim(s)
        assert await _count(s, "code_chunk_members", "shared") == 1, "it writes by the route"
        lease = entry_lock._current.get()
        assert lease is not None and lease.holder == s.held[-1].holder
        # the store gives the name to another operation, while the parent has not noticed
        await s.held[-1]._delete()
        pin = await entry_lock.take_claim(s.org, "shared", lease.name)
        assert not await lease.renew(), "refused: it is another's"
        lease._renewed -= lease.ttl_s  # as after half the TTL with no renewal landed
        with pytest.raises(EntryLockLost):
            await content_store.write_chunk_rows(
                s.repo, s.org, "shared", new=[_own(s.org, "b.py", "g", "beta", ns="shared")]
            )
        await pin.release()
        return 0

    s.mp.setattr(code_backfill, "worker_run", opened)
    s.mp.setattr(code_backfill_workers, "serve", serve)
    async with grants.branch_claim(s.org, "shared") as claim:
        assert claim is not None
        s.mp.setattr(content_store, "_granted_routes", {})  # a process of its own
        args = SimpleNamespace(backfill_claim=(claim.lease.handle(), claim.values))
        worker = SimpleNamespace(head="a" * 40, started=2)

        async def process() -> int:  # with none of the parent's context, its fences included
            work = code_backfill._serve_worker(args, worker, s.org, "shared")
            return await asyncio.create_task(work, context=contextvars.Context())

        assert await process() == 0
        with pytest.raises(LeaseLost):  # and one that starts after the loss serves nothing
            await process()
    assert await _store_rows(s.repo, s.org, s.store) == {"alpha": 3072}


async def _vector_twin_loses_the_stores_lease(s: Any) -> None:
    """`loom code vector-twin` fills a store's twin under the branch's claim and the store's
    lease; once either is lost it sends no row and exits 1."""
    from server.code.store.index import prefix_twin

    fill, held = prefix_twin.fill_twin, []

    async def losing(*args: Any) -> int:
        held.extend(lease.name for lease in s.held)
        _lose(s.held)
        return await fill(*args)

    s.mp.setattr(prefix_twin, "fill_twin", losing)
    assert await _vector_twin(s) == 1
    assert held == [
        refresh_lease_name(s.org, "shared"),
        entry_lock.pass_lease_name("code_store", s.org, s.store),
    ]


async def _vector_twin(s: Any, ns: str = "shared") -> int:
    """`loom code vector-twin` for `ns`, `shared` by default, whose store holds one vector and no twin of it."""
    import argparse
    import json

    from server.cli import code_maintenance
    from server.core.vectors import code_tables

    s.mp.setattr(settings, "code_vector_tables", "")  # a write would fill the mapped twin
    code_tables.reset()
    await _put(s)
    label = f"prefix:3:{MODEL}"
    twin = {label: {"table": "loom.code_chunks_prefix", "dim": 3}}
    s.mp.setattr(settings, "code_vector_tables", json.dumps(twin))
    s.mp.setattr(code_maintenance, "connect_code_plane", AsyncMock())
    s.mp.setattr(code_maintenance, "_compact_after_bulk", AsyncMock())
    s.held.clear()
    code_tables.reset()
    try:
        return await code_maintenance._vector_twin(
            argparse.Namespace(org=s.org, namespace=ns, embedding_model=label, all_namespaces=False)
        )
    finally:
        code_tables.reset()


async def _freeing_loses_a_branchs_claim(s: Any) -> None:
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(s.own, s.repo, pass_budget())
    marker = await s.repo.get_state(s.org, "own", store_fill.MARKER_KEY)
    members = await _members(s.repo, s.org, "own")
    stored = await _store_rows(s.repo, s.org, s.store)
    _registry_of(s.mp, s.org, {"classification": "restricted"})
    claimed = store_sweep._claimed

    async def claimed_then_lost(*args: Any, **kwargs: Any) -> list[str]:
        got = await claimed(*args, **kwargs)
        _lose(s.held)  # a branch's claim is lost between its taking and the deletes
        return got

    s.mp.setattr(store_sweep, "_claimed", claimed_then_lost)
    with pytest.raises(EntryLockLost):
        await store_sweep.free_store(s.org, s.store)
    assert await s.repo.get_state(s.org, "own", store_fill.MARKER_KEY) == marker
    assert await _members(s.repo, s.org, "own") == members
    assert await _store_rows(s.repo, s.org, s.store) == stored


async def _pass_loses_a_branchs_claim(s: Any) -> None:
    other = repo_config(org=s.org, namespace="shared2", repo="team/app", content_store=s.store)
    s.mp.setitem(repos._content_stores, (s.org, "shared2"), s.store)
    ran = _worker_pass(s.mp, [*s.entries, other])
    stopped: list[str] = []

    async def serving(cfg: Any, *_: Any) -> None:
        if cfg.namespace != "shared":
            ran.append(cfg.namespace)
            return
        lease = entry_lock._current.get()
        assert lease is not None and lease.name == refresh_lease_name(s.org, "shared")
        lease.lost = True
        with pytest.raises(EntryLockLost):
            await _put(s)
        stopped.append(cfg.namespace)
        raise EntryLockLost(cfg.namespace)

    s.mp.setattr(ingest_pass, "_run_repo", serving)
    await ingest_pass._run(CodeIngestResult())
    assert stopped == ["shared"] and ran == ["own", "shared2"], "the others are served"


LOST: dict[str, Driver] = {
    "pin": _pin_loses_its_claim,
    "pin, at its publication": _pin_loses_its_claim_as_it_reads_the_row_it_publishes,
    "pin, as it clears an earlier copy": _pin_loses_its_claim_as_it_clears_an_earlier_copy,
    "pin, before it fills a prefix twin": _pin_loses_its_claim_before_it_fills_the_twin,
    "the freeing, as it deletes": _freeing_loses_its_claim_as_it_deletes,
    "the embedding recovery, as it writes to the store": _recovery_loses_the_stores_lease,
    "a writer of the branch (backfill, re-embed, describe, heal)": _writer_loses_its_claim,
    "a `--workers` process of a backfill": _a_worker_process_holds_the_parents_lease,
    "vector-twin": _vector_twin_loses_the_stores_lease,
    "the freeing's claim on a branch": _freeing_loses_a_branchs_claim,
    "the worker pass (poller, refresh, both authorities)": _pass_loses_a_branchs_claim,
}


@pytest.mark.parametrize("entry", list(LOST))
async def test_a_claim_lost_in_the_middle_stops_the_operation(entry: str, scene: Any) -> None:
    await LOST[entry](scene)


@pytest.mark.parametrize("write", ["a row (pin, access change)", "the removal's"])
async def test_a_registry_row_is_not_sent_once_a_lease_of_its_operation_is_lost(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    write: str,
) -> None:
    """The lease is lost while the governed write reads the stored row, after the caller's last
    check: no attempt is sent, to the registry of either authority."""
    from server.core import governance_journal

    repo, org, _store, _own_cfg, _entries = env
    lease: Any = SimpleNamespace(name="code_refresh", held=True)
    governed = governance_journal.governed_write

    async def losing(table: str, rows: Any, write: Any, **kwargs: Any) -> Any:
        async def lost_first() -> Any:
            lease.held = False
            return await write()

        return await governed(table, rows, lost_first, **kwargs)

    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    row = {
        "org": org,
        "namespace": "shared",
        "repo": "team/app",
        "git_remote": "https://github.com/team/app.git",
        "git_branch": "shared",
        "row_kind": "page",
        "created_by": "member",
        "created_at": now,
        "updated_at": now,
        "pinned": 1,
        "version": 1,
    }
    monkeypatch.setattr(governance_journal, "governed_write", losing)
    with entry_lock.fenced(lease), pytest.raises(EntryLockLost):
        if write == "the removal's":
            await repo.deactivate_code_repo(org, "shared")
        else:
            await repo.insert_code_repo_row(row)
    assert await repo.code_repo_row(org, "shared") is None


async def test_the_processes_of_one_backfill_join_its_lease_together(scene: Any) -> None:
    """Sixteen workers renew one name at once: a renewal that loses the race for the key is
    tried again, and every process ends up holding the lease."""
    from server.core import leases

    s = scene
    async with grants.refresh_claim(s.org, "shared") as claim:
        handle = claim.lease.handle()
        joined = await asyncio.gather(*(leases.joined(*handle) for _ in range(16)))
        assert all(lease.held for lease in joined)
        for lease in joined:
            await lease.release()  # the parent's to give up, not a worker's
        assert await claim.lease.renew()


# -- 2. A pin between the snapshot and the write ----------------------------------------------


async def _writer_follows_the_route_the_claim_read(s: Any) -> None:
    _strictly_read_as(s, "")  # pinned since the snapshot, which still says shared
    async with grants.branch_claim(s.org, "shared") as grant:
        assert grant is not None and grant.values == ""
        await _written_by_claim(s)
    assert await _count(s, "code_chunks", "shared") == 1, "rows of its own"
    assert await _count(s, "code_chunk_members", "shared") == 0
    assert await _store_rows(s.repo, s.org, s.store) == {}


def _strictly_read_as_removed(s: Any) -> None:
    """The registry, read strictly under a claim, no longer lists `shared`: its row is inactive."""

    async def read(**_: Any) -> list[Any]:
        repos.set_registry_repos([], frozenset({(s.org, "shared")}))
        return []

    for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces"):
        s.mp.setattr(repos, name, getattr(repos, name))  # put back after the test
    s.mp.setattr(repos, "_registry_loaded", True)
    s.mp.setattr(reg, "refresh_db_repos", read)


async def _an_entry_replaced_meanwhile_is_refused(s: Any) -> None:
    """The namespace was removed and added again as another repository, whose store the strict
    read names: neither a command nor the pass writes the first one's files there."""
    other = repo_config(
        org=s.org, namespace="shared", repo="second/app", content_store=s.store, git_branch="x"
    )

    async def read(**_: Any) -> list[Any]:
        s.entries[1] = other
        return []

    async def refused(**kwargs: Any) -> None:
        s.entries[1] = s.shared
        with pytest.raises(ValidationError, match="added again") as busy:
            async with grants.branch_claim(s.org, "shared", **kwargs):
                raise AssertionError("another entry was granted")
        assert busy.value.to_detail()["code"] == "BUSY"

    s.mp.setattr(reg, "refresh_db_repos", read)
    await refused()  # the re-embed, the describe, the embed phase, vector-twin
    await refused(chosen=s.shared)  # the index phase and the heal, by the entry they read
    result = CodeIngestResult()
    s.entries[1] = s.shared
    assert await ingest_pass._Claims(result, takes=True).take(s.shared) is False
    assert await ingest_pass._Claims(result, takes=False).take(s.shared) is False
    assert await ingest_pass._Claims(result, takes=False).take(other) is True
    assert result.errors == []
    await _nothing_of(s, "shared")


async def _nothing_of(s: Any, ns: str) -> None:
    assert await _count(s, "code_chunks", ns) == 0
    assert await _count(s, "code_chunk_members", ns) == 0
    assert await _store_rows(s.repo, s.org, s.store) == {}


async def _a_writer_of_a_removed_entry_gets_no_grant(s: Any) -> None:
    _strictly_read_as_removed(s)
    with pytest.raises(ValidationError, match="was removed") as refused:
        async with grants.branch_claim(s.org, "shared"):
            raise AssertionError("a removed entry was granted")
    assert refused.value.to_detail()["code"] == "NOT_A_REPO"
    assert all(not lease._sent for lease in s.held), "the lease is given back"
    await _nothing_of(s, "shared")


def _in_the_snapshot(s: Any, content_stores: dict[tuple[str, str], str]) -> None:
    """The snapshot already holds a page row of `shared`, active where `content_stores` has it."""
    s.mp.setattr(repos, "_content_stores", content_stores)
    s.mp.setattr(repos, "_page_namespaces", frozenset({(s.org, "shared")}))


async def _a_command_after_the_removal_is_refused(s: Any) -> None:
    """The removal is in the snapshot when the command asks for its claim: the entry names no
    store, as one with rows of its own, and is refused all the same."""
    import argparse

    from server.cli import code_backfill, code_maintenance
    from server.code.app.index import reembed_model

    async def writing(*_: Any, **__: Any) -> Any:
        await _written_by_claim(s)
        raise AssertionError("the command wrote for a removed entry")

    _in_the_snapshot(s, {})
    model = SimpleNamespace(model_name=MODEL, dim=3)
    s.mp.setattr("server.embedding.embedder.get_embedder", lambda: model)
    s.mp.setattr("server.embedding.embedder.get_secondary_embedder", lambda _m: model)
    s.mp.setattr(code_backfill, "_fake_embedder_refusal", lambda *_a, **_k: "")
    s.mp.setattr(code_backfill, "_backfill_embed", writing)
    s.mp.setattr(code_maintenance, "connect_code_plane", AsyncMock())
    s.mp.setattr(reembed_model, "reembed_namespace", writing)
    args = argparse.Namespace(
        org=s.org,
        namespace="shared",
        phase="embed",
        workers=1,
        prefix="",
        batch=1,
        source_model=MODEL,
        embedding_model=MODEL,
    )
    for command in (code_backfill._backfill, code_maintenance._reembed):
        with pytest.raises(ValidationError, match="was removed") as refused:
            await command(args)
        assert refused.value.to_detail()["code"] == "NOT_A_REPO"
    await _nothing_of(s, "shared")


async def _a_writer_of_a_pinned_branch_goes_on_without_a_claim(s: Any) -> None:
    _in_the_snapshot(s, {(s.org, "shared"): ""})
    async with grants.branch_claim(s.org, "shared") as claim:
        assert claim is None, "rows of its own, as upstream's"
        await _written_by_claim(s)
    assert await _count(s, "code_chunks", "shared") == 1


async def _the_pass_skips_a_removed_entry(s: Any) -> None:
    _strictly_read_as_removed(s)
    result = CodeIngestResult()
    polling = ingest_pass._Claims(result, takes=True)
    assert await polling.take(s.shared) is False, "removed after the pass chose it"
    # A code.refresh and a Postgres pass read the registry again before they serve.
    refreshing = ingest_pass._Claims(result, takes=False)
    assert await refreshing.take(s.shared) is False
    assert result.errors == [], "a removal is no error of the pass"


async def _the_pass_follows_the_route_the_claim_read(s: Any) -> None:
    _strictly_read_as(s, "")
    claims = ingest_pass._Claims(CodeIngestResult(), takes=True)
    try:
        assert await claims.take(s.shared)
        assert content_store.granted_route(s.org, "shared") == ""
        await _written_by_claim(s)
    finally:
        await claims.close()
    assert await _count(s, "code_chunks", "shared") == 1
    assert await _count(s, "code_chunk_members", "shared") == 0
    assert content_store.granted_route(s.org, "shared") is None


async def _a_shared_branch_without_a_claim_is_refused(s: Any) -> None:
    from server.code.app.index.ingest import ingest_file

    with pytest.raises(content_store.NotGranted):
        await _written_by_claim(s)
    with pytest.raises(content_store.NotGranted):
        await ingest_file(
            s.repo,
            s.org,
            "shared",
            path="a.py",
            source=b"def f():\n    return 1\n",
            commit_sha="1" * 40,
            embedding_model=MODEL,
        )
    assert await _count(s, "code_chunk_members", "shared") == 0
    assert await _store_rows(s.repo, s.org, s.store) == {}


async def _an_undecided_operator_entry_is_refused(s: Any) -> None:
    operator = repo_config(org=s.org, namespace="operator", repo="team/app", source="config")
    s.mp.setattr(repos, "config_entries", lambda: [operator])
    s.mp.setattr(repos, "_operator_routes", {})
    s.mp.setattr(settings, "code_self_service_enabled", True)
    with pytest.raises(content_store.NotGranted):  # no rows of its own on a guess
        await _written_by_claim(s, "operator")
    assert await _count(s, "code_chunks", "operator") == 0
    from server.code.store.index import prefix_twin

    fill = AsyncMock()
    s.mp.setattr(content_store, "holds_own_rows", AsyncMock(side_effect=TimeoutError("no answer")))
    s.mp.setattr(prefix_twin, "fill_twin", fill)
    with pytest.raises(ValidationError, match="not decided yet") as refused:
        await _vector_twin(s, "operator")  # its write goes by no claim's route
    assert refused.value.to_detail()["code"] == "BUSY" and fill.await_count == 0
    s.mp.setattr(repos, "_operator_routes", {(s.org, "operator"): ""})  # decided: its own rows
    await _written_by_claim(s, "operator")
    assert await _count(s, "code_chunks", "operator") == 1


ROUTED: dict[str, Driver] = {
    "a writer of the branch (backfill, re-embed, describe, heal)": (
        _writer_follows_the_route_the_claim_read
    ),
    "the worker pass (poller, refresh, both authorities)": (
        _the_pass_follows_the_route_the_claim_read
    ),
    "a writer of an entry removed meanwhile": _a_writer_of_a_removed_entry_gets_no_grant,
    "an entry replaced meanwhile": _an_entry_replaced_meanwhile_is_refused,
    "a backfill and a re-embed, after the removal": _a_command_after_the_removal_is_refused,
    "a writer of a branch pinned before": _a_writer_of_a_pinned_branch_goes_on_without_a_claim,
    "the worker pass, of an entry removed meanwhile": _the_pass_skips_a_removed_entry,
    "any write of a shared branch without a claim": _a_shared_branch_without_a_claim_is_refused,
    "an operator entry whose route is not decided": _an_undecided_operator_entry_is_refused,
}


@pytest.mark.parametrize("entry", list(ROUTED))
async def test_a_write_takes_its_route_from_the_claim_or_is_refused(entry: str, scene: Any) -> None:
    await ROUTED[entry](scene)


# -- 3. A refusal after which nothing has changed ---------------------------------------------


async def _a_pin_refused_changes_nothing(s: Any) -> None:
    await _put(s)
    members = await _count(s, "code_chunk_members", "shared")
    s.mp.setattr(
        reg,
        "live_row",
        AsyncMock(
            return_value={"org": s.org, "repo": "team/app", "content_store": "", "pinned": 1}
        ),
    )
    with pytest.raises(ValidationError, match="pinned already"):
        await store_pin.pin(s.shared)
    assert s.published == []
    assert await _count(s, "code_chunks", "shared") == 0, "no copy, and no row deleted"
    assert await _count(s, "code_chunk_members", "shared") == members


async def _a_copy_refused_changes_nothing(s: Any) -> None:
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha")])
    _registry_of(s.mp, s.org, {"pinned": True})
    s.mp.setattr(
        reg, "live_row", AsyncMock(return_value={"org": s.org, "repo": "team/app", "pinned": 1})
    )
    await store_fill.fill_when_owed(s.own, s.repo, pass_budget())
    assert await _store_rows(s.repo, s.org, s.store) == {}
    assert await _members(s.repo, s.org, "own") == set()
    assert await s.repo.get_state(s.org, "own", store_fill.MARKER_KEY) in ("", None)


REFUSED: dict[str, Driver] = {
    "pin": _a_pin_refused_changes_nothing,
    "the copy into the store": _a_copy_refused_changes_nothing,
}


@pytest.mark.parametrize("entry", list(REFUSED))
async def test_a_refusal_leaves_nothing_changed(entry: str, scene: Any) -> None:
    await REFUSED[entry](scene)


# -- 4. Two writers of one branch -------------------------------------------------------------


async def _pin_while_held(s: Any) -> None:
    await _put(s)
    async with grants.refresh_claim(s.org, "shared"):
        with pytest.raises(ValidationError, match="retry shortly"):
            await store_pin.pin(s.shared)
    assert s.published == [] and await _count(s, "code_chunks", "shared") == 0


async def _writer_while_held(s: Any) -> None:
    async with grants.refresh_claim(s.org, "shared"):
        with pytest.raises(ValidationError, match="retry shortly"):
            async with grants.branch_claim(s.org, "shared"):
                raise AssertionError("a second writer of the branch ran")
    assert await _count(s, "code_chunk_members", "shared") == 0


async def _pass_while_held(s: Any) -> None:
    async with grants.refresh_claim(s.org, "shared"):
        claims = ingest_pass._Claims(CodeIngestResult(), takes=True)
        assert await claims.take(s.shared) is False, "the branch waits for the next pass"
        assert content_store.granted_route(s.org, "shared") is None


async def _copy_while_held(s: Any) -> None:
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha")])
    async with grants.copy_claim(s.org, "own"):
        await store_fill.fill_when_owed(s.own, s.repo, pass_budget())
    assert await _store_rows(s.repo, s.org, s.store) == {}
    assert await _members(s.repo, s.org, "own") == set()


async def _vector_twin_while_held(s: Any) -> None:
    for name in (
        refresh_lease_name(s.org, "shared"),
        entry_lock.pass_lease_name("code_store", s.org, s.store),
    ):
        holder = await entry_lock.take_claim(s.org, "shared", name)
        with pytest.raises(ValidationError, match="retry shortly"):
            await _vector_twin(s)
        await holder.release()
        assert await _count(s, "code_chunks_prefix", s.store) == 0
    assert await _vector_twin(s) == 0
    assert await _count(s, "code_chunks_prefix", s.store) == 1, "the store's twin, once"
    assert await _count(s, "code_chunks_prefix", "shared") == 0


async def _freeing_while_held(s: Any) -> None:
    await s.repo.insert_rows("code_chunks", [_own(s.org, "a.py", "f", "alpha")])
    await store_fill.fill_when_owed(s.own, s.repo, pass_budget())
    members = await _members(s.repo, s.org, "own")
    _registry_of(s.mp, s.org, {"classification": "restricted"})
    async with grants.copy_claim(s.org, "own"):
        await store_sweep.free_store(s.org, s.store)
    assert await _members(s.repo, s.org, "own") == members != set()


BUSY: dict[str, Driver] = {
    "pin": _pin_while_held,
    "a writer of the branch (backfill, re-embed, describe, heal)": _writer_while_held,
    "the worker pass (poller, refresh, both authorities)": _pass_while_held,
    "the copy into the store": _copy_while_held,
    "vector-twin": _vector_twin_while_held,
    "the freeing's step on a branch": _freeing_while_held,
}


@pytest.mark.parametrize("entry", list(BUSY))
async def test_a_second_writer_of_a_branch_is_refused_busy(entry: str, scene: Any) -> None:
    await BUSY[entry](scene)


async def test_a_request_waits_for_the_lease_no_longer_than_its_write_deadline_allows(
    scene: Any,
) -> None:
    """With the wait of a whole pass (not shortened for the test), a pin in a request whose
    write deadline leaves a second past the share kept for the writes is refused busy at
    once, with nothing published, instead of holding the request for the pass."""
    import time

    from server.core import write_deadline

    s = scene
    s.mp.setattr("server.workers.registry.pass_deadline_seconds", lambda _name: 900.0)
    holder = await entry_lock.take_claim(s.org, "shared", refresh_lease_name(s.org, "shared"))
    token = write_deadline._deadline.set(
        time.monotonic() + write_deadline.HANDOFF_BEFORE_DEADLINE_S + 1.0
    )
    try:
        started = time.monotonic()
        with pytest.raises(ValidationError) as busy:
            async with asyncio.timeout(60):
                await store_pin.pin(s.shared)
        assert busy.value.to_detail()["code"] == "BUSY"
        assert time.monotonic() - started < 30
    finally:
        write_deadline._deadline.reset(token)
        await holder.release()
    assert s.published == [], "nothing published"
