"""A file deleted at HEAD leaves no live row behind: tombstone_file retires
its chunks, parser symbols, parser edges, caller guards, declined call sites, contract facts
and file row, each as a newer version of the same key, and forgets the
file's cached header text. Failed disclosure cleanup retains the file row
so a later pass can retry the path."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import ingest, ingest_headers, ingest_stats

PATH = "src/gone.cpp"


def _live(**key: Any) -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "path": PATH, "version": 1, "tombstoned_at": None, **key}


class _Repo:
    def __init__(self, *, fail: str = "", contracts: list[dict[str, Any]] | None = None) -> None:
        self.fail = fail
        self.contracts = contracts or []
        self.inserted: dict[str, list[dict[str, Any]]] = {}
        self.order: list[str] = []
        self.tiers: list[tuple[str, str]] = []

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str, *, with_embedding: bool
    ) -> list[dict[str, Any]]:
        assert with_embedding, "a tombstone keeps the vector the live row had"
        return [_live(chunk_id="c1"), _live(chunk_id="c2")]

    async def live_symbols_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        self.tiers.append(("symbols", tier))
        return [_live(symbol_id="s1", name="f", qualified_name="DB::f")]

    async def live_edges_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        self.tiers.append(("edges", tier))
        return [_live(from_symbol_id="s1", to_symbol_id="s9")]

    async def live_call_guards_for_path(self, org: str, ns: str, path: str) -> list[Any]:
        if self.fail == "guards":
            raise RuntimeError("code_caller_guards unavailable")
        return [_live(from_symbol_id="s1")]

    async def live_call_misses_for_path(self, org: str, ns: str, path: str) -> list[Any]:
        if self.fail == "misses":
            raise RuntimeError("code_call_sites_unresolved unavailable")
        return [_live(callee_name="helper", line=7)]

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        if self.fail == "contracts":
            raise RuntimeError("code_contract_facets unavailable")
        return list(self.contracts)

    async def live_files_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return [_live(path=path, lang="cpp")]

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.order.append(table)
        self.inserted.setdefault(table, []).extend(rows)


def _tombstone(repo: _Repo) -> ingest_stats.FileIngestStats:
    return asyncio.run(
        ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", ["guards", "misses"])
@pytest.mark.parametrize("present", [True, False])
async def test_failed_cleanup_is_selected_at_the_same_git_head(fail, present):
    from server.code.app.index.reconcile import find_stale_paths

    head, blob = "a" * 40, "b" * 40

    class Repo(_Repo):
        def __init__(self):
            super().__init__(fail=fail)
            self.file = _live(lang="cpp", indexed_commit=head, blob_sha=blob, content_hash="c" * 64)

        async def live_files_for_path(self, *_):
            return [self.file]

        async def insert_rows(self, table, rows):
            await super().insert_rows(table, rows)
            if table == "code_files" and rows:
                self.file = rows[-1]

        async def file_identities(self, *_):
            return [(PATH, self.file["indexed_commit"], self.file["blob_sha"])]

    async def tree(*_):
        return {PATH: blob} if present else {}

    repo = Repo()
    stats = await ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")
    assert stats.error
    result = await find_stale_paths(repo, "git", "o", "n", head, ls_tree_blobs=tree)
    assert result.stale == ([PATH] if present else [])
    assert result.gone == ([] if present else [PATH])
    assert repo.file["tombstoned_at"] is None
    repo.fail = ""
    assert not (await ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")).error
    assert repo.file["tombstoned_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("buffered", [False, True])
@pytest.mark.parametrize(
    "failure",
    [
        "code_files",
        "code_chunks",
        "code_symbols",
        "code_edges",
        "code_caller_guards",
        "code_call_sites_unresolved",
        "final-file",
        "marker-response",
    ],
)
async def test_retry_marker_is_durable_before_any_cleanup_write(buffered, failure):
    from server.code.app.index.round_reads import RoundReads

    repo = _Repo()
    original = repo.insert_rows
    failed = False

    async def insert(table, rows):
        nonlocal failed
        if table != "code_files" and rows:
            assert repo.inserted["code_files"][0]["blob_sha"] == "0" * 40
            assert repo.inserted["code_files"][0]["tombstoned_at"] is None
        final_file = table == "code_files" and rows and rows[0].get("tombstoned_at")
        if not failed and (
            table == failure
            or (failure == "final-file" and final_file)
            or (failure == "marker-response" and table == "code_files")
        ):
            failed = True
            if failure == "marker-response":
                await original(table, rows)
            raise ConnectionError("write unavailable")
        await original(table, rows)

    repo.insert_rows = insert
    reads = RoundReads(repo, "o", "n") if buffered else repo
    try:
        stats = await ingest.tombstone_file(reads, "o", "n", path=PATH, embedding_model="m")
        if buffered:
            await reads.flush()
        assert stats.error
    except ConnectionError:
        pass
    assert failed
    if failure == "code_files":
        assert not repo.inserted
    else:
        assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
        assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    repo.insert_rows = original
    assert not (await ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")).error
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_failed_retry_marker_read_leaves_content_intact():
    repo = _Repo()

    async def unavailable(*_):
        raise ConnectionError("file read unavailable")

    repo.live_files_for_path = unavailable
    with pytest.raises(ConnectionError, match="file read unavailable"):
        await ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")
    assert not repo.inserted


def test_every_live_row_of_the_file_gets_a_tombstone_in_its_own_table() -> None:
    repo = _Repo()
    stats = _tombstone(repo)

    assert {t: len(rows) for t, rows in repo.inserted.items()} == {
        "code_chunks": 2,
        "code_symbols": 1,
        "code_edges": 1,
        "code_caller_guards": 1,
        "code_call_sites_unresolved": 1,
        "code_files": 2,
    }
    marker, final = repo.inserted["code_files"]
    assert marker["tombstoned_at"] is None and marker["blob_sha"] == "0" * 40
    assert final["tombstoned_at"] is not None
    for table, rows in repo.inserted.items():
        # a newer version of the same key, marked retired
        assert all(r["version"] > 1 for r in rows)
        if table != "code_files":
            assert all(r["tombstoned_at"] is not None for r in rows)
        assert all(r["path"] == PATH and r["namespace"] == "n" for r in rows)
    assert [r["chunk_id"] for r in repo.inserted["code_chunks"]] == ["c1", "c2"]
    assert [r["callee_name"] for r in repo.inserted["code_call_sites_unresolved"]] == ["helper"]
    # only the parser tier's rows: compiler-tier rows belong to their own pass
    assert repo.tiers == [("symbols", "treesitter"), ("edges", "treesitter")]
    assert (stats.chunks_tombstoned, stats.symbols_tombstoned, stats.edges_tombstoned) == (2, 1, 1)
    assert (stats.guards_tombstoned, stats.misses_tombstoned) == (1, 1)
    assert stats.symbol_names_removed == ["f"] and stats.symbols_tombstoned_ids == ["s1"]
    # a file with no contract row writes nothing to that table
    assert stats.contracts_tombstoned == 0


def test_a_deleted_file_takes_its_contract_rows_before_its_file_row() -> None:
    contracts = [
        _live(facet_kind="http_call", name="GET /v1/orders/{}", ordinal=0, line=12),
        _live(facet_kind="http_call", name="^GET /orders/{}", ordinal=0, line=12),
        _live(facet_kind="pkg_import", name="npm:@acme/orders#Client", ordinal=0, line=1),
    ]
    repo = _Repo(contracts=contracts)
    stats = _tombstone(repo)

    rows = repo.inserted["code_contract_facets"]
    assert [(r["facet_kind"], r["name"], r["line"]) for r in rows] == [
        (c["facet_kind"], c["name"], c["line"]) for c in contracts
    ]
    assert all(r["tombstoned_at"] is not None and r["version"] > 1 for r in rows)
    assert all(r["path"] == PATH and r["namespace"] == "n" for r in rows)
    assert stats.contracts_tombstoned == 3
    # the file row goes last, so a delete cut short is deleted again by the next pass
    assert repo.order.index("code_contract_facets") < len(repo.order) - 1
    assert repo.order[-1] == "code_files"


def test_a_failing_contract_read_fails_the_delete_and_keeps_the_file_row() -> None:
    repo = _Repo(fail="contracts")
    with pytest.raises(RuntimeError, match="code_contract_facets unavailable"):
        _tombstone(repo)
    assert "code_contract_facets" not in repo.inserted
    assert all(row["tombstoned_at"] is None for row in repo.inserted["code_files"])


@pytest.mark.parametrize("fail", ["guards", "misses"])
def test_failed_disclosure_cleanup_keeps_the_file_discoverable_for_retry(fail: str) -> None:
    repo = _Repo(fail=fail)
    stats = _tombstone(repo)
    table = "code_caller_guards" if fail == "guards" else "code_call_sites_unresolved"
    assert table not in repo.inserted
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    assert len(repo.inserted["code_chunks"]) == 2
    assert (stats.guards_tombstoned if fail == "guards" else stats.misses_tombstoned) == 0
    assert stats.error
    repo.fail = ""
    retried = _tombstone(repo)
    assert not retried.error
    assert len(repo.inserted["code_files"]) == 3
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None
    assert repo.inserted[table][0]["tombstoned_at"] is not None


@pytest.mark.parametrize("fail", ["code_caller_guards", "code_call_sites_unresolved"])
def test_a_failed_buffer_flush_cannot_retire_the_retry_anchor(fail: str) -> None:
    from server.code.app.index.round_reads import RoundReads

    repo = _Repo()
    original = repo.insert_rows

    async def fail_write(table, rows):
        if table == fail:
            raise ConnectionError("temporary disclosure write failure")
        await original(table, rows)

    repo.insert_rows = fail_write  # type: ignore[method-assign]

    async def run():
        buffered = RoundReads(repo, "o", "n")  # type: ignore[arg-type]
        try:
            await ingest.tombstone_file(buffered, "o", "n", path=PATH, embedding_model="m")
        except ConnectionError:
            pass
        await buffered.flush()
        assert buffered.unwritten

    asyncio.run(run())
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    repo.insert_rows = original  # type: ignore[method-assign]
    assert not _tombstone(repo).error
    assert len(repo.inserted["code_files"]) == 3
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


def test_the_cached_header_text_of_a_deleted_file_is_forgotten() -> None:
    ingest_headers._header_cache.put(("o", "n", PATH), "struct Gone {};")
    _tombstone(_Repo())
    assert ("o", "n", PATH) not in ingest_headers._header_cache


@pytest.mark.parametrize("table", ["code_caller_guards", "code_call_sites_unresolved"])
@pytest.mark.parametrize("peer_loss", [False, True], ids=["late-flush", "swallowed-flush"])
def test_cached_cleanup_is_durable_before_the_file_tombstone(table, peer_loss):
    from server.code.app.index.round_reads import RoundReads

    repo = _Repo()
    first, second = "src/first.cpp", PATH
    original = repo.insert_rows
    failed = False

    async def insert(name, rows):
        nonlocal failed
        if name == table and not failed:
            failed = True
            raise ConnectionError("temporary disclosure write failure")
        await original(name, rows)

    repo.insert_rows = insert

    async def run():
        buffered = RoundReads(repo, "o", "n")
        buffered._files = {p: [_live(path=p)] for p in [first, second]}
        buffered._symbols = {first: [], second: []}
        buffered._edges = {first: [], second: []}
        for path in [first, second]:
            buffered.cache_chunk_index(path, "m", [])
        buffered._guards = {
            first: [],
            second: [_live(from_symbol_id="s1")] if table == "code_caller_guards" else [],
        }
        buffered._misses = {
            first: [],
            second: [_live(callee_name="helper", line=7)]
            if table == "code_call_sites_unresolved"
            else [],
        }

        async def chunks(*_args, **_kwargs):
            return []

        repo.live_chunks_for_path = chunks
        if peer_loss:
            await buffered.insert_rows(table, [_live()])
            with pytest.raises(ConnectionError):
                await buffered.flush()
        for path in [first, second]:
            try:
                await ingest.tombstone_file(buffered, "o", "n", path=path, embedding_model="m")
            except (ConnectionError, RuntimeError):
                pass
        try:
            await buffered.flush()
        except ConnectionError:
            pass
        assert failed
        assert not any(
            r["path"] == second and r["tombstoned_at"] is not None
            for r in repo.inserted.get("code_files", [])
        )
        repo.insert_rows = original
        assert not (
            await ingest.tombstone_file(repo, "o", "n", path=second, embedding_model="m")
        ).error
        assert any(r["path"] == second for r in repo.inserted["code_files"])

    asyncio.run(run())
