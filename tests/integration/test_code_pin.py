"""Pinning a shared branch, and the newest member row of a chunk under two models."""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import repo_registry as reg
from server.code.app.index import store_pin
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from server.core.errors import ValidationError
from tests.integration.store_writes import write_chunk_rows
from tests.integration.test_code_content_store_live import (
    BEFORE_HEAD,
    IDS,
    MODEL,
    ORG,
    _row,
    chunk_clone,
    retired_after_head,
)
from tests.unit.code_fixtures import repo_config

TAG = os.urandom(4).hex()
STORE = f"crs-{TAG}" + "1" * 16


def _live(ns: str, store: str | None = None) -> dict[str, Any]:
    """The registry row `reg.live_row` reads under the pin's locks."""
    return {
        "org": ORG,
        "namespace": ns,
        "repo": "x/y",
        "content_store": STORE if store is None else store,
    }


@pytest.fixture(autouse=True)
def _a_store_of_each_test(request: pytest.FixtureRequest) -> None:
    """The tests of this module share chunk ids: a store each, or the embedded row of one test
    is another's."""
    global STORE
    STORE = "crs-" + hashlib.sha256(request.node.name.encode()).hexdigest()[:24]


@pytest.fixture
async def pin_env(ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    ns = f"pin-{os.urandom(4).hex()}"
    monkeypatch.setattr(repos, "_content_stores", {(ORG, ns): STORE})
    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda _name: 0.3)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path))
    monkeypatch.setattr(reg, "refresh_db_repos", AsyncMock(return_value=[]))
    written: list[dict[str, Any]] = []

    async def insert_row(self: Any, row: dict[str, Any]) -> None:
        written.append(row)

    monkeypatch.setattr(CodeRepo, "insert_code_repo_row", insert_row)
    repo = CodeRepo()
    await repo.set_state(ORG, ns, "git_head", "a" * 40)
    cfg = repo_config(org=ORG, namespace=ns, repo="x/y", content_store=STORE)
    return repo, cfg, written, monkeypatch


async def test_a_second_pin_does_not_bring_back_a_chunk_the_first_try_copied(pin_env: Any) -> None:
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    # a first try copied chunk 1 and was cut short; a commit deleted it since
    await repo.insert_rows("code_chunks", [{**_row(ns, 1, "a.py", 5, "one"), "version": 5}])

    assert await store_pin.pin(cfg) == 1

    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    assert {str(r["chunk_id"]) for r in rows} == {IDS[0]}
    assert written[0]["content_store"] == ""
    terms = await repo._ch.query_all(
        "SELECT DISTINCT term FROM loom.code_term_freq WHERE org = {o:String}"
        " AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    stats = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_doc_stats FINAL WHERE org = {o:String}"
        " AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    held = {str(r["term"]) for r in terms}
    assert "zero" in held and "one" not in held, "the retired chunk leaves no term"
    assert {str(r["chunk_id"]) for r in stats} == {IDS[0]}, "nor a document statistic"


async def test_a_pin_without_a_registry_row_changes_nothing(pin_env: Any) -> None:
    repo, cfg, written, monkeypatch = pin_env
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=None))
    with pytest.raises(ValidationError):
        await store_pin.pin(cfg)
    assert written == []


@pytest.mark.parametrize("store", [None, ""], ids=["shared", "rows of its own"])
async def test_a_pin_of_an_entry_added_again_while_it_waited_finds_no_first_index(
    pin_env: Any, store: str | None
) -> None:
    """The index the pin was asked for is removed and the same repository and branch added again
    before the pin holds its claim: the new entry has no first index, and nothing is pinned."""
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace

    async def added_again(*_a: Any, **_k: Any) -> dict[str, Any]:
        await repo.set_state(ORG, ns, "git_head", "")
        return _live(ns, store)

    monkeypatch.setattr(reg, "live_row", added_again)
    with pytest.raises(store_pin.NotBuilt):
        await store_pin.pin(cfg)
    assert written == []


async def test_a_pin_waits_for_the_pass_of_the_branch(pin_env: Any) -> None:
    from server.code.app.index.entry_lock import pass_lease

    repo, cfg, written, monkeypatch = pin_env
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value={"org": ORG}))
    async with pass_lease("code_refresh", ORG, cfg.namespace):
        with pytest.raises(ValidationError, match="retry shortly"):  # it waited, and gave up
            await store_pin.pin(cfg)
    assert written == []


async def test_a_second_pin_that_carries_the_old_config_deletes_nothing(pin_env: Any) -> None:
    """Two requests passed the check before either took the locks. The first finished and the
    registry row says the branch has rows of its own: the second reads the live row under the
    locks and refuses, before it deletes the rows the first copied."""
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    assert await store_pin.pin(cfg) == 1

    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value={**_live(ns, ""), "pinned": 1}))
    with pytest.raises(ValidationError) as refused:
        await store_pin.pin(cfg)

    assert "pinned already" in str(refused.value)
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    assert [str(r["chunk_id"]) for r in rows] == [IDS[0]]


