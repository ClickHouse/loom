"""A round reads a refused path's rows once, with them those of its paths no parser reads
outside an edges-only round, and with a chunk model its chunk rows and the reuse namespace's
vectors once. A round writes its buffer before a keyed read only when a buffered row carries
one of the read's keys. The rows each file sees are the rows its own statements return."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index.ingest import ingest_file, tombstone_file
from server.code.app.index.round_reads import RoundReads
from server.settings import settings
from tests.unit.code_fixtures import NODE_SCRIPT

ORG, NS, MODEL, SOURCE_NS = "o", "n", "m", "trunk"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00"  # the denylist refuses a binary file before the parse


class _Repo:
    """Counts each statement; `live` is the chunk index per path, `vectors` the reuse
    namespace's rows per path."""

    def __init__(
        self,
        live: dict[str, list[dict[str, Any]]] | None = None,
        vectors: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.inserted: list[str] = []
        self.live = live or {}
        self.vectors = vectors or {}

    async def _empty(self, method: str, paths: list[str]) -> dict[str, list[dict[str, Any]]]:
        self.calls.append(method)
        return {p: [] for p in paths}

    async def live_edges_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        return await self._empty("live_edges_for_paths", paths)

    async def live_symbols_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        return await self._empty("live_symbols_for_paths", paths)

    async def live_call_misses_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return await self._empty("live_call_misses_for_paths", paths)

    async def live_call_guards_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return await self._empty("live_call_guards_for_paths", paths)

    async def live_facets_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return await self._empty("live_facets_for_paths", paths)

    async def live_chunk_index_for_paths(
        self, org: str, ns: str, paths: list[str], model: str
    ) -> Any:
        self.calls.append(f"live_chunk_index_for_paths:{','.join(sorted(paths))}")
        return {p: list(self.live.get(p, [])) for p in paths}

    async def live_contracts_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        self.calls.append(f"live_contracts_for_paths:{','.join(sorted(paths))}")
        return {p: [] for p in paths}

    async def live_registrations_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        self.calls.append(f"live_registrations_for_paths:{','.join(sorted(paths))}")
        return {p: [] for p in paths}

    async def live_files_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        self.calls.append(f"live_files_for_paths:{','.join(sorted(paths))}")
        return {p: [] for p in paths}

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str, **kw: Any
    ) -> Any:
        self.calls.append(f"live_chunks_for_path:{path}")
        return [{"path": path}]

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> Any:
        self.calls.append(f"live_contracts_for_path:{path}")
        return []

    async def live_registrations_for_path(self, org: str, ns: str, path: str) -> Any:
        self.calls.append(f"live_registrations_for_path:{path}")
        return []

    async def live_files_for_path(self, org: str, ns: str, path: str) -> Any:
        self.calls.append(f"live_files_for_path:{path}")
        return []

    async def embeddings_for_paths(
        self, org: str, ns: str, *, embedding_model: str, paths: list[str], limit: int
    ) -> Any:
        assert (ns, embedding_model) == (SOURCE_NS, MODEL)
        self.calls.append(f"embeddings_for_paths:{','.join(sorted(paths))}")
        rows = [dict(r, path=p) for p in sorted(paths) for r in self.vectors.get(p, [])]
        return rows[:limit]

    async def embeddings_for_texts(
        self, org: str, ns: str, *, embedding_model: str, path: str, content_hashes: list[str]
    ) -> Any:
        self.calls.append(f"embeddings_for_texts:{path}")
        return [r for r in self.vectors.get(path, []) if r["content_hash"] in content_hashes]

    async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
        self.calls.append(f"name_candidate_views:{','.join(names)}")
        return {}, {}

    async def return_types_for_qualified(self, org: str, ns: str, names: list[str]) -> Any:
        self.calls.append("return_types_for_qualified")
        return {}

    async def declared_types_for_symbols(self, org: str, ns: str, keys: list[Any]) -> Any:
        self.calls.append("declared_types_for_symbols")
        return {}

    async def edges_for_symbols(self, org: str, ns: str, symbol_ids: list[str], **kw: Any) -> Any:
        self.calls.append("edges_for_symbols")
        return []

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append(table)


