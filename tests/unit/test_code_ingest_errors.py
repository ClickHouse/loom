"""`FileIngestStats.error` must be ASSIGNED, not just declared.

It is read once (`index_error=stats.error`); if a parse failure only logged
and returned a bodiless ParsedFile, `code_files.index_error` would be '' for
every file and `code.index_errors`, `code.coverage.files_errored` and the dashboard's
Health tile would be structurally empty. These tests drive
`ingest_file` through each failure path with a stub repo and check the error
reaches the persisted file row, bounded.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

import pytest

from server.code.app.index import (
    ingest,
    ingest_chunks,
    ingest_edges,
    ingest_headers,
    ingest_parse,
    ingest_stats,
    rechunk_inputs,
)
from server.code.app.index.denylist import Denylist
from server.code.domain.extract.bounded_parse import ParseTimeout
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.treesitter import parse_cpp


class _StubRepo:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def live_chunks_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_chunk_index_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def chunks_full_by_ids(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_symbols_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_edges_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_call_misses_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_call_guards_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def live_contracts_for_path(self, *_: Any) -> list[dict[str, Any]]:
        return []

    async def name_candidates(self, *_: Any) -> dict[str, Any]:
        return {}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserts.append((table, rows))

    async def set_state(self, *_: Any, **__: Any) -> None:
        return None

    def file_rows(self) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserts if t == "code_files" for r in rows]


_SRC = b"int f() { return 1; }\nint g() { return f(); }\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        None,
        frozenset({"edge", "guard"}),
        frozenset({"edge"}),
        frozenset({"guard"}),
        frozenset({"symbol"}),
    ],
)
@pytest.mark.parametrize(
    "failure", ["", "code_edges", "code_call_sites_unresolved", "code_caller_guards"]
)
async def test_terminal_parse_retires_selected_graph_before_publication(
    monkeypatch, scope, failure
):
    from hashlib import sha256

    from server.code.store.index import build_row

    path = "src/a.cpp"
    tables = {
        "code_edges": {"from_symbol_id": "g", "to_symbol_id": "f", "edge_kind": "calls", "line": 1},
        "code_call_sites_unresolved": {"from_symbol_id": "g", "callee_name": "missing", "line": 1},
        "code_caller_guards": {"from_symbol_id": "g"},
    }
    rows = {
        table: build_row(table, org="o", namespace="code-ns", path=path, **keys)
        for table, keys in tables.items()
    }

    class Repo(_StubRepo):
        async def live_edges_for_path(self, *_):
            return [rows["code_edges"]]

        async def live_call_misses_for_path(self, *_):
            return [rows["code_call_sites_unresolved"]]

        async def live_call_guards_for_path(self, *_):
            return [rows["code_caller_guards"]]

        async def live_files_for_path(self, *_):
            return []

        async def insert_rows(self, table, records):
            if table == failure:
                raise ConnectionError("cleanup unavailable")
            await super().insert_rows(table, records)

    def timeout(*_):
        raise ParseTimeout("limit")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", timeout)
    repo = Repo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path=path,
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        stages=scope,
        live_content_hash=sha256(_SRC).hexdigest(),
    )
    selected = {
        table
        for table in tables
        if scope is None
        or "symbol" in scope
        or ("guard" if table == "code_caller_guards" else "edge") in scope
    }
    failed = failure in selected
    assert stats.parse_terminal is (not failed)
    assert bool(repo.file_rows()) is (not failed)
    if not failed:
        for table, original in rows.items():
            written = [r for t, records in repo.inserts if t == table for r in records]
            if table not in selected:
                assert not written
                continue
            (retired,) = written
            assert retired["tombstoned_at"] is not None
            assert retired["version"] > original["version"]
        assert "parse: ParseTimeout" in repo.file_rows()[0]["index_error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("captured", [False, True])
async def test_terminal_header_parse_invalidates_published_text(monkeypatch, captured):
    old = "namespace DB { class Holder { public: Holder(int); private: Old widget_; }; }"
    new = old.replace("Old widget_", "New widget_")
    path = "src/Holder.h"

    class Repo(_StubRepo):
        text = old

        async def chunks_of_path(self, *_args, **_kwargs):
            return [{"content": self.text, "start_line": 1, "end_line": 1}]

        async def live_paths_present(self, _org, _ns, paths):
            return {path} & set(paths)

        async def insert_rows(self, table, rows):
            await super().insert_rows(table, rows)
            if table == "code_chunks" and rows:
                self.text = "\n".join(r["content"] for r in rows if not r.get("tombstoned_at"))

    def failed_parse(*_args):
        raise ParseTimeout("source limit", ran=True)

    ingest_headers._header_cache.clear()
    repo = Repo()
    assert (await ingest_headers._header_text(repo, "o", "n", path))[0] == old
    with rechunk_inputs.capture() if captured else nullcontext():
        await ingest_headers._header_text(repo, "o", "n", path)
        with monkeypatch.context() as patch:
            patch.setitem(ingest_parse._PARSERS, "cpp", failed_parse)
            stats = await ingest.ingest_file(
                repo,
                "o",
                "n",
                path=path,
                source=new.encode(),
                commit_sha="c" * 40,
                embedding_model="fake",
                denylist=Denylist(),
            )
        assert stats.parse_terminal and stats.error == "parse: ParseTimeout"
        assert repo.file_rows()[0]["index_error"] == stats.error
        assert "New widget_" in (await ingest_headers._header_text(repo, "o", "n", path))[0]
        pf = parse_cpp("src/Holder.cpp", b"namespace DB { Holder::Holder(int x) : widget_(x) {} }")
        header = await ingest_headers.header_context(
            repo, "o", "n", pf, pf.path, ingest_stats.FileIngestStats(path=pf.path)
        )
        table = {
            "Old": [("old", "DB::Old::Old", "function")],
            "New": [("new", "DB::New::New", "function")],
        }
        edges, _ = extract_edges_and_misses(pf, table, header)
        assert [e.to_symbol_id for e in edges if e.edge_kind == "calls"] == ["new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edges_only", [False, True])
@pytest.mark.parametrize("ran", [False, True])
async def test_required_header_timeout_preserves_graph_and_classifies_retry(
    monkeypatch, edges_only, ran
):
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.index.pass_commit import _count_file
    from server.code.store.index import build_row

    path = "src/Holder.cpp"
    source = b"namespace DB { Holder::Holder(int x) : widget_(x) {} }"
    edge = build_row(
        "code_edges",
        org="o",
        namespace="n",
        path=path,
        from_symbol_id="holder",
        to_symbol_id="old",
        edge_kind="calls",
        line=1,
    )

    class Repo(_StubRepo):
        async def live_paths_present(self, _org, _ns, paths):
            return {"src/Holder.h"} & set(paths)

        async def chunks_of_path(self, *_args, **_kwargs):
            return [{"content": "class Holder { Old widget_; };", "start_line": 1, "end_line": 1}]

        async def live_edges_for_path(self, *_):
            return [edge]

    repo = Repo()
    old_source = source.replace(b"widget_(x)", b"widget_(1)")
    await repo.insert_rows(
        "code_files",
        [
            ingest._file_row(
                "o",
                "n",
                path=path,
                pf=parse_cpp(path, old_source),
                source=old_source,
                commit_sha="b" * 40,
                chunk_count=1,
                error="",
            )
        ],
    )
    original_files = list(repo.file_rows())
    ingest_headers._header_cache.clear()
    add_header = ingest_headers._add_header
    monkeypatch.setattr(
        ingest_headers, "_add_header", lambda *_: (1.0, ParseTimeout("header limit", ran=ran))
    )
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path=path,
        source=source,
        commit_sha="c" * 40,
        embedding_model="fake",
        edges_only=edges_only,
    )
    assert stats.error == "edges: ParseTimeout"
    assert stats.parse_terminal == ran and not stats.identical
    assert stats.skipped == (edges_only and ran)
    if edges_only or not ran:
        assert repo.file_rows() == original_files
    else:
        assert repo.file_rows()[-1]["index_error"] == stats.error
    assert not any(rows for table, rows in repo.inserts if table == "code_edges")
    counted = CodeIngestResult()
    _count_file(counted, stats, [])
    assert counted.files_indexed == int(ran) and counted.files_errored == 1

    async def show(*_, **__):
        return source

    async def returned(*_, **__):
        return stats

    result = await reextract_paths(
        repo,
        "o",
        "n",
        [path],
        commit_sha="c" * 40,
        git_dir="/g",
        show_file=show,
        ingest_file=returned,
        embedding_model="fake",
    )
    assert result.errors == int(not ran)
    assert result.retry_paths == ([] if ran else [path])
    assert result.skipped == int(edges_only and ran)
    assert result.reingested == int(not edges_only and ran)
    monkeypatch.setattr(ingest_headers, "_add_header", add_header)
    if ran:
        ingest_headers.forget_header("o", "n", "src/Holder.h")
    retried = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path=path,
        source=source,
        commit_sha="c" * 40,
        embedding_model="fake",
        edges_only=edges_only,
    )
    assert not retried.error
    assert any(
        row["tombstoned_at"] is not None
        for table, rows in repo.inserts
        if table == "code_edges"
        for row in rows
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcomes", [(True, True), (False, False), (True, False), (False, True)])
async def test_required_header_retry_is_sticky_across_headers(monkeypatch, outcomes):
    class Repo(_StubRepo):
        async def live_paths_present(self, _org, _ns, paths):
            return {"src/Holder.h", "src/Holder.hpp"} & set(paths)

        async def chunks_of_path(self, *_args, **_kwargs):
            return [{"content": "class Holder { Old widget_; };", "start_line": 1, "end_line": 1}]

    attempts = []

    def failed_header(_hd, path, _text):
        ran = outcomes[int(path.endswith(".hpp"))]
        attempts.append(path)
        return 0.0, ParseTimeout("header limit", ran=ran)

    ingest_headers._header_cache.clear()
    monkeypatch.setattr(ingest_headers, "_add_header", failed_header)
    path = "src/Holder.cpp"
    stats = await ingest.ingest_file(
        Repo(),
        "o",
        "n",
        path=path,
        source=b"namespace DB { Holder::Holder(int x) : widget_(x) {} }",
        commit_sha="c" * 40,
        embedding_model="fake",
        edges_only=True,
    )
    assert len(attempts) == 2
    assert stats.error == "edges: ParseTimeout; edges: ParseTimeout"
    assert stats.parse_terminal == all(outcomes)
    assert stats.skipped == all(outcomes)
    retried = await ingest.ingest_file(
        Repo(),
        "o",
        "n",
        path=path,
        source=b"namespace DB { Holder::Holder(int x) : widget_(x) {} }",
        commit_sha="c" * 40,
        embedding_model="fake",
        edges_only=True,
    )
    assert len(attempts) == 2 + outcomes.count(False)
    assert retried.error == stats.error
    assert retried.parse_terminal == all(outcomes)
    assert retried.skipped == all(outcomes)


async def _ingest(repo: _StubRepo, path: str = "src/a.cpp") -> ingest_stats.FileIngestStats:
    return await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path=path,
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        embedder=None,
    )


@pytest.mark.asyncio
async def test_parse_failure_lands_in_index_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(path: str, source: bytes) -> Any:
        raise RuntimeError("grammar exploded")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", _boom)
    repo = _StubRepo()
    stats = await _ingest(repo)

    assert not stats.skipped
    assert stats.error == "parse: RuntimeError"  # the text is in the log
    # Degraded to chunk-only: the file is still searchable...
    assert any(t == "code_chunks" and rows for t, rows in repo.inserts)
    assert stats.symbols_new == 0
    # ...and the file row carries the reason, which is what code.index_errors
    # and code.coverage.files_errored read.
    (file_row,) = repo.file_rows()
    assert file_row["index_error"] == stats.error
    assert file_row["chunk_count"] >= 1


@pytest.mark.asyncio
async def test_chunk_failure_keeps_the_file_retryable(monkeypatch: pytest.MonkeyPatch) -> None:

    def _boom(pf: Any, max_chars: int = 0, **_kw: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(ingest_chunks, "chunk_file", _boom)
    repo = _StubRepo()
    stats = await _ingest(repo)

    assert stats.error.startswith("chunk: RecursionError")
    assert stats.chunks_new == 0
    tables = [t for t, _ in repo.inserts]
    assert tables == []


@pytest.mark.asyncio
async def test_a_chunk_failure_does_not_settle_a_terminal_parse(monkeypatch):
    def failed_parse(*_):
        raise RuntimeError("grammar failed")

    def failed_chunks(*_, **__):
        raise RecursionError("chunking failed")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", failed_parse)
    monkeypatch.setattr(ingest_chunks, "_chunks_for", failed_chunks)
    repo = _StubRepo()
    stats = await _ingest(repo)
    assert stats.error == "chunk: RecursionError"
    assert not stats.parse_terminal
    assert not repo.inserts


@pytest.mark.asyncio
async def test_a_failed_scoped_header_read_is_not_identical(monkeypatch):
    from hashlib import sha256

    async def failed_header(*_, **__):
        raise ConnectionError("header unavailable")

    monkeypatch.setattr(ingest_edges, "header_context", failed_header)
    repo = _StubRepo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        stages=frozenset({"edge"}),
        live_content_hash=sha256(_SRC).hexdigest(),
    )
    assert stats.error == "edges: ConnectionError"
    assert not stats.identical
    assert not repo.inserts


@pytest.mark.asyncio
async def test_edge_failure_keeps_chunks_and_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(pf: Any, header: Any = None) -> Any:
        raise ValueError("bad tree")

    monkeypatch.setattr(ingest_edges, "collect_call_names", _boom)
    repo = _StubRepo()
    stats = await _ingest(repo)

    assert stats.error == "edges: ValueError"
    tables = [t for t, _ in repo.inserts]
    assert "code_chunks" in tables and "code_symbols" in tables
    assert stats.edges_new == 0
    assert not repo.file_rows()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefetched", [False, True])
@pytest.mark.parametrize("edges_only", [False, True])
@pytest.mark.parametrize("failure", ["terminal", "not-ran", "lock", "process"])
async def test_parser_outcome_survives_prefetch(monkeypatch, prefetched, edges_only, failure):
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.round_reads import RoundReads
    from server.code.domain.extract.bounded_parse import LockGaveUp, ParseTimeout

    errors = {
        "terminal": ParseTimeout("limit"),
        "not-ran": ParseTimeout("limit", ran=False),
        "lock": LockGaveUp("busy"),
        "process": OSError("cannot start"),
    }

    def failed_parse(*_):
        raise errors[failure]

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", failed_parse)
    repo = _StubRepo()
    parsed = None
    if prefetched:
        reads = RoundReads(repo, "o", "code-ns")
        await reads.prefetch({"src/a.cpp": _SRC}, edges_only=edges_only)
        parsed = reads.parsed["src/a.cpp"]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        parsed=parsed,
        edges_only=edges_only,
    )
    assert stats.parse_terminal is (failure == "terminal")
    if not edges_only:
        from server.code.app.index.pass_budget import CodeIngestResult
        from server.code.app.index.pass_commit import _count_file

        counted = CodeIngestResult()
        _count_file(counted, stats, [])
        assert counted.files_indexed == int(failure == "terminal")
        assert counted.files_errored == 1
    if failure != "terminal" or edges_only:
        assert not repo.inserts
    else:
        assert repo.file_rows()[0]["index_error"] == stats.error
        assert not any(
            records
            for t, records in repo.inserts
            if t in {"code_edges", "code_call_sites_unresolved", "code_caller_guards"}
        )

    async def show(*_, **__):
        return _SRC

    async def returned(*_, **__):
        return stats

    result = await reextract_paths(
        repo,
        "o",
        "code-ns",
        ["src/a.cpp"],
        commit_sha="c" * 40,
        git_dir="/g",
        show_file=show,
        ingest_file=returned,
        embedding_model="m",
    )
    assert result.errors == (0 if failure == "terminal" else 1)
    assert result.retry_paths == ([] if failure == "terminal" else ["src/a.cpp"])


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["header", "guard", "miss"])
async def test_failed_graph_work_keeps_the_reconcile_retry_anchor(monkeypatch, existing, failure):
    from server.code.app.index import ingest_reconcile, reconcile

    class Repo(_StubRepo):
        async def file_identities(self, org, ns):
            assert (org, ns) == ("o", "code-ns")

            return [(r["path"], r["indexed_commit"], r["blob_sha"]) for r in self.file_rows()]

    repo = Repo()
    if existing:
        pf = ingest_parse.parse_file("src/a.cpp", _SRC)
        await repo.insert_rows(
            "code_files",
            [
                ingest._file_row(
                    "o",
                    "code-ns",
                    path="src/a.cpp",
                    pf=pf,
                    source=_SRC,
                    commit_sha="b" * 40,
                    chunk_count=1,
                    error="",
                )
            ],
        )
    original_rows = list(repo.file_rows())
    original = {
        "header": (ingest_edges, "header_context"),
        "guard": (ingest_reconcile, "_reconcile_call_guards"),
        "miss": (repo, "live_call_misses_for_path"),
    }
    module, attr = original[failure]
    saved = getattr(module, attr)

    async def failed(*_, **__):
        raise RuntimeError("read or write failed")

    monkeypatch.setattr(module, attr, failed)
    source = _SRC + b"int h() { return g(); }\n"
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=source,
        commit_sha="c" * 40,
        embedding_model="m",
    )
    assert stats.error
    assert not stats.identical
    assert repo.file_rows() == original_rows
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.index.pass_commit import _count_file

    counted = CodeIngestResult()
    _count_file(counted, stats, [])
    assert counted.files_indexed == 0 and counted.files_errored == 1
    assert counted.chunks_new == stats.chunks_new

    async def tree(*_):
        from server.code.domain.git_blob import blob_sha

        return {"src/a.cpp": blob_sha(source)}

    result = await reconcile.find_stale_paths(
        repo=repo,
        git_dir="/g",
        org="o",
        ns="code-ns",
        head="c" * 40,
        ls_tree_blobs=tree,
        in_scope=lambda _: True,
    )
    assert result.stale == (["src/a.cpp"] if existing else [])
    assert list(result.missing) == ([] if existing else ["src/a.cpp"])
    monkeypatch.setattr(module, attr, saved)
    retried = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=source,
        commit_sha="c" * 40,
        embedding_model="m",
    )
    assert not retried.error
    assert repo.file_rows()[-1]["indexed_commit"] == "c" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["terminal", "not-ran", "write"])
async def test_dependency_page_advances_only_after_a_source_verdict(monkeypatch, failure):
    from server.code.app.index.dependents import reextract_paths
    from server.code.domain.extract.bounded_parse import ParseTimeout

    repo = _StubRepo()
    if failure == "write":

        async def failed_write(*_, **__):
            raise RuntimeError("miss write failed")

        monkeypatch.setattr(repo, "live_call_misses_for_path", failed_write)
    else:

        def failed_parse(*_):
            raise ParseTimeout("limit", ran=failure == "terminal")

        monkeypatch.setitem(ingest_parse._PARSERS, "cpp", failed_parse)

    async def show(*_, **__):
        return _SRC

    result = await reextract_paths(
        repo,
        "o",
        "code-ns",
        ["src/a.cpp"],
        commit_sha="c" * 40,
        git_dir="/g",
        show_file=show,
        ingest_file=ingest.ingest_file,
        embedding_model="m",
    )
    assert result.errors == int(failure != "terminal")
    assert result.retry_paths == ([] if failure == "terminal" else ["src/a.cpp"])
    assert result.skipped == int(failure == "terminal")
    assert not repo.inserts


@pytest.mark.asyncio
async def test_a_scoped_terminal_parse_preserves_metadata_and_records_the_error(monkeypatch):
    from hashlib import sha256

    from server.code.domain.extract.bounded_parse import ParseTimeout

    row = ingest._file_row(
        "o",
        "code-ns",
        path="src/a.cpp",
        pf=ingest_parse.parse_file("src/a.cpp", _SRC),
        source=_SRC,
        commit_sha="b" * 40,
        chunk_count=2,
        error="",
    )

    class Repo(_StubRepo):
        async def live_files_for_path(self, *_):
            return [row]

    def failed(*_):
        raise ParseTimeout("limit")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", failed)
    repo = Repo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        stages=frozenset({"guard"}),
        live_content_hash=sha256(_SRC).hexdigest(),
    )
    assert stats.parse_terminal and not stats.identical
    (recorded,) = repo.file_rows()
    assert recorded["index_error"] == "parse: ParseTimeout"
    assert recorded["version"] > row["version"]
    assert {k: v for k, v in recorded.items() if k not in {"index_error", "version"}} == {
        k: v for k, v in row.items() if k not in {"index_error", "version"}
    }


def test_error_text_names_the_stage_and_the_kind_only() -> None:
    """`code.index_errors` returns the column to a viewer: a stage's exception can be
    a ClickHouse error with its statement, so the kind only."""
    from server.core.errors import BackendUnavailableError

    driver = RuntimeError("Code: 210. Connection refused (ch-internal-7:9440)\nSELECT 1")
    assert ingest_stats.error_text("parse", driver) == "parse: RuntimeError"
    typed = BackendUnavailableError("ClickHouse is unavailable; retry")
    assert ingest_stats.error_text("edges", typed) == (
        "edges: BACKEND_UNAVAILABLE: ClickHouse is unavailable; retry"
    )


def test_parse_file_public_shape_unchanged() -> None:
    """`parse_file` callers (chunker tests, backfill) still get a ParsedFile
    or None; the error travels on the private tuple form only."""
    # LICENSE is a text file the index keeps; a binary stays out
    assert ingest_parse.parse_file("img/logo.png", b"\x89PNG\x00") is None
    assert ingest_parse.parse_file("LICENSE", b"text").lang == "text"
    pf = ingest_parse.parse_file("a.cpp", _SRC)
    assert pf is not None and pf.lang == "cpp"


@pytest.mark.asyncio
async def test_success_leaves_index_error_empty() -> None:
    repo = _StubRepo()
    stats = await _ingest(repo)
    assert stats.error == ""
    (file_row,) = repo.file_rows()
    assert file_row["index_error"] == ""


def test_clip_for_embedding_bounds_and_marks() -> None:
    from server.code.app.index.embed_text import EMBED_MAX_CHARS, clip_for_embedding

    assert clip_for_embedding("short") == "short"
    big = "x" * (EMBED_MAX_CHARS * 3)
    out = clip_for_embedding(big)
    assert len(out) == EMBED_MAX_CHARS and out.endswith("[truncated for embedding]")


@pytest.mark.asyncio
async def test_oversize_file_is_recorded_not_chunked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 14 MB JSON fixture produced one chunk with a 14 MB embedding input, a
    provider 400 and eight recovery retries. Above the cap the file row records
    why and nothing else is written."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 100)
    repo = _StubRepo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="tests/data/big.json",
        source=b"{" + b"x" * 500 + b"}",
        commit_sha="c" * 40,
        embedding_model="m",
        embedder=None,
    )
    assert stats.error.startswith("skipped: 502 bytes > code_ingest_max_file_bytes")
    assert [t for t, _ in repo.inserts] == ["code_files"]
    (row,) = repo.file_rows()
    assert row["index_error"] == stats.error and row["chunk_count"] == 0


@pytest.mark.asyncio
async def test_embedding_input_is_clipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index.embed_text import EMBED_MAX_CHARS

    seen: list[int] = []

    class _Embedder:
        model_name = "m"

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            seen.extend(len(t) for t in texts)
            return [[1.0] for _ in texts]

    monkeypatch.setattr(
        ingest_chunks,
        "chunk_file",
        lambda pf, max_chars=0, **_kw: [
            type(
                "C",
                (),
                {
                    "content": "y" * 50_000,
                    "content_hash": "h" * 64,
                    "scope": "",
                    "kind": "other",
                    "start_line": 1,
                    "end_line": 2,
                    "lexemes": [],
                    "symbol_ids": (),
                    "doc_lines": (),
                    "chunk_id": lambda self, ns: "0" * 32,
                },
            )()
        ],
    )
    repo = _StubRepo()
    await ingest.ingest_file(
        repo,
        "o",
        "code-ns",
        path="src/a.cpp",
        source=_SRC,
        commit_sha="c" * 40,
        embedding_model="m",
        embedder=_Embedder(),
    )
    assert seen and max(seen) <= EMBED_MAX_CHARS


def test_clip_for_embedding_uses_the_token_counter() -> None:
    from server.code.app.index.embed_text import clip_for_embedding

    dense = "1234567890," * 1_500  # 16.5k chars; pretend 1.5 chars/token
    out = clip_for_embedding(dense, count_tokens=lambda t: int(len(t) / 1.5), max_tokens=8_000)
    assert int(len(out) / 1.5) <= 8_000
    assert out.endswith("[truncated for embedding]")
    # a counter that raises degrades to the char clip, never to an exception
    assert clip_for_embedding("ok", count_tokens=lambda t: 1 // 0) == "ok"


@pytest.mark.asyncio
async def test_embed_shrinking_halves_on_provider_length_rejection() -> None:
    from server.embedding.documents import embed_shrinking

    calls: list[int] = []

    class _E:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            (text,) = texts
            calls.append(len(text))
            if len(text) > 3_000:
                # what httpx actually surfaces: no body, just the status line
                raise RuntimeError(
                    "Client error '400 Bad Request' for url 'https://api.openai.com/v1/embeddings'"
                )
            return [[1.0]]

    assert await embed_shrinking(_E(), "z" * 20_000) == [1.0]
    assert calls[0] == 20_000 and calls[-1] <= 3_000 and len(calls) <= 5


@pytest.mark.asyncio
async def test_embed_shrinking_raises_a_rate_limit_that_names_tokens_without_shrinking() -> None:
    import httpx

    from server.embedding.documents import embed_shrinking

    calls: list[int] = []
    request = httpx.Request("POST", "https://api.openai.com/v1/embeddings")
    response = httpx.Response(429, request=request)

    class _E:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            calls.append(len(texts[0]))
            # the first line raise_for_status_with_detail gives OpenAI's TPM limit
            raise httpx.HTTPStatusError(
                "429 Too Many Requests from openai: type=tokens code=rate_limit_exceeded",
                request=request,
                response=response,
            )

    with pytest.raises(httpx.HTTPStatusError):
        await embed_shrinking(_E(), "z" * 20_000)
    assert calls == [20_000]


@pytest.mark.asyncio
async def test_embed_shrinking_propagates_other_errors() -> None:
    from server.embedding.documents import embed_shrinking

    class _E:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("401 Unauthorized")

    with pytest.raises(RuntimeError, match="401"):
        await embed_shrinking(_E(), "z" * 20_000)


@pytest.mark.asyncio
async def test_deep_recursion_retries_once_under_a_deeper_limit_and_restores_it() -> None:
    """A generated table nests past the default recursion limit in the edge
    walk; the stage runs again under a deeper limit and the limit is put
    back afterwards."""
    import sys

    from server.code.app.index import ingest_edges

    before = sys.getrecursionlimit()
    calls = {"n": 0}

    def _deep(n: int) -> int:
        return 0 if n == 0 else 1 + _deep(n - 1)

    async def _fn() -> int:
        calls["n"] += 1
        return _deep(before + 500)  # deeper than the current limit allows

    assert await ingest_edges._with_deep_recursion(_fn) == before + 500
    assert calls["n"] == 2 and sys.getrecursionlimit() == before

    async def _boom() -> int:
        raise ValueError("not a recursion problem")

    with pytest.raises(ValueError):
        await ingest_edges._with_deep_recursion(_boom)