async def test_a_pin_whose_branch_was_removed_before_it_published_writes_no_row(
    pin_env: Any,
) -> None:
    """The row is read again where it is published, under the account claim `code.repo.remove`
    holds: a removal in between is not written over."""
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    gone = ValidationError(f"{ns} was removed", code="NOT_A_REPO")
    monkeypatch.setattr(reg, "live_row", AsyncMock(side_effect=[_live(ns), gone]))

    with pytest.raises(ValidationError):
        await store_pin.pin(cfg)

    assert written == []


async def test_the_registry_row_a_pin_writes_is_newer_than_the_row_it_replaces(
    pin_env: Any,
) -> None:
    """A clock behind the stored version still gives a version the registry keeps. The row's
    time stays: the registrar orders access decisions by it, and a pin is none."""
    import time
    from datetime import datetime

    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    ahead = time.time_ns() + 10**12
    row = {**_live(ns), "version": ahead, "updated_at": datetime(2026, 1, 2, 3, 4, 5)}
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=row))
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])

    await store_pin.pin(cfg)

    assert [(r["version"], r["updated_at"]) for r in written] == [(ahead + 1, row["updated_at"])]


async def test_the_copy_of_a_pin_that_failed_to_publish_is_not_sent_to_the_provider(
    pin_env: Any,
) -> None:
    """The registry still names the store, so the branch's chunks are the store's: the stub the
    pin copied under the branch's own name, once its last member row is retired, is no text to
    embed."""
    from server.code.store.index import CodeRepo
    from server.embedding.embedder import get_embedder
    from tests.integration.test_code_content_store_live import _Counting, _recover

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    stub = {**_row(ns, 0, "a.py", 1, "deleted text"), "embedding": [], "embedding_dim": 0}
    await write_chunk_rows(repo, ORG, ns, new=[stub])

    async def refused(self: Any, row: dict[str, Any]) -> None:
        raise ValidationError("the registry refused the write", code="BUSY")

    mp.setattr(CodeRepo, "insert_code_repo_row", refused)
    with pytest.raises(ValidationError):
        await store_pin.pin(cfg)
    live = await repo.live_member_rows_for_path(ORG, ns, "a.py")
    await write_chunk_rows(
        repo, ORG, ns, gone=[CodeRepo.tombstone_of("code_chunk_members", r) for r in live]
    )
    embedder = _Counting(get_embedder())

    call, result = await _recover(repo, ns, embedder)

    assert embedder.sent == [], "the branch's own copy is not where its chunks are"
    assert call.embedded == 0 and result.rows_written == 0
    assert len(call.unanswered) == 1, "the page the command reads leaves it out"


async def test_the_copy_of_a_pin_that_failed_does_not_hold_back_the_stubs_of_the_store(
    pin_env: Any,
) -> None:
    """The recovery pass reads a shared branch's chunks from the store alone: two older stubs
    under the branch's own name would fill its page of two at every scan from version 0."""
    from server.code.app.index import store_sweep
    from server.code.workers import embed_recovery as er
    from server.embedding import embedder as embedders
    from server.settings import settings
    from tests.integration.test_code_content_store_live import _Counting

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace

    def stub(i: int, text: str) -> dict[str, Any]:
        row = {**_row(ns, i, "a.py", 1 + 4 * i, text), "embedding": [], "embedding_dim": 0}
        return {**row, "chunk_id": str(uuid.uuid4())}  # no other test's member row names it

    async def refused(self: Any, row: dict[str, Any]) -> None:
        raise ValidationError("the registry refused the write", code="BUSY")

    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    mp.setattr(CodeRepo, "insert_code_repo_row", refused)
    await write_chunk_rows(repo, ORG, ns, new=[stub(0, "old zero"), stub(1, "old one")])
    with pytest.raises(ValidationError):
        await store_pin.pin(cfg)
    live = await repo.live_member_rows_for_path(ORG, ns, "a.py")
    await write_chunk_rows(
        repo, ORG, ns, gone=[CodeRepo.tombstone_of("code_chunk_members", r) for r in live]
    )
    await store_sweep.free_store(ORG, STORE)
    await write_chunk_rows(repo, ORG, ns, new=[stub(2, "new text")])
    embedder = _Counting(embedders.get_embedder())
    mp.setattr(embedders, "get_embedder", lambda: embedder)
    mp.setattr(repos, "configured_repos", lambda: [cfg])
    mp.setattr(settings, "code_embed_recovery_batch", 1)
    mp.setattr(settings, "code_embed_recovery_full_scan_seconds", 0)

    await er._run(er.CodeEmbedRecoveryResult())

    assert len(embedder.sent) == 1 and "new text" in embedder.sent[0]