def _vector(content_hash: str, text: str) -> dict[str, Any]:
    return {"content_hash": content_hash, "context_text": text, "embedding": [1.0, 0.0]}


SOURCES = {"a.py": b"X = 1\n", "b.py": b"Y = 2\n", "logo.png": PNG}


def _round_read_of(calls: list[str], method: str, path: str) -> bool:
    """Whether a round read of `method` (one `*_for_paths` statement) named `path`."""
    return any(c.startswith(f"{method}:") and path in c.split(":", 1)[1].split(",") for c in calls)


@pytest.mark.parametrize("model", ["", MODEL])
def test_a_refused_path_is_tombstoned_from_the_rounds_reads(model: str) -> None:
    """The round reads a refused path's contract facts, registration facts and file row with
    its other live rows, with a chunk model or without one (the commit pass), so its
    tombstone sends no read of its own but, without a model, its chunk read."""

    async def go() -> tuple[_Repo, RoundReads]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=model)
        await tombstone_file(reads, ORG, NS, path="logo.png", embedding_model=MODEL)
        return repo, reads

    repo, reads = asyncio.run(go())
    for method in ("live_contracts_for_paths", "live_registrations_for_paths"):
        assert _round_read_of(repo.calls, method, "logo.png")
    assert "live_files_for_paths:logo.png" in repo.calls
    per_path = [c for c in repo.calls if c.split(":")[0].endswith("_for_path")]
    assert per_path == ([] if model else ["live_chunks_for_path:logo.png"])


class _NoChunks(_Repo):
    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str, **kw: Any
    ) -> Any:
        self.calls.append(f"live_chunks_for_path:{path}")
        return []


@pytest.mark.parametrize("model", ["", MODEL])
def test_a_path_no_parser_reads_is_retired_from_the_rounds_reads(model: str) -> None:
    """`ingest_file` retires a path no parser reads as it does a refused one
    (`tombstone_file`). The round reads the path's contract facts, registration facts and
    file row with its other live rows, and with a chunk model (the reconcile, a backfill)
    its chunk index, so the retire of a path that holds no row sends no statement of its
    own, but its chunk read in a round without a model (the commit pass, a first index)."""

    async def go() -> tuple[_Repo, RoundReads, Any]:
        repo = _NoChunks()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch({**SOURCES, "bin/grep": NODE_SCRIPT}, embedding_model=model)
        stats = await ingest_file(
            reads,
            ORG,
            NS,
            path="bin/grep",
            source=NODE_SCRIPT,
            commit_sha="c" * 40,
            embedding_model=MODEL,
            parsed=reads.parsed.get("bin/grep"),
        )
        await reads.flush()
        return repo, reads, stats

    repo, reads, stats = asyncio.run(go())
    assert reads.parsed["bin/grep"] == (None, "") and stats.skipped
    for method in (
        "live_contracts_for_paths",
        "live_registrations_for_paths",
        "live_files_for_paths",
    ):
        assert _round_read_of(repo.calls, method, "bin/grep")
    per_path = [c for c in repo.calls if c.split(":")[0].endswith("_for_path")]
    assert per_path == ([] if model else ["live_chunks_for_path:bin/grep"])
    assert repo.inserted == [] and reads.misses == 0


def test_one_contract_read_serves_the_parsed_and_the_retired_paths() -> None:
    """A round's contract read names its parsed contract paths, the paths its parse left out
    and the paths no parser reads in one statement, and answers each path's read."""
    sources = {"package.json": b'{"name": "x"}', "logo.png": PNG, "bin/grep": NODE_SCRIPT}

    async def go() -> tuple[_Repo, list[Any]]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(sources, embedding_model=MODEL)
        return repo, [await reads.live_contracts_for_path(ORG, NS, p) for p in sources]

    repo, answers = asyncio.run(go())
    assert answers == [[], [], []]
    contract_reads = [c for c in repo.calls if c.startswith("live_contracts_for_path")]
    assert contract_reads == ["live_contracts_for_paths:bin/grep,logo.png,package.json"]


