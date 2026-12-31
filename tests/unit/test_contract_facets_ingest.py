"""A file's contract facts follow it in loom.code_contract_facets: the per-file key-diff
(`_reconcile_facets(table="code_contract_facets")`) keeps, rewrites, adds and tombstones
rows in that table only, a round serves a path's live rows it holds and reads any other
path from the store, and a file deleted inside a round takes its rows with it. Every
file that can state a contract fact is key-diffed on ingest whatever the facet ride
rule says, a round prefetches those files' rows only (none in an edges-only round),
`--contract-facets` selects every file whose ingest states contract facts, and its
orphan sweep retires the test facet and contract rows of paths the index no longer holds,
a failed read or batch counted as an error that ends the sweep."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index.ingest import tombstone_file
from server.code.app.index.ingest_reconcile import _reconcile_facets
from server.code.app.index.round_reads import RoundReads
from server.code.domain.contracts import CONTRACT_FACET_KINDS, TS_LANGS, is_contract_path
from server.code.domain.extract import lang_sql_dialect as ld
from server.code.domain.extract.lang_sql_model import Facet
from server.code.store.index import CodeRepo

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

    async def live_registrations_for_path(self, org: str, ns: str, path: str) -> list[Any]:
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
        stats = await tombstone_file(reads, "o", "n", path=path, embedding_model="m")
        # a deleted path was never prefetched: one store read of each facet table
        assert store.reads == [("code_test_facets", path), ("code_contract_facets", path)]
        assert stats.contracts_tombstoned == 2
    # the round wrote what it buffered when it closed, the contract rows before the file row
    tables = [t for t, _ in store.inserted]
    assert tables.index("code_contract_facets") < tables.index("code_files")
    (rows,) = [r for t, r in store.inserted if t == "code_contract_facets"]
    assert len(rows) == 2 and all(r["tombstoned_at"] is not None for r in rows)


# ---------------------------------------------------------------- extraction wired in


class _IngestStore(_Store):
    """`_Store` with the remaining reads a whole `ingest_file` makes."""

    async def live_chunk_index_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def chunks_full_by_ids(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def name_candidates(self, *_: Any) -> dict[str, Any]:
        return {}

    async def paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set()

    def written(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserted if t == table for r in rows]


async def _ingest_one(store: _IngestStore, path: str, source: str) -> None:
    from server.code.app.index.ingest import ingest_file

    stats = await ingest_file(
        store, "o", "n", path=path, source=source.encode(), commit_sha=SHA, embedding_model="m"
    )
    assert not stats.error and not stats.skipped


@pytest.mark.parametrize(
    ("path", "parsed_as"),
    [
        ("src/a.ts", "typescript"),
        ("src/a.tsx", "typescript"),
        ("src/a.mjs", "javascript"),
        ("src/App.vue", "javascript"),
        ("src/App.svelte", "javascript"),
        ("src/Page.astro", "typescript"),
        ("src/app.component.html", "typescript"),
        ("app/a.py", "python"),
        ("cmd/a.go", "go"),
        ("src/A.java", "java"),
        ("api/a.proto", "proto"),
        ("api/a.thrift", "thrift"),
        ("api/schema.graphql", "graphql"),
        ("package.json", "config"),
        ("svc/pyproject.toml", "config"),
        ("go.mod", "config"),
    ],
)
def test_every_contract_language_and_manifest_is_a_contract_path(path: str, parsed_as: str) -> None:
    """By the language its parse has, which ingest keys on, and by the one its path has
    alone, which the backfill selects by."""
    from server.code.app.index.ingest_parse import detect_lang, parse_for_ingest

    pf, _ = parse_for_ingest(path, b"")
    assert pf is not None and pf.lang == parsed_as
    assert is_contract_path(path, pf.lang)
    assert is_contract_path(path, detect_lang(path, b""))


@pytest.mark.parametrize("path", ["src/a.rs", "src/A.kt", "README.md", "q.sql", "conf/x.json"])
def test_other_files_are_not_contract_paths(path: str) -> None:
    from server.code.app.index.ingest_parse import detect_lang

    assert not is_contract_path(path, detect_lang(path, b""))


def test_the_typescript_pair_is_the_one_ingest_parses() -> None:
    from server.code.app.index import ingest_parse

    assert ingest_parse.TS_LANGS == TS_LANGS


def test_chunks_and_facets_returns_the_contract_facts_apart(monkeypatch: Any) -> None:
    from server.code.app.index import ingest_chunks
    from server.code.app.index.ingest_parse import parse_for_ingest
    from server.code.domain.extract import contract_facets as cf

    source = b'export const get = (id) => fetch("/v1/orders/" + id);\n'
    pf, err = parse_for_ingest("src/orders.ts", source)
    assert pf is not None
    calls: list[str] = []
    real = cf.contract_facets
    monkeypatch.setattr(cf, "contract_facets", lambda p, path: calls.append(path) or real(p, path))

    ingest_chunks._chunks_for(pf, "src/orders.ts", source, 6000, None, err)
    assert calls == []  # the chunk stage alone (a round's model prefetch) computes none
    *_, facets, contracts = ingest_chunks.chunks_and_facets(
        pf, "src/orders.ts", source, 6000, None, err
    )
    assert calls == ["src/orders.ts"]
    assert {f.kind for f in contracts} == {"http_call"}
    assert not {f.kind for f in facets} & CONTRACT_FACET_KINDS


def test_a_failing_extraction_costs_the_file_only_its_contract_facts(monkeypatch: Any) -> None:
    from server.code.app.index import ingest_chunks
    from server.code.app.index.ingest_parse import parse_for_ingest
    from server.code.domain.extract import contract_facets as cf

    def boom(*_: Any) -> list[Facet]:
        raise RecursionError("deep")

    monkeypatch.setattr(cf, "contract_facets", boom)
    source = b'export function list() {\n  return fetch("/v1/orders");\n}\n'
    pf, _ = parse_for_ingest("src/a.ts", source)
    assert pf is not None
    chunks, _, _, contracts = ingest_chunks.chunks_and_facets(pf, "src/a.ts", source, 6000)
    assert chunks and contracts == []


async def test_a_proto_file_reconciles_its_contracts_outside_the_facet_ride_rule() -> None:
    from server.code.app.index.ingest_parse import _facets_ride_symbols, parse_for_ingest

    path = "acme/orders/v1/orders.proto"
    source = 'syntax = "proto3";\npackage acme.orders.v1;\nmessage OrderRequest {\n}\n'
    pf, _ = parse_for_ingest(path, source.encode())
    assert pf is not None and not _facets_ride_symbols(pf, path, False, [])
    store = _IngestStore()
    await _ingest_one(store, path, source)
    assert ("code_contract_facets", path) in store.reads
    assert ("code_test_facets", path) not in store.reads
    assert sorted(r["name"] for r in store.written("code_contract_facets")) == [
        "proto:acme.orders.v1.OrderRequest",
        "~proto:acme.orders.v1.OrderRequest",
    ]
    assert all(
        r["line"] == 3 and r["tombstoned_at"] is None for r in store.written("code_contract_facets")
    )


async def test_a_file_that_loses_its_last_call_tombstones_its_row() -> None:
    path = "src/orders.ts"
    store = _IngestStore(contracts={path: [_live(path, "http_call", "GET /v1/orders", line=1)]})
    await _ingest_one(store, path, "export const list = () => [];\n")
    (row,) = store.written("code_contract_facets")
    assert (row["name"], row["line"]) == ("GET /v1/orders", 1)
    assert row["tombstoned_at"] is not None
    # the contract rows go before the file row, which the ingest writes last
    tables = [t for t, _ in store.inserted]
    assert tables.index("code_contract_facets") < tables.index("code_files")


async def test_a_file_that_states_nothing_and_held_nothing_writes_no_contract_row() -> None:
    store = _IngestStore()
    await _ingest_one(store, "src/plain.ts", "export const a = 1;\n")
    assert ("code_contract_facets", "src/plain.ts") in store.reads
    assert store.written("code_contract_facets") == []


class _RoundRepo:
    """Answers every round-wide read with no rows and records the paths each one asked."""

    def __init__(self) -> None:
        self.asked: dict[str, list[list[str]]] = {}

    def __getattr__(self, method: str) -> Any:
        async def read(org: str, ns: str, paths: list[str], *_: Any) -> dict[str, Any]:
            self.asked.setdefault(method, []).append(sorted(paths))
            return {p: [] for p in paths}

        return read

    async def name_candidate_views(self, *_: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {}, {}


async def test_a_round_prefetches_the_contract_rows_of_contract_paths_only() -> None:
    repo = _RoundRepo()
    reads = RoundReads(repo, "o", "n")
    await reads.prefetch(
        {
            "src/a.ts": b"export const a = 1;\n",
            "api/o.proto": b'syntax = "proto3";\nmessage A {}\n',
            "package.json": b'{"name": "x"}',
            "src/lib.rs": b"fn main() {}\n",
            "README.md": b"# x\n",
        }
    )
    assert repo.asked["live_contracts_for_paths"] == [["api/o.proto", "package.json", "src/a.ts"]]
    assert len(repo.asked["live_facets_for_paths"][0]) == 5
    assert reads._contracts == {p: [] for p in ("api/o.proto", "package.json", "src/a.ts")}


async def test_an_edges_only_round_reads_no_contract_row() -> None:
    repo = _RoundRepo()
    reads = RoundReads(repo, "o", "n")
    await reads.prefetch({"src/a.ts": b"export const a = 1;\n"}, edges_only=True)
    assert "live_contracts_for_paths" not in repo.asked
    assert repo.asked["live_edges_for_paths"] == [["src/a.ts"]]


async def test_a_round_with_no_contract_path_reads_no_contract_row() -> None:
    repo = _RoundRepo()
    reads = RoundReads(repo, "o", "n")
    await reads.prefetch({"src/lib.rs": b"fn main() {}\n", "README.md": b"# x\n"})
    assert "live_contracts_for_paths" not in repo.asked
    assert "live_facets_for_paths" in repo.asked


# ---------------------------------------------------------------- the orphan sweep


class _Orphans(_Store):
    """Paths whose contract facts, and test facets (`tests`), outlived their file."""

    tombstone_of = staticmethod(CodeRepo.tombstone_of)

    def __init__(self, orphans: list[str], tests: tuple[str, ...] = ()) -> None:
        super().__init__(
            contracts={p: [_live(p, "http_call", f"GET /v1/{p}")] for p in orphans},
            facets={p: [_live(p, "env_var", "ALPHA_MODE")] for p in tests},
        )
        self.asked: list[tuple[str, int, int]] = []
        self.batches: list[tuple[str, int]] = []

    def _held(self, table: str) -> dict[str, list[dict[str, Any]]]:
        return self.facets if table == "code_test_facets" else self.contracts

    async def orphan_facet_paths(
        self, org: str, ns: str, table: str, grace_s: int, limit: int
    ) -> list[str]:
        self.asked.append((table, grace_s, limit))
        return sorted(p for p, rows in self._held(table).items() if rows)[:limit]

    async def live_contracts_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        self.batches.append(("code_contract_facets", len(paths)))
        return {p: list(self.contracts.get(p, [])) for p in paths}

    async def live_facets_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        self.batches.append(("code_test_facets", len(paths)))
        return {p: list(self.facets.get(p, [])) for p in paths}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        await super().insert_rows(table, rows)
        for r in rows:
            self._held(table)[r["path"]] = []


def _tombstoned(store: _Orphans, table: str) -> list[dict[str, Any]]:
    return [r for t, batch in store.inserted if t == table for r in batch]


async def test_the_orphan_sweep_retires_the_rows_of_paths_the_index_no_longer_holds(
    capsys: Any, monkeypatch: Any
) -> None:
    from server.cli import code_backfill
    from server.settings import settings

    monkeypatch.setattr(code_backfill, "_ORPHANS_PER_READ", 100)
    store = _Orphans([f"src/gone{i:03}.ts" for i in range(250)])
    counters: dict[str, int] = {}
    await code_backfill._retire_orphan_facets(
        SimpleNamespace(repo=store, org="o", ns="n"), counters
    )

    grace = 2 * int(settings.code_ingest_max_pass_seconds)
    # a read that came back full is read again, until both come back short
    tables = ("code_test_facets", "code_contract_facets")
    assert store.asked == [(table, grace, 100) for _ in range(3) for table in tables]
    assert store.batches == [("code_contract_facets", n) for n in (100, 100, 50)]
    rows = _tombstoned(store, "code_contract_facets")
    assert len(rows) == 250 and all(r["tombstoned_at"] is not None for r in rows)
    assert {r["path"] for r in rows} == {f"src/gone{i:03}.ts" for i in range(250)}
    assert counters["orphans_retired"] == 250
    assert (
        "retired the test facets and contract facts of 250 files the index no longer holds"
        in capsys.readouterr().out
    )


async def test_contract_facets_retires_an_orphan_test_facet_too(capsys: Any) -> None:
    from server.cli import code_backfill

    store = _Orphans(["src/gone.ts"], tests=("tests/gone_test.py", "src/gone.ts"))
    counters: dict[str, int] = {}
    await code_backfill._retire_orphan_facets(
        SimpleNamespace(repo=store, org="o", ns="n"), counters
    )

    facets = _tombstoned(store, "code_test_facets")
    assert {(r["path"], r["name"]) for r in facets} == {
        ("tests/gone_test.py", "ALPHA_MODE"),
        ("src/gone.ts", "ALPHA_MODE"),
    }
    assert [r["path"] for r in _tombstoned(store, "code_contract_facets")] == ["src/gone.ts"]
    assert all(r["tombstoned_at"] is not None for r in facets)
    assert counters["orphans_retired"] == 2  # files, each counted once
    assert (
        "retired the test facets and contract facts of 2 files the index no longer holds"
        in capsys.readouterr().out
    )


class _FailingBatch(_Orphans):
    """The second read of contract rows fails."""

    async def live_contracts_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        if len(self.batches) == 1:
            self.batches.append(("code_contract_facets", len(paths)))
            raise TimeoutError("read timed out")
        return await super().live_contracts_for_paths(org, ns, paths)


async def test_a_failed_orphan_batch_is_an_error_and_ends_the_sweep(
    capsys: Any, monkeypatch: Any
) -> None:
    from server.cli import code_backfill

    monkeypatch.setattr(code_backfill, "_ORPHANS_PER_READ", 100)
    store = _FailingBatch([f"src/gone{i:03}.ts" for i in range(250)])
    counters = {"errors": 0}
    await code_backfill._retire_orphan_facets(
        SimpleNamespace(repo=store, org="o", ns="n"), counters
    )

    assert store.batches == [("code_contract_facets", 100)] * 2
    paths = {r["path"] for r in _tombstoned(store, "code_contract_facets")}
    assert paths == {f"src/gone{i:03}.ts" for i in range(100)}
    assert counters == {"errors": 1, "orphans_retired": 100}
    out = capsys.readouterr()
    assert "! retire the orphan facet rows: TimeoutError: read timed out" in out.err
    assert "retired the test facets and contract facts of 100 files" in out.out


async def test_a_failed_orphan_read_is_an_error_and_retires_nothing(capsys: Any) -> None:
    from server.cli import code_backfill

    store = _Orphans(["src/gone.ts"])

    async def fails(org: str, ns: str, table: str, grace_s: int, limit: int) -> list[str]:
        raise TimeoutError("read timed out")

    store.orphan_facet_paths = fails  # type: ignore[method-assign]
    counters = {"errors": 0}
    await code_backfill._retire_orphan_facets(
        SimpleNamespace(repo=store, org="o", ns="n"), counters
    )

    assert counters == {"errors": 1, "orphans_retired": 0} and store.inserted == []
    assert "! retire the orphan facet rows: TimeoutError" in capsys.readouterr().err


async def test_the_orphan_read_binds_the_grace_and_the_live_file_set(monkeypatch: Any) -> None:
    from server.cli.code_backfill import _ORPHANS_PER_READ, _retire_orphan_facets
    from server.settings import settings
    from tests.unit.ch_fake import RecordingCH

    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 600)
    ch = RecordingCH().on("SELECT path", [{"path": "src/gone.ts"}]).on("path IN", [])
    await _retire_orphan_facets(SimpleNamespace(repo=CodeRepo(ch), org="o", ns="n"), counters := {})
    reads = ch.statements("GROUP BY path")
    assert len(reads) == 2
    for read, table in zip(reads, ("code_test_facets", "code_contract_facets"), strict=True):
        sql = " ".join(read.sql.split())
        assert read.params == {"org": "o", "ns": "n", "grace_s": 1200, "limit": _ORPHANS_PER_READ}
        assert f"FROM loom.{table} FINAL" in sql
        assert (
            "path NOT IN ( SELECT path FROM loom.code_files FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND tombstoned_at IS NULL )"
        ) in sql
        assert (
            "HAVING max(version) < toUnixTimestamp64Nano(now64(9)) - {grace_s:UInt32} * 1000000000"
        ) in sql
        assert sql.endswith(
            "LIMIT {limit:UInt32} SETTINGS use_skip_indexes_if_final_exact_mode = 0"
        )
    # a path whose rows went meanwhile is not counted
    assert counters["orphans_retired"] == 0
    assert ch.inserted("code_contract_facets") == ch.inserted("code_test_facets") == []


async def test_the_orphan_read_takes_no_other_table() -> None:
    from tests.unit.ch_fake import RecordingCH

    with pytest.raises(ValueError, match="not a facet table"):
        await CodeRepo(RecordingCH()).orphan_facet_paths("o", "n", "code_files", 60, 10)


# ---------------------------------------------------------------- the backfill flag


async def test_the_contract_backfill_takes_every_contract_file_under_the_prefixes(
    monkeypatch: Any, capsys: Any
) -> None:
    import argparse

    from server.cli import code_backfill
    from server.code.app.index import gitrepo

    async def ls_tree(git_dir: str, sha: str) -> list[str]:
        return [
            "src/api.ts",
            "src/App.vue",
            "src/Page.astro",
            "src/notes.md",
            "proto/a.proto",
            "lib/c.py",
        ]

    monkeypatch.setattr(gitrepo, "ls_tree", ls_tree)
    cfg = SimpleNamespace(git_dir="/g", path_prefixes=("src/", "proto/"))
    run = argparse.Namespace(limit=0, contract_facets=True)
    # a repair says nothing about the files it leaves out, so nothing is retired
    paths, tree = await code_backfill._backfill_paths(cfg, run, "c" * 40)
    assert sorted(paths) == ["proto/a.proto", "src/App.vue", "src/Page.astro", "src/api.ts"]
    assert tree is None
    assert "repair mode: 4 files that can state a contract fact" in capsys.readouterr().out


async def test_the_contract_backfill_takes_every_file_whose_ingest_states_contract_facts(
    monkeypatch: Any,
) -> None:
    """A file parsed through another language's lane (a component as TypeScript) has a
    language by its path alone that the backfill selects by: every extension the
    extension table names is selected exactly when its parse is a contract path."""
    import argparse

    from server.cli import code_backfill
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest_parse import parse_for_ingest
    from server.code.domain.extract.lang_detect import LANG_BY_EXTENSION

    tree = [f"src/a{ext}" for ext in LANG_BY_EXTENSION]
    tree += ["src/a.py", "src/a.component.html", "src/a.md", "go.mod", "package.json"]

    async def ls_tree(git_dir: str, sha: str) -> list[str]:
        return tree

    monkeypatch.setattr(gitrepo, "ls_tree", ls_tree)
    run = argparse.Namespace(limit=0, contract_facets=True)
    paths, _ = await code_backfill._backfill_paths(
        SimpleNamespace(git_dir="/g", path_prefixes=()), run, "c" * 40
    )
    ingested = {
        p for p in tree if (pf := parse_for_ingest(p, b"")[0]) and is_contract_path(p, pf.lang)
    }
    assert set(paths) == ingested
    assert {"src/a.vue", "src/a.svelte", "src/a.astro", "src/a.component.html"} <= ingested


@pytest.mark.parametrize(
    ("other", "refused"),
    [
        ({"paths_file": "repair.txt"}, "--contract-facets re-reads every file that can state"),
        ({"limit": 5}, "--contract-facets re-reads every file that can state"),
        ({"languages": ("csharp",)}, "--languages and --contract-facets each choose the files"),
    ],
    ids=["paths-file", "limit", "languages"],
)
def test_the_contract_backfill_is_not_taken_with_another_choice_of_files(
    monkeypatch: Any, tmp_path: Any, capsys: Any, other: dict[str, Any], refused: str
) -> None:
    from tests.unit.test_cli_backfill_second_pass import _backfill, _harness

    store, plan = _harness(monkeypatch, tmp_path, ["src/a.ts"])
    assert _backfill(contract_facets=True, **other) == 2
    assert refused in capsys.readouterr().err
    assert plan["batches"] == [] and store.state == {}