async def test_a_pinned_branch_keeps_the_versions_of_its_rows(pin_env: Any) -> None:
    """A head the branch finished stays finished: the copied rows carry the member versions,
    which are older than the head's, not a version made at the pin."""
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    row = {**_row(ns, 0, "a.py", 1, "zero", commit="a" * 40), "version": BEFORE_HEAD}
    await write_chunk_rows(repo, ORG, ns, new=[row])
    await repo.set_state(ORG, ns, "git_head", "b" * 40)  # later than the chunk, file untouched
    assert not await repo.rows_after_head(ORG, ns, "b" * 40, "", MODEL)

    await store_pin.pin(cfg)
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")

    assert not await repo.rows_after_head(ORG, ns, "b" * 40, "", MODEL)


async def test_every_prefix_width_of_a_shared_table_is_filled_again(
    pin_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two widths of one model share the physical twin table: the pin clears it once and fills
    each configured label."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    labels = [f"prefix:3:{MODEL}", f"prefix:4:{MODEL}"]
    mp.setattr(
        settings,
        "code_vector_tables",
        json.dumps({label: {"table": "loom.code_chunks_prefix", "dim": 3} for label in labels}),
    )
    code_tables.reset()
    try:
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
        await store_pin.pin(cfg)
        rows = await repo._ch.query_all(
            "SELECT DISTINCT embedding_model FROM loom.code_chunks_prefix FINAL"
            " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
            {"o": ORG, "n": ns},
        )
        assert sorted(r["embedding_model"] for r in rows) == sorted(labels)
    finally:
        code_tables.reset()


async def test_a_second_model_in_a_table_with_a_prefix_twin_keeps_its_rows(
    pin_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second model and a prefix twin of the served model share one three-wide table: the pin
    copies the second model's rows and fills the twin."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    twin = f"prefix:3:{MODEL}"
    name = f"loom.code_chunks_mixed_{TAG}"
    table = {"table": name, "dim": 3}
    await chunk_clone(repo._ch, name, coded=False)
    mp.setattr(settings, "code_vector_tables", json.dumps({"small": table, twin: table}))
    code_tables.reset()
    try:
        small = {
            **_row(ns, 1, "a.py", 1, "one"),
            "embedding_model": "small",
            "embedding": [1.0, 0.0, 0.0],
            "embedding_dim": 3,
        }
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero"), small])
        await store_pin.pin(cfg)
        rows = await repo._ch.query_all(
            f"SELECT embedding_model, count() AS n FROM {name} FINAL"
            " WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL"
            " GROUP BY embedding_model",
            {"o": ORG, "n": ns},
        )
        assert {r["embedding_model"]: r["n"] for r in rows} == {"small": 1, twin: 1}
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")


async def test_an_index_with_rows_of_its_own_is_pinned_without_copying(pin_env: Any) -> None:
    """It holds its rows already: the pin sets `pinned` on its registry row and reads and writes
    no chunk. A restricted one may be pinned too; a pinned one is refused."""
    repo, _cfg, written, monkeypatch = pin_env
    ns = f"own-{os.urandom(4).hex()}"
    await repo.set_state(ORG, ns, "git_head", "a" * 40)
    await repo.insert_rows("code_chunks", [_row(ns, 0, "a.py", 1, "zero")])
    cfg = repo_config(org=ORG, namespace=ns, repo="x/y", classification="restricted")
    live = {"org": ORG, "namespace": ns, "repo": "x/y", "content_store": "", "pinned": 0}
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=live))

    assert await store_pin.pin(cfg) == 0

    [row] = written
    assert row["pinned"] == 1 and row["content_store"] == ""
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    assert [str(r["chunk_id"]) for r in rows] == [IDS[0]], "its rows are as they were"
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value={**live, "pinned": 1}))
    with pytest.raises(ValidationError) as refused:
        await store_pin.pin(cfg)
    assert "pinned already" in str(refused.value) and len(written) == 1


async def test_a_pinned_branch_keeps_the_symbol_ids_its_member_row_holds(pin_env: Any) -> None:
    """Two branches share the chunk; the pinned one's own row carries the ids of its member
    row, not the store row's."""
    repo, cfg, _written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    row = {**_row(ns, 0, "a.py", 1, "zero"), "symbol_ids": ["mine"]}
    await write_chunk_rows(repo, ORG, ns, new=[row])
    other = f"{ns}-other"
    monkeypatch.setitem(repos._content_stores, (ORG, other), STORE)
    await write_chunk_rows(
        repo, ORG, other, new=[{**row, "namespace": other, "symbol_ids": ["theirs"]}]
    )

    await store_pin.pin(cfg)

    own = await repo._ch.query_all(
        "SELECT symbol_ids FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": ORG, "n": ns},
    )
    assert [list(r["symbol_ids"]) for r in own] == [["mine"]]