def test_a_path_with_live_chunks_still_reads_them_to_tombstone() -> None:
    async def go() -> tuple[_Repo, Any]:
        repo = _Repo(live={"logo.png": [{"chunk_id": "c1"}]})
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL)
        return repo, await reads.live_chunks_for_path(ORG, NS, "logo.png", MODEL)

    repo, rows = asyncio.run(go())
    assert rows == [{"path": "logo.png"}]
    assert "live_chunks_for_path:logo.png" in repo.calls


def test_a_chunk_write_ends_the_no_live_chunk_answer() -> None:
    async def go() -> tuple[_Repo, Any]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL)
        await reads.insert_rows("code_chunks", [{"path": "logo.png", "embedding_model": MODEL}])
        return repo, await reads.live_chunks_for_path(ORG, NS, "logo.png", MODEL)

    repo, rows = asyncio.run(go())
    assert rows == [{"path": "logo.png"}]  # read after the buffered row was written
    assert repo.inserted == ["code_chunks"]


def test_an_edges_only_round_reads_the_chunks_of_its_refused_paths_alone() -> None:
    async def go() -> _Repo:
        repo = _Repo(vectors={"a.py": [_vector("h1", "t1")]})
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL, edges_only=True, reuse_from=SOURCE_NS)
        return repo

    repo = asyncio.run(go())
    assert "live_chunk_index_for_paths:logo.png" in repo.calls
    assert not [c for c in repo.calls if c.startswith("embeddings_for_paths")]


def test_an_edges_only_round_reads_no_file_row_for_a_path_no_parser_reads() -> None:
    """An edges-only round (the backfill's edge pass) leaves a path no parser reads alone
    and reads no file row for it."""

    async def go() -> _Repo:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        sources = {**SOURCES, "bin/grep": NODE_SCRIPT}
        await reads.prefetch(sources, embedding_model=MODEL, edges_only=True)
        return repo

    repo = asyncio.run(go())
    assert "live_files_for_paths:logo.png" in repo.calls
    assert not [c for c in repo.calls if c.startswith("live_files_for_paths") and "grep" in c]


def test_new_files_copy_their_vectors_from_one_round_read() -> None:
    vectors = {
        "a.py": [_vector("h1", "t1"), _vector("h2", "t2")],
        "b.py": [_vector("h3", "t3")],
    }

    async def go() -> tuple[_Repo, list[Any]]:
        # b.py has a live chunk: only some of its chunks may be new, so it asks itself.
        repo = _Repo(live={"b.py": [{"chunk_id": "c1"}]}, vectors=vectors)
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL, reuse_from=SOURCE_NS)
        return repo, [
            await reads.embeddings_for_texts(
                ORG, SOURCE_NS, embedding_model=MODEL, path="a.py", content_hashes=["h2", "h9"]
            ),
            await reads.embeddings_for_texts(
                ORG, SOURCE_NS, embedding_model=MODEL, path="b.py", content_hashes=["h3"]
            ),
        ]

    repo, (a, b) = asyncio.run(go())
    assert [r["context_text"] for r in a] == ["t2"]  # cut to the file's content hashes
    assert [r["context_text"] for r in b] == ["t3"]
    assert "embeddings_for_paths:a.py" in repo.calls  # the path with no live chunk
    assert [c for c in repo.calls if c.startswith("embeddings_for_texts")] == [
        "embeddings_for_texts:b.py"
    ]


def test_a_round_with_more_vectors_than_the_row_cap_reads_them_per_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_write_rows", 2)
    vectors = {"a.py": [_vector("h1", "t1"), _vector("h2", "t2")], "b.py": [_vector("h3", "t3")]}

    async def go() -> tuple[_Repo, Any]:
        repo = _Repo(vectors=vectors)
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL, reuse_from=SOURCE_NS)
        return repo, await reads.embeddings_for_texts(
            ORG, SOURCE_NS, embedding_model=MODEL, path="a.py", content_hashes=["h1"]
        )

    repo, rows = asyncio.run(go())
    assert [r["context_text"] for r in rows] == ["t1"]
    assert "embeddings_for_texts:a.py" in repo.calls


