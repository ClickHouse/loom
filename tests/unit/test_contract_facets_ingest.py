"""A file's contract facts follow it in loom.code_contract_facets: the per-file key-diff
(`_reconcile_facets(table="code_contract_facets")`) keeps, rewrites, adds and tombstones
rows in that table only, a round serves a path's live rows it holds and reads any other
path from the store, and a file deleted inside a round takes its rows with it."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.ingest import tombstone_file
from server.code.app.index.ingest_reconcile import _reconcile_facets
from server.code.app.index.round_reads import RoundReads
from server.code.domain.extract import lang_sql_dialect as ld
from server.code.domain.extract.lang_sql_model import Facet

SHA = "b" * 40


def _live(path: str, kind: str, name: str, *, line: int = 3, conf: float = 1.0) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "facet_kind": kind,
        "name": name,
        "path": path,
        "ordinal": 0,
        "line": line,
        "confidence": conf,
        "indexed_commit": "a" * 40,
        "tombstoned_at": None,
        "created_at": None,
        "version": 1,
    }


class _Store:
    """The repository: each table's live rows per path, every per-path read and every
    insert recorded with its table."""

    def __init__(
        self,
        *,
        contracts: dict[str, list[dict[str, Any]]] | None = None,
        facets: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.contracts = contracts or {}
        self.facets = facets or {}
        self.reads: list[tuple[str, str]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        self.reads.append(("code_contract_facets", path))
        return list(self.contracts.get(path, []))

    async def live_facets_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        self.reads.append(("code_test_facets", path))
        return list(self.facets.get(path, []))

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str, *, with_embedding: bool = False
    ) -> list[dict[str, Any]]:
        return []

    async def live_symbols_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        return []

    async def live_edges_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        return []

    async def live_call_guards_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return []

    async def live_call_misses_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return []

    async def live_files_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return [{"org": "o", "namespace": "n", "path": path, "version": 1, "tombstoned_at": None}]

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))


async def test_the_contract_key_diff_writes_only_the_contract_table() -> None:
    path = "src/orders.ts"
    store = _Store(
        contracts={
            path: [
                _live(path, "http_call", "GET /v1/orders/{}", line=4),  # unchanged
                _live(path, "http_call", "POST /v1/orders", line=9),  # moved
                _live(path, "http_call", "DELETE /v1/orders/{}", line=20),  # vanished
            ]
        },
        facets={path: [_live(path, "http_route", "GET /v1/orders/{}")]},
    )
    parse = [
        Facet("http_call", "GET /v1/orders/{}", 0, 4, 1.0),
        Facet("http_call", "POST /v1/orders", 0, 11, 1.0),
        Facet("pkg_import", "npm:@acme/orders#Client", 0, 1, 0.9),  # new
    ]
    wrote = await _reconcile_facets(store, "o", "n", path, parse, SHA, table="code_contract_facets")

    assert wrote
    assert store.reads == [("code_contract_facets", path)]
    ((table, rows),) = store.inserted
    assert table == "code_contract_facets"
    got = {(r["facet_kind"], r["name"]): r for r in rows}
    assert set(got) == {
        ("http_call", "POST /v1/orders"),
        ("pkg_import", "npm:@acme/orders#Client"),
        ("http_call", "DELETE /v1/orders/{}"),
    }
    moved = got[("http_call", "POST /v1/orders")]
    assert (moved["line"], moved["indexed_commit"], moved["tombstoned_at"]) == (11, SHA, None)
    new = got[("pkg_import", "npm:@acme/orders#Client")]
    assert (new["path"], new["confidence"], new["tombstoned_at"]) == (path, 0.9, None)
    gone = got[("http_call", "DELETE /v1/orders/{}")]
    assert gone["tombstoned_at"] is not None and gone["version"] > 1 and gone["line"] == 20


async def test_a_parse_that_yields_the_live_rows_writes_nothing() -> None:
    path = "src/orders.ts"
    store = _Store(contracts={path: [_live(path, "http_call", "GET /v1/orders/{}", line=4)]})
    parse = [Facet("http_call", "GET /v1/orders/{}", 0, 4, 1.0)]
    wrote = await _reconcile_facets(store, "o", "n", path, parse, SHA, table="code_contract_facets")
    assert not wrote and store.inserted == []


async def test_the_folder_dialect_is_kept_only_among_test_facets() -> None:
    """A folder-inherited `dialect` row survives a parse that decides no dialect in
    code_test_facets; the contract table keeps no row the parse did not yield."""
    path = "q.sql"
    folder = _live(path, ld.FACET_DIALECT, "postgres", line=1, conf=ld.CONF_FOLDER)
    store = _Store(facets={path: [folder]}, contracts={path: [folder]})

    assert not await _reconcile_facets(store, "o", "n", path, [], SHA, table="code_test_facets")
    assert await _reconcile_facets(store, "o", "n", path, [], SHA, table="code_contract_facets")
    ((table, (row,)),) = store.inserted
    assert table == "code_contract_facets" and row["tombstoned_at"] is not None


async def test_the_table_is_named_on_every_call() -> None:
    with pytest.raises(TypeError, match="table"):
        await _reconcile_facets(_Store(), "o", "n", "a.ts", [], SHA)


async def test_a_round_serves_the_rows_it_holds_and_reads_the_store_for_any_other_path() -> None:
    held = [_live("src/a.ts", "http_call", "GET /v1/a")]
    store = _Store(contracts={"src/b.ts": [_live("src/b.ts", "http_call", "GET /v1/b")]})
    reads = RoundReads(store, "o", "n")
    reads._contracts = {"src/a.ts": held}

    assert await reads.live_contracts_for_path("o", "n", "src/a.ts") == held
    assert (reads.hits, reads.misses, store.reads) == (1, 0, [])
    got = await reads.live_contracts_for_path("o", "n", "src/b.ts")
    assert [r["name"] for r in got] == ["GET /v1/b"]
    assert (reads.hits, reads.misses) == (1, 1)
    assert store.reads == [("code_contract_facets", "src/b.ts")]
    # another namespace is never answered from the round's rows, even for a path it holds
    reads._contracts["src/a.ts"] = held
    await reads.live_contracts_for_path("o", "other", "src/a.ts")
    assert store.reads[-1] == ("code_contract_facets", "src/a.ts")
    assert (reads.hits, reads.misses) == (1, 2)


async def test_a_file_deleted_in_a_round_reads_its_contract_rows_once_and_retires_them() -> None:
    path = "src/gone.ts"
    store = _Store(
        contracts={
            path: [
                _live(path, "http_call", "GET /v1/orders/{}"),
                _live(path, "http_call", "~GET /v1/orders/{}"),
            ]
        }
    )
    async with RoundReads(store, "o", "n") as reads:
        misses = reads.misses
        stats = await tombstone_file(reads, "o", "n", path=path, embedding_model="m")
        # a deleted path was never prefetched: one store read
        assert store.reads == [("code_contract_facets", path)]
        assert reads.misses > misses
        assert stats.contracts_tombstoned == 2
    # the round wrote what it buffered when it closed, the contract rows before the file row
    tables = [t for t, _ in store.inserted]
    assert tables.index("code_contract_facets") < tables.index("code_files")
    (rows,) = [r for t, r in store.inserted if t == "code_contract_facets"]
    assert len(rows) == 2 and all(r["tombstoned_at"] is not None for r in rows)