async def test_a_pin_keeps_the_retirements_of_an_interrupted_repair(pin_env: Any) -> None:
    """The member tombstones become tombstones of the branch's own rows, also when the store's
    row of the chunk was freed meanwhile: a repair's evidence is the same after the pin."""
    from server.code.app.index import store_sweep

    repo, cfg, _written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    kept, retired = _row(ns, 0, "a.py", 1, "zero"), _row(ns, 1, "a.py", 5, "one")
    await write_chunk_rows(repo, ORG, ns, new=[kept, retired])
    await write_chunk_rows(
        repo,
        ORG,
        ns,
        gone=retired_after_head("code_chunk_members", await _members(repo, ns, IDS[1])),
    )
    await store_sweep.free_store(ORG, STORE)  # nothing names the retired chunk's store row now

    async def after_head() -> bool:
        return await repo.rows_after_head(ORG, ns, "a" * 40, "", MODEL)

    assert await after_head(), "the shared branch reads the retirement from its member rows"
    assert await store_pin.pin(cfg) == 1
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")

    assert await after_head(), "and the pinned one from its own tombstone"
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}"
        " AND tombstoned_at IS NOT NULL",
        {"o": ORG, "n": ns},
    )
    assert {str(r["chunk_id"]) for r in rows} == {IDS[1]}