def test_the_reuse_read_counts_a_statement_for_each_hundred_paths() -> None:
    sources = {f"f{i:03}.py": b"X = 1\n" for i in range(150)}

    async def statements(reuse_from: str) -> int:
        reads = RoundReads(_Repo(), ORG, NS)
        await reads.prefetch(sources, embedding_model=MODEL, reuse_from=reuse_from)
        return reads.statements

    # the vectors of 150 paths with no live chunk are read in two statements
    assert asyncio.run(statements(SOURCE_NS)) - asyncio.run(statements("")) == 2


def test_a_file_write_ends_the_no_file_row_answer() -> None:
    async def go() -> _Repo:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL)
        # The write comes before any read of the path: a read answered from the round
        # takes the cached rows with it, and the write would have nothing to drop.
        await reads.insert_rows("code_files", [{"path": "logo.png"}])
        await reads.live_files_for_path(ORG, NS, "logo.png")
        return repo

    repo = asyncio.run(go())
    # read from the repository, after the buffered row was written
    assert "live_files_for_path:logo.png" in repo.calls
    assert repo.inserted == ["code_files"]


@pytest.mark.parametrize("other", [{"org": "other"}, {"embedding_model": "m2"}])
def test_the_vectors_of_another_org_or_model_are_read_per_file(other: dict[str, str]) -> None:
    async def go() -> tuple[_Repo, Any]:
        repo = _Repo(vectors={"a.py": [_vector("h1", "t1")]})
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch(SOURCES, embedding_model=MODEL, reuse_from=SOURCE_NS)
        asked = {"org": ORG, "embedding_model": MODEL} | other
        return repo, await reads.embeddings_for_texts(
            asked["org"],
            SOURCE_NS,
            embedding_model=asked["embedding_model"],
            path="a.py",
            content_hashes=["h1"],
        )

    repo, rows = asyncio.run(go())
    # the round read this org's vectors under its model: it answers for no other
    assert [r["context_text"] for r in rows] == ["t1"]
    assert "embeddings_for_texts:a.py" in repo.calls


class _Batches:
    """Answers each statement with the next scripted rows and keeps its parameters."""

    def __init__(self, *answers: int) -> None:
        self.answers = list(answers)
        self.asked: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.asked.append(params)
        rows = min(self.answers.pop(0), params["limit"])
        return [{"path": params["paths"][0], "content_hash": b"0a\x00\x00"} for _ in range(rows)]


def test_the_vector_read_carries_its_limit_across_batches_of_paths() -> None:
    from server.code.store.index import CodeRepo

    paths = [f"f{i:03}.py" for i in range(250)]  # three statements of 100 paths at most

    def read(ch: _Batches, limit: int) -> list[dict[str, Any]]:
        repo = CodeRepo(ch)  # type: ignore[arg-type]
        return asyncio.run(
            repo.embeddings_for_paths(
                ORG, SOURCE_NS, embedding_model=MODEL, paths=paths, limit=limit
            )
        )

    # each statement may return what is left of the limit, and the last batch is read
    ch = _Batches(2, 2, 9)
    rows = read(ch, 5)
    assert [(len(a["paths"]), a["limit"]) for a in ch.asked] == [(100, 5), (100, 3), (50, 1)]
    assert len(rows) == 5 and {r["content_hash"] for r in rows} == {"0a"}
    # a batch that fills the limit ends the read: the paths after it are not asked for
    ch = _Batches(9, 9, 9)
    assert len(read(ch, 5)) == 5 and len(ch.asked) == 1
    # under the limit every path is asked for
    ch = _Batches(1, 0, 1)
    assert len(read(ch, 5)) == 2 and [a["limit"] for a in ch.asked] == [5, 4, 4]


def _symbol(name: str, qualified: str, symbol_id: str) -> dict[str, Any]:
    return {"path": "a.py", "name": name, "qualified_name": qualified, "symbol_id": symbol_id}