@pytest.mark.parametrize(
    "left",
    [
        "b.py under the old model",
        "nothing",
        "nothing, and the store is freed",
        "nothing, and the old model's mapping is removed for the pin",
    ],
)
async def test_a_pin_keeps_a_retirement_under_a_model_with_no_live_row_left(
    pin_env: Any, left: str
) -> None:
    """A repair cut short retired `a.py`, and the branch has no live chunk left under the served
    model, or none at all, also none in the store: after the pin each model still reads the
    retirement, one whose mapping was away during the pin included."""
    import json

    from server.code.app.index import store_sweep
    from server.code.store.index.rows import build_row
    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, _written, monkeypatch = pin_env
    ns, head, old = cfg.namespace, "a" * 40, "old-model"
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    unmapped, table = "mapping" in left, f"loom.code_chunks_old_{TAG}"

    def map_old(on: bool) -> None:
        tables = {old: {"table": table, "dim": 0}} if on else {}
        monkeypatch.setattr(settings, "code_vector_tables", json.dumps(tables))
        code_tables.reset()

    if unmapped:
        await chunk_clone(repo._ch, table, coded=False)
        map_old(True)
    own = str(uuid.uuid4())  # no other test's member row names it, so the freeing takes it
    a = {**_row(ns, 0, "a.py", 1, "zero"), "chunk_id": own, "version": BEFORE_HEAD}
    b = {**_row(ns, 1, "b.py", 1, "one"), "version": BEFORE_HEAD, "embedding_model": old}
    second = b if left.startswith("b.py") else {**a, "embedding_model": old}
    await write_chunk_rows(repo, ORG, ns, new=[a, second])
    await repo.insert_rows(
        "code_files",
        [
            build_row(
                "code_files",
                org=ORG,
                namespace=ns,
                path="a.py",
                chunk_count=1,
                indexed_commit=head,
                version=BEFORE_HEAD,
            )
        ],
    )

    async def evidence() -> dict[str, tuple[bool, bool]]:
        return {
            model: (
                await repo.rows_after_head(ORG, ns, head, "", model),
                await repo.has_retired_file_chunks(ORG, ns, ("a.py",), model),
            )
            for model in (MODEL, old)
        }

    nothing_owed, owed = (False, False), (True, True)
    assert await evidence() == {MODEL: nothing_owed, old: nothing_owed}
    await write_chunk_rows(
        repo,
        ORG,
        ns,
        gone=retired_after_head("code_chunk_members", await _members(repo, ns, own)),
    )
    assert await evidence() == {MODEL: owed, old: owed}

    if "freed" in left:
        await store_sweep.free_store(ORG, STORE)
        assert await evidence() == {MODEL: owed, old: owed}
    if unmapped:
        map_old(False)
    try:
        await store_pin.pin(cfg)
        monkeypatch.setitem(repos._content_stores, (ORG, ns), "")
        if unmapped:
            map_old(True)
        assert await evidence() == {MODEL: owed, old: owed}
    finally:
        monkeypatch.setattr(settings, "code_vector_tables", "")
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_pinned_branch_reconciles_and_deletes_in_the_table_its_model_is_mapped_to(
    pin_env: Any,
) -> None:
    """The served model has a table of its own: after the pin the file's chunks are found there,
    so an unchanged file keeps them, a changed one retires what it lost, and a deleted one is in
    no search."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings
    from tests.integration.store_writes import ingest_file, tombstone_file

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    table = f"loom.code_chunks_live_{TAG}"
    await chunk_clone(repo._ch, table, coded=False)
    mp.setattr(settings, "code_vector_tables", json.dumps({MODEL: {"table": table, "dim": 0}}))
    code_tables.reset()

    async def ingest(source: bytes) -> tuple[int, int]:
        stats = await ingest_file(
            repo,
            ORG,
            ns,
            path="a.py",
            source=source,
            commit_sha="1" * 40,
            embedding_model=MODEL,
            max_chunk_chars=600,
        )
        return stats.chunks_new, stats.chunks_tombstoned

    try:
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
        await store_pin.pin(cfg)
        mp.setitem(repos._content_stores, (ORG, ns), "")
        assert len(await repo.vector_search_chunks(ORG, ns, MODEL, [1.0] * 3072, pool=5)) == 1

        gone = await tombstone_file(repo, ORG, ns, path="a.py", embedding_model=MODEL)
        assert gone.chunks_tombstoned == 1
        assert await repo.vector_search_chunks(ORG, ns, MODEL, [1.0] * 3072, pool=5) == []

        assert await ingest(b"def only():\n    return 1\n") == (1, 0)
        assert await ingest(b"def only():\n    return 1\n") == (0, 0), "the chunk is found"
        assert await ingest(b"def only():\n    return 2\n") == (1, 1), "and the old one retired"
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_pin_leaves_a_finished_retirement_behind(pin_env: Any) -> None:
    """A chunk retired before the head, of a file that has other chunks, is no evidence: the
    pinned branch reads as finished under a model that has no row of the file yet, as an index
    with rows of its own does."""
    from server.code.store.index.rows import build_row

    repo, cfg, _written, monkeypatch = pin_env
    ns, head = cfg.namespace, "a" * 40
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    kept, retired = (
        {**_row(ns, i, "a.py", 1 + 4 * i, t), "version": BEFORE_HEAD}
        for i, t in enumerate(["zero", "one"])
    )
    await write_chunk_rows(repo, ORG, ns, new=[kept, retired])
    (member,) = await _members(repo, ns, IDS[1])
    gone = {**CodeRepo.tombstone_of("code_chunk_members", member), "version": BEFORE_HEAD + 1}
    await write_chunk_rows(repo, ORG, ns, gone=[gone])
    file = {"path": "a.py", "chunk_count": 1, "indexed_commit": head, "version": BEFORE_HEAD}
    await repo.insert_rows("code_files", [build_row("code_files", org=ORG, namespace=ns, **file)])

    await store_pin.pin(cfg)
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")

    for model in (MODEL, "next-model"):
        assert not await repo.rows_after_head(ORG, ns, head, "", model)
        assert not await repo.has_retired_file_chunks(ORG, ns, ("a.py",), model)


async def test_a_pin_reads_what_it_copies_with_sequential_consistency(pin_env: Any) -> None:
    """On a replica that has not received the branch's rows yet, a read without sequential
    consistency finds none: the pin counts, copies, retires and fills the twin with it, so what
    it publishes is whole."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    twin = {f"prefix:3:{MODEL}": {"table": "loom.code_chunks_prefix", "dim": 3}}
    mp.setattr(settings, "code_vector_tables", json.dumps(twin))
    code_tables.reset()
    try:
        kept, retired = _row(ns, 0, "a.py", 1, "zero"), _row(ns, 1, "a.py", 5, "one")
        await write_chunk_rows(repo, ORG, ns, new=[kept, retired])
        gone = retired_after_head("code_chunk_members", await _members(repo, ns, IDS[1]))
        await write_chunk_rows(repo, ORG, ns, gone=gone)
        with mp.context() as lagging:
            behind = lagging_replica(lagging)
            assert await store_pin.pin(cfg) == 1
        assert behind == []
        assert written[0]["pinned"] == 1
    finally:
        code_tables.reset()


def lagging_replica(mp: pytest.MonkeyPatch) -> list[str]:
    """The client on a replica without the chunk rows: a read of them that does not ask for
    sequential consistency finds nothing, and is listed."""
    from server.core.ch import CHClient, sequential_reads_active

    behind: list[str] = []

    def lags(sql: str) -> bool:
        reads = any(f"FROM loom.code_chunk{t}" in sql for t in ("s", "_members"))
        if reads and not sql.startswith("DELETE") and not sequential_reads_active():
            behind.append(sql)
            return True
        return False

    one, every, execute = CHClient.query_one, CHClient.query_all, CHClient.execute

    async def query_one(self: Any, sql: str, *a: Any, **k: Any) -> Any:
        return {"n": 0, "v": 0} if lags(sql) else await one(self, sql, *a, **k)

    async def query_all(self: Any, sql: str, *a: Any, **k: Any) -> Any:
        return [] if lags(sql) else await every(self, sql, *a, **k)

    async def run(self: Any, sql: str, *a: Any, **k: Any) -> Any:
        return 0 if lags(sql) else await execute(self, sql, *a, **k)

    mp.setattr(CHClient, "query_one", query_one)
    mp.setattr(CHClient, "query_all", query_all)
    mp.setattr(CHClient, "execute", run)
    return behind


async def _members(repo: Any, ns: str, chunk_id: str) -> list[dict[str, Any]]:
    return await repo._ch.query_all(
        "SELECT * REPLACE (toString(indexed_commit) AS indexed_commit)"
        " FROM loom.code_chunk_members FINAL WHERE org = {o:String} AND namespace = {n:String}"
        " AND chunk_id = {c:UUID} AND tombstoned_at IS NULL",
        {"o": ORG, "n": ns, "c": chunk_id},
    )


@pytest.mark.parametrize("left", [1, 0], ids=["a chunk left", "no chunk left"])
async def test_a_repair_settled_by_its_member_receipts_stays_settled_after_a_pin(
    pin_env: Any, left: int
) -> None:
    """A repair of the shared branch retires a chunk at the head and records its member row's
    tombstone, which names no model. The file keeps another chunk: the pin leaves the settled
    retirement behind, so the head reads as finished under any model, also one that has no row
    of the file. With no chunk of the file left the retirement is kept, receipt or not: the
    file row still says there are some."""
    from server.code.store.index.repair_evidence import RetiredRow
    from server.code.store.index.rows import build_row

    repo, cfg, _written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    kept, retired = _row(ns, 0, "a.py", 1, "zero"), _row(ns, 1, "a.py", 5, "one")
    await write_chunk_rows(repo, ORG, ns, new=[kept, retired])
    file = {"path": "a.py", "chunk_count": 1, "indexed_commit": "a" * 40, "version": BEFORE_HEAD}
    await repo.insert_rows("code_files", [build_row("code_files", org=ORG, namespace=ns, **file)])
    tombstones = [
        t
        for i in (IDS[1], *([] if left else [IDS[0]]))
        for t in retired_after_head("code_chunk_members", await _members(repo, ns, i))
    ]
    await write_chunk_rows(repo, ORG, ns, gone=tombstones)
    await repo.set_repair_done(
        ORG,
        ns,
        "a" * 40,
        {
            RetiredRow("a.py", "code_chunks", "", "", str(t["chunk_id"]), int(t["version"]))
            for t in tombstones
        },
    )

    async def reads() -> set[tuple[bool, bool]]:
        return {
            (
                await repo.rows_after_head(ORG, ns, "a" * 40, "", model),
                await repo.has_retired_file_chunks(ORG, ns, ("a.py",), model),
            )
            for model in (MODEL, "next-model")
        }

    assert await reads() == {(False, not left)}, "the receipt settles the shared branch's"
    await store_pin.pin(cfg)
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")

    assert await reads() == {(False, not left)}, "and the pinned branch's"