def _keyed_read(read: Any, *, buffered: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """The tables written before `read` ran against a round holding `buffered`."""

    async def go() -> list[str]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        for table, row in buffered:
            await reads.insert_rows(table, [row])
        await read(reads)
        return list(repo.inserted)

    return asyncio.run(go())


SYMBOL = ("code_symbols", _symbol("f", "pkg.f", "s1"))
EDGE = ("code_edges", {"path": "a.py", "edge_kind": "inherits", "from_symbol_id": "s1"})


@pytest.mark.parametrize(
    ("read", "written"),
    [
        (lambda r: r.name_candidate_views(ORG, NS, ["f"]), []),
        (lambda r: r.name_candidate_views(ORG, NS, ["g"]), []),
        (
            lambda r: r.return_types_for_qualified(ORG, NS, ["pkg.f"]),
            [],
        ),
        (lambda r: r.return_types_for_qualified(ORG, NS, ["pkg.g"]), []),
        (
            lambda r: r.declared_types_for_symbols(ORG, NS, [("pkg.f", "s1")]),
            ["code_symbols", "code_edges"],
        ),
        (lambda r: r.declared_types_for_symbols(ORG, NS, [("pkg.f", "s2")]), []),
        (
            lambda r: r.edges_for_symbols(
                ORG, NS, ["s1"], direction="callees", edge_kinds=["inherits"]
            ),
            ["code_symbols", "code_edges"],
        ),
        (
            lambda r: r.edges_for_symbols(
                ORG, NS, ["s2"], direction="callees", edge_kinds=["inherits"]
            ),
            [],
        ),
        (lambda r: r.edges_for_symbols(ORG, NS, ["s1"], direction="callees"), []),  # kind calls
        (
            lambda r: r.edges_for_symbols(ORG, NS, ["s2"], direction="callers"),
            ["code_symbols", "code_edges"],
        ),
    ],
)
def test_a_keyed_read_writes_the_buffer_only_for_a_row_it_could_return(
    read: Any, written: list[str]
) -> None:
    assert _keyed_read(read, buffered=[SYMBOL, EDGE]) == written


def test_a_read_waits_for_a_row_that_is_being_written() -> None:
    """A row leaves the buffer when its write starts; a read keyed on it still waits."""

    async def go() -> list[str]:
        order: list[str] = []
        started, release = asyncio.Event(), asyncio.Event()

        class _Slow(_Repo):
            async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
                started.set()
                await release.wait()
                order.append("written")

            async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
                order.append("read")
                return {}, {}

        reads = RoundReads(_Slow(), ORG, NS)
        await reads.insert_rows(*SYMBOL[:1], [SYMBOL[1]])
        flush = asyncio.ensure_future(reads.flush())
        await started.wait()
        read = asyncio.ensure_future(reads.name_candidate_views(ORG, NS, ["f"]))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(flush, read)
        return order

    assert asyncio.run(go()) == ["written", "read"]


def test_a_buffered_name_is_a_candidate_without_a_write() -> None:
    async def go() -> tuple[list[str], Any, Any]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["kind"] = "function"
        await reads.insert_rows("code_symbols", [row])
        merged, preferred = await reads.name_candidate_views(ORG, NS, ["f"])
        return list(repo.inserted), merged, preferred

    inserted, merged, preferred = asyncio.run(go())
    assert inserted == []
    assert merged["f"] == [("s1", "pkg.f", "function")]
    assert preferred["f"] == [("s1", "pkg.f", "function")]


def test_a_buffered_return_type_is_visible_without_a_write() -> None:
    class _Typed(_Repo):
        async def return_types_for_qualified(self, org: str, ns: str, names: list[str]) -> Any:
            return {"pkg.f": "Stored"}

    async def go() -> tuple[list[str], dict[str, str]]:
        repo = _Typed()
        reads = RoundReads(repo, ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["return_type"] = "Parsed"
        row["tier"] = "treesitter"
        await reads.insert_rows("code_symbols", [row])
        got = await reads.return_types_for_qualified(ORG, NS, ["pkg.f"])
        return list(repo.inserted), got

    inserted, got = asyncio.run(go())
    assert inserted == []
    assert got == {"pkg.f": "Parsed"}


def test_a_buffered_tombstone_drops_the_stored_return_type() -> None:
    class _Typed(_Repo):
        async def return_types_for_qualified(self, org: str, ns: str, names: list[str]) -> Any:
            return {"pkg.f": "Stored"}

    async def go() -> dict[str, str]:
        reads = RoundReads(_Typed(), ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["tombstoned_at"] = "2020-01-01 00:00:00"
        row["tier"] = "treesitter"
        await reads.insert_rows("code_symbols", [row])
        return await reads.return_types_for_qualified(ORG, NS, ["pkg.f"])

    assert asyncio.run(go()) == {}


def test_a_buffered_tombstone_hides_the_stored_name() -> None:
    class _Named(_Repo):
        async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
            cand = [("s1", "pkg.f", "function")]
            return {"f": cand}, {"f": cand}

    async def go() -> Any:
        repo = _Named()
        reads = RoundReads(repo, ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["kind"] = "function"
        row["tombstoned_at"] = "2020-01-01 00:00:00"
        await reads.insert_rows("code_symbols", [row])
        merged, _preferred = await reads.name_candidate_views(ORG, NS, ["f"])
        assert repo.inserted == []
        return merged

    assert "f" not in asyncio.run(go())


def test_a_later_buffered_row_replaces_its_tombstone() -> None:
    """The newest buffered row of a key wins, including over a tombstone of that key."""

    class _Named(_Repo):
        async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
            cand = [("s1", "pkg.f", "function")]
            return {"f": cand}, {"f": cand}

    async def go() -> Any:
        reads = RoundReads(_Named(), ORG, NS)
        gone = _symbol("f", "pkg.f", "s1")
        gone["kind"] = "function"
        gone["tombstoned_at"] = "2020-01-01 00:00:00"
        live = _symbol("f", "pkg.f", "s1")
        live["kind"] = "method"
        await reads.insert_rows("code_symbols", [gone, live])
        merged, _preferred = await reads.name_candidate_views(ORG, NS, ["f"])
        return merged

    assert asyncio.run(go())["f"] == [("s1", "pkg.f", "method")]


def test_a_buffered_parser_row_keeps_another_tiers_candidate() -> None:
    """The store groups by tier. A buffered parser row replaces that tier's kind only."""

    class _Named(_Repo):
        async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
            cands = [("s1", "pkg.f", "function"), ("s1", "pkg.f", "class")]
            return {"f": cands}, {"f": cands}

    async def go() -> Any:
        reads = RoundReads(_Named(), ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["kind"] = "method"
        row["tier"] = "treesitter"
        await reads.insert_rows("code_symbols", [row])
        merged, _preferred = await reads.name_candidate_views(ORG, NS, ["f"])
        return merged

    got = asyncio.run(go())["f"]
    assert ("s1", "pkg.f", "class") in got
    assert ("s1", "pkg.f", "method") in got


def test_a_flush_during_the_read_cannot_hide_the_buffered_name() -> None:
    """The read holds the flush lock, so the row is still buffered when the fold runs."""

    async def go() -> Any:
        started, release = asyncio.Event(), asyncio.Event()

        class _Slow(_Repo):
            async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
                started.set()
                await release.wait()
                return {}, {}

        reads = RoundReads(_Slow(), ORG, NS)
        row = _symbol("f", "pkg.f", "s1")
        row["kind"] = "function"
        await reads.insert_rows("code_symbols", [row])
        read = asyncio.ensure_future(reads.name_candidate_views(ORG, NS, ["f"]))
        await started.wait()
        flush = asyncio.ensure_future(reads.flush())
        await asyncio.sleep(0)
        assert not flush.done()
        release.set()
        merged, _preferred = await read
        await flush
        return merged

    assert asyncio.run(go())["f"] == [("s1", "pkg.f", "function")]


def test_a_round_prefetches_a_type_name_the_file_would_read() -> None:
    """A type in a type position is in the round's one name read, so the file does not read it."""
    source = b"export const value: Schema = null\n"

    async def go() -> list[str]:
        repo = _Repo()
        reads = RoundReads(repo, ORG, NS)
        await reads.prefetch({"src/a.ts": source})
        await reads.name_candidates(ORG, NS, ["Schema"])
        return repo.calls

    name_reads = [c for c in asyncio.run(go()) if c.startswith("name_candidate_views:")]
    assert len(name_reads) == 1
    assert "Schema" in name_reads[0].split(":", 1)[1].split(",")