async def test_a_retried_pin_clears_a_copy_left_in_a_table_the_mapping_no_longer_names(
    pin_env: Any,
) -> None:
    """A first try copies a `small` chunk into its mapped `code_` table and fails to publish;
    the member is retired and the mapping removed before the retry. With the mapping back, the
    branch holds no live row of the retired chunk there."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    name = f"loom.code_chunks_mixed_{TAG}"
    await chunk_clone(repo._ch, name, coded=False)
    mapped = json.dumps({"small": {"table": name, "dim": 3}})
    mp.setattr(settings, "code_vector_tables", mapped)
    code_tables.reset()
    try:
        small = {
            **_row(ns, 1, "a.py", 1, "one"),
            "embedding_model": "small",
            "embedding": [1.0, 0.0, 0.0],
            "embedding_dim": 3,
        }
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 5, "zero"), small])
        failed = AsyncMock(side_effect=RuntimeError("the registry write failed"))
        with mp.context() as m:
            m.setattr(store_pin, "_publish", failed)
            with pytest.raises(RuntimeError):
                await store_pin.pin(cfg)
        await write_chunk_rows(
            repo,
            ORG,
            ns,
            gone=[
                CodeRepo.tombstone_of("code_chunk_members", r)
                for r in await _members(repo, ns, IDS[1])
            ],
        )
        mp.setattr(settings, "code_vector_tables", "")
        code_tables.reset()
        await store_pin.pin(cfg)
        mp.setattr(settings, "code_vector_tables", mapped)
        code_tables.reset()

        left = await repo._ch.query_all(
            f"SELECT content FROM {name} FINAL WHERE org = {{o:String}}"
            " AND namespace = {n:String} AND tombstoned_at IS NULL",
            {"o": ORG, "n": ns},
        )
        assert left == []
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")


async def test_a_pin_copies_the_rows_of_a_model_whose_mapping_was_removed(pin_env: Any) -> None:
    """`small` holds a live chunk in its own `code_` table and its mapping is removed before the
    pin. With the mapping back, the branch reads the chunk from rows of its own, as it did from
    the store. A plain MergeTree archive of the chunks under a `code_` name, which no read of a
    chunk table could serve, stops nothing."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    name, archive = f"loom.code_chunks_mixed_{TAG}", f"loom.code_archive_{TAG}"
    await chunk_clone(repo._ch, name, coded=False)
    mapped = json.dumps({"small": {"table": name, "dim": 3}})

    def mapping_is(value: str) -> None:
        mp.setattr(settings, "code_vector_tables", value)
        code_tables.reset()

    async def small() -> list[str]:
        rows = await repo.live_chunks_for_paths(ORG, ns, ["a.py"], "small")
        return [str(r["content_hash"]) for r in rows["a.py"]]

    mapping_is(mapped)
    try:
        await write_chunk_rows(
            repo,
            ORG,
            ns,
            new=[
                _row(ns, 0, "a.py", 1, "one"),
                {
                    **_row(ns, 0, "a.py", 1, "one"),
                    "embedding_model": "small",
                    "embedding": [1.0, 0.0, 0.0],
                    "embedding_dim": 3,
                },
            ],
        )
        await repo._ch.execute(
            f"CREATE TABLE {archive} ENGINE = MergeTree ORDER BY chunk_id"
            f" AS SELECT * FROM loom.code_chunks WHERE org = '{ORG}' AND namespace = '{STORE}'"
        )
        shared = await small()
        assert len(shared) == 1

        mapping_is("")
        assert await store_pin.pin(cfg) == 2
        mp.setitem(repos._content_stores, (ORG, ns), "")
        mapping_is(mapped)

        assert await small() == shared
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")
        await repo._ch.execute(f"DROP TABLE IF EXISTS {archive}")


async def test_a_prefix_twin_is_filled_from_the_table_its_model_is_mapped_to(
    pin_env: Any,
) -> None:
    """The served model's rows are in a clone of the chunk table and its three-wide prefix in
    `loom.code_chunks_prefix`: after the pin the branch has its prefix rows, as after a write."""
    import json

    from server.core.vectors import code_tables
    from server.settings import settings

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    name = f"loom.code_chunks_served_{TAG}"
    twin = f"prefix:3:{MODEL}"
    await chunk_clone(repo._ch, name, coded=False)
    mp.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                MODEL: {"table": name, "dim": 0},
                twin: {"table": "loom.code_chunks_prefix", "dim": 3},
            }
        ),
    )
    code_tables.reset()

    async def twins(namespace: str) -> int:
        row = await repo._ch.query_one(
            "SELECT count() AS n FROM loom.code_chunks_prefix FINAL WHERE org = {o:String}"
            " AND namespace = {n:String} AND embedding_model = {m:String}"
            " AND tombstoned_at IS NULL AND embedding_dim > 0",
            {"o": ORG, "n": namespace, "m": twin},
        )
        return int(row["n"])

    try:
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
        assert await twins(STORE) == 1, "a write fills the twin"
        await store_pin.pin(cfg)
        assert await twins(ns) == 1
        mp.setitem(repos._content_stores, (ORG, ns), "")
        short = await repo.vector_shortlist_ids(ORG, ns, twin, [1.0, 0.0, 0.0], n=5)
        assert [r["path"] for r in short] == ["a.py"]
        full = [1.0] + [0.0] * 3071
        keys = [(str(r["path"]), str(r["chunk_id"])) for r in short]
        rows = await repo.exact_rerank_by_ids(ORG, ns, MODEL, full, keys)
        assert [r["path"] for r in rows] == ["a.py"], "the second stage reads the mapped table"
    finally:
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")


@pytest.mark.parametrize("excluding_last", [True, False])
async def test_a_pinned_branch_copies_a_stub_as_the_store_ranks_it(
    pin_env: Any, excluding_last: bool
) -> None:
    """Two branches name the unembedded `pkg/test_x.py`; the pinned one excludes `test_*.py` and
    wrote its stub with the marker, the other did not. Whichever wrote last, the store holds the
    stub the other wants embedded, and the pin copies it: the pinned branch's recovery sends it.
    A stub only the pinned branch wrote keeps its marker."""
    from server.code.domain.extract.lang_reference import UNEMBEDDED_EMBED_EXCLUDE

    repo, cfg, _written, monkeypatch = pin_env
    ns = cfg.namespace
    other = f"{ns}-other"
    monkeypatch.setitem(repos._content_stores, (ORG, other), STORE)
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    stub = {**_row(ns, 0, "pkg/test_x.py", 1, "a test"), "embedding": [], "embedding_dim": 0}
    alone = {**_row(ns, 1, "pkg/test_y.py", 1, "excl only"), "embedding": [], "embedding_dim": 0}
    order = [other, ns] if excluding_last else [ns, other]
    for n in order:
        marked = n == ns
        rows = [
            {**stub, "namespace": n, "embed_last_error": UNEMBEDDED_EMBED_EXCLUDE if marked else ""}
        ]
        if marked:
            rows.append({**alone, "embed_last_error": UNEMBEDDED_EMBED_EXCLUDE})
        await write_chunk_rows(repo, ORG, n, new=rows)

    await store_pin.pin(cfg)
    monkeypatch.setitem(repos._content_stores, (ORG, ns), "")

    pending = await repo.pending_embed_chunks(ORG, ns, MODEL, 3, 10)
    assert [r["path"] for r in pending] == ["pkg/test_x.py"]


async def test_a_pin_leaves_the_rows_of_a_table_loom_does_not_name(pin_env: Any) -> None:
    """An archive clones the chunk table under a name of its own, adds a column and holds a
    chunk of the branch: no vector destination. The pin deletes nothing there."""
    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    name = f"loom.snapshot_{TAG}"
    await chunk_clone(repo._ch, name, coded=False)
    try:
        await repo._ch.execute(f"ALTER TABLE {name} ADD COLUMN snapshot_tag String")
        await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
        await repo._ch.execute(
            f"INSERT INTO {name} SELECT * REPLACE ('{ns}' AS namespace), 'before'"
            f" FROM (SELECT * FROM loom.code_chunks WHERE org = '{ORG}' AND namespace = '{STORE}')",
        )

        await store_pin.pin(cfg)

        kept = await repo._ch.query_all(
            f"SELECT content FROM {name} WHERE org = {{o:String}} AND namespace = {{n:String}}",
            {"o": ORG, "n": ns},
        )
        assert [r["content"] for r in kept] == ["zero"]
    finally:
        await repo._ch.execute(f"DROP TABLE IF EXISTS {name}")


async def test_a_pin_that_clears_an_earlier_copy_deletes_on_its_journal_path(
    pin_env: Any,
) -> None:
    """Under the strict journal, a pin that deletes an earlier try's chunk rows and the
    lexical rows their insert made raises no bypass: every table is on `code.repo.pin`."""
    from server.core import governance_journal

    repo, cfg, _written, mp = pin_env
    ns = cfg.namespace
    mp.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    await repo.insert_rows("code_chunks", [{**_row(ns, 1, "a.py", 5, "one"), "version": 5}])
    mp.setattr(governance_journal, "STRICT", True)

    assert await store_pin.pin(cfg) == 1


async def test_a_pinned_branchs_search_finds_the_rows_its_pin_copied_past_the_class_graph(
    pin_env: Any,
) -> None:
    """An admin may give a shared branch's namespace the method `hnsw`: the build finds no row
    under it, so its graph is ready while the branch is shared, which its reads never ask.
    The pin copies the rows inside ClickHouse, past the hook that keeps a graph whole
    (`class_index.write_rows`), so it asks for the graph to be built again."""
    from server.core.vectors.index import domain as vi
    from server.core.vectors.index import state as index_state
    from server.core.vectors.index.classes import CLASS_INDEXES
    from server.memory.app import class_index_build
    from tests.integration import _class_vectors, _vector_index

    repo, cfg, _written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=_live(ns)))
    dim = await _class_vectors.width("code")
    vector = [1.0] + [0.0] * (dim - 1)
    row = {**_row(ns, 0, "a.py", 1, "zero"), "embedding": vector, "embedding_dim": dim}
    await write_chunk_rows(repo, ORG, ns, new=[row])
    await index_state.write_method(CLASS_INDEXES["code"], ORG, ns, vi.HNSW, actor="test")
    built = await _vector_index.build_until_ready(
        ORG, ns, model=MODEL, plane=class_index_build.PLANES["code"]
    )
    assert built.build == vi.READY
    index_state.reset_cache()

    assert await store_pin.pin(cfg) == 1

    monkeypatch.setattr(repos, "_content_stores", {})
    index_state.reset_cache()
    # A later write goes through the hook, so the graph then holds a row and is loaded.
    later = {**_row(ns, 1, "b.py", 1, "one"), "embedding": vector, "embedding_dim": dim}
    await repo.insert_rows("code_chunks", [later])
    for _turn in range(2):  # the build's turns load the graph, or begin it again
        await _vector_index.turn(ORG, ns, model=MODEL, plane=class_index_build.PLANES["code"])
    index_state.reset_cache()
    found = await repo.vector_search_chunks(ORG, ns, MODEL, vector, pool=5)
    assert sorted(r["path"] for r in found) == ["a.py", "b.py"]
