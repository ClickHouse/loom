"""A failed read under an edge helper fails an edges-only file, whose live edges then stay
(`_reconcile_edges_and_misses` keeps them on `stats.error`); a full ingest binds what it
can without it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import gitrepo, ingest_edges, ingest_resolve
from server.code.app.index.ingest_parse import parse_file
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract import go_range_fields, go_receivers, lang_java, py_member_reads
from server.code.domain.extract.bounded_parse import ParseTimeout

Run = Callable[[bool], Awaitable[object]]


@pytest.fixture(autouse=True)
def _git_fails(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def show_file(*_a: object, **_k: object) -> bytes:
        raise gitrepo.GitError("git cat-file timed out")

    monkeypatch.setattr(gitrepo, "show_file", show_file)
    ingest_resolve.forget_index_reads()
    yield
    ingest_resolve.forget_index_reads()


def _header(monkeypatch: pytest.MonkeyPatch) -> Run:
    async def boom(*_a: object) -> None:
        raise TimeoutError("header read timed out")

    monkeypatch.setattr(ingest_edges, "header_context", boom)
    src = b"int f() { return 1; }\nint g() { return f(); }\n"

    class Repo:
        async def name_candidates(self, *_a: object) -> dict[str, Any]:
            return {}

    async def run(edges_only: bool) -> None:
        stats = FileIngestStats(path="src/a.cpp", edges_only=edges_only)
        pf = parse_file("src/a.cpp", src)
        await ingest_edges._derive_edges(Repo(), "o", "n", pf, "src/a.cpp", stats)  # type: ignore[arg-type]
        if stats.error:
            raise RuntimeError(stats.error)

    return run


class _GoRepo:
    async def symbols_by_keys(self, *_a: object, **_k: object) -> list[dict[str, Any]]:
        return []


_GO = SimpleNamespace(source=b"for range", path="a/mix.go")


def _go_analysis(monkeypatch: pytest.MonkeyPatch) -> Run:
    def boom(*_a: object) -> None:
        raise RecursionError("range walk")

    monkeypatch.setattr(go_range_fields, "range_candidates", boom)
    return lambda edges_only: ingest_edges._go_rows(
        _GoRepo(),  # type: ignore[arg-type]
        "o",
        "n",
        _GO,  # type: ignore[arg-type]
        {},
        [("a.audio::Track::Play", "id")],
        edges_only,
    )


def _go_declarations(monkeypatch: pytest.MonkeyPatch) -> Run:
    lookup = SimpleNamespace(extra=[], sites={})
    monkeypatch.setattr(go_range_fields, "range_candidates", lambda *_a: lookup)
    monkeypatch.setattr(go_range_fields, "range_owner", lambda *_a: ({"path": "a/t.go"}, set()))
    monkeypatch.setattr(go_receivers, "verified_method_keys", lambda *_a: set())
    return lambda edges_only: ingest_edges._go_rows(
        _GoRepo(),  # type: ignore[arg-type]
        "o",
        "n",
        _GO,  # type: ignore[arg-type]
        {},
        [("a.audio::Track::Play", "id")],
        edges_only,
    )


def _java_static(monkeypatch: pytest.MonkeyPatch) -> Run:
    target = "src/lib/Checks.java"
    owner = lang_java.StaticOwner(target, "lib", (target,))

    async def present(*_a: object) -> set[str]:
        return {target}

    async def no_heritage(*_a: object) -> list[Any]:
        return []

    monkeypatch.setattr(gitrepo, "blob_paths_at", present)
    monkeypatch.setattr(lang_java, "static_sites", lambda *_a: {owner: []})
    monkeypatch.setattr(ingest_edges, "_java_heritage_edges", no_heritage)
    pf = SimpleNamespace(includes=[target], path="src/app/Request.java")

    def run(edges_only: bool) -> Awaitable[object]:
        stats = FileIngestStats(path=pf.path, edges_only=edges_only)
        table = {"checkLength": [("id", "lib::Checks::checkLength", "method")]}
        return ingest_edges._java_edges(None, "o", "n", pf, [], table, stats)  # type: ignore[arg-type]

    return run


def _rust_calls(monkeypatch: pytest.MonkeyPatch) -> Run:
    async def boom(*_a: object) -> list[Any]:
        raise TimeoutError("sibling read timed out")

    monkeypatch.setattr(ingest_edges, "_rust_edges", boom)
    pf = SimpleNamespace(lang="rust", includes=["src/b.rs"], path="src/a.rs")
    names = ingest_edges._EdgeNames({"f": [("id", "f", "function")]}, {}, [], {})

    def run(edges_only: bool) -> Awaitable[object]:
        stats = FileIngestStats(path=pf.path, edges_only=edges_only)
        return ingest_edges._language_pass_edges(None, "o", "n", pf, [], names, stats)  # type: ignore[arg-type]

    return run


def _python_reads(monkeypatch: pytest.MonkeyPatch) -> Run:
    monkeypatch.setattr(py_member_reads, "receiver_targets", lambda *_a: {("x", 1): "id"})

    class Repo:
        async def declared_types_for_symbols(self, *_a: object) -> dict[str, tuple[str, str]]:
            return {"id": ("m/other.py", "Other")}

    pf = parse_file("m/a.py", b"def f(c):\n    return c.x\n")
    names = ingest_edges._EdgeNames({}, {}, [], {})
    return lambda edges_only: ingest_edges._python_read_edges(
        Repo(),  # type: ignore[arg-type]
        "o",
        "n",
        pf,
        names,
        None,
    )


@pytest.mark.parametrize(
    "case",
    [_header, _go_analysis, _go_declarations, _java_static, _rust_calls, _python_reads],
    ids=[
        "header",
        "go-range-analysis",
        "go-range-declarations",
        "java-static",
        "rust-calls",
        "python-reads",
    ],
)
@pytest.mark.parametrize("edges_only", [False, True], ids=["ingest", "edges-only"])
async def test_a_failed_read_fails_only_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch, case: Callable[[pytest.MonkeyPatch], Run], edges_only: bool
) -> None:
    run = case(monkeypatch)
    with (
        ingest_resolve.git_text_source("mirror", "a" * 40),
        ingest_resolve.strict_reads(edges_only),
    ):
        if edges_only:
            with pytest.raises((gitrepo.GitError, RuntimeError, TimeoutError)):
                await run(True)
        else:
            await run(False)


async def test_a_strict_read_still_reads_an_absent_or_oversized_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def show_file(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes | None:
        if path == "big.py":
            raise gitrepo.BlobTooLarge(path, 99, "0" * 40, max_bytes, b"x")
        return None

    monkeypatch.setattr(gitrepo, "show_file", show_file)
    with ingest_resolve.git_text_source("mirror", "b" * 40), ingest_resolve.strict_reads(True):
        assert await ingest_resolve._git_text("o", "n", "gone.py", 8) is None
        assert await ingest_resolve._git_text("o", "n", "big.py", 8) == ""


@pytest.mark.parametrize("strict", [False, True], ids=["ingest", "edges-only"])
async def test_a_failed_blob_listing_fails_only_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    async def blob_paths_at(git_dir: str, sha: str, paths: set[str]) -> set[str]:
        raise gitrepo.GitTimedOut("git cat-file timed out")

    monkeypatch.setattr(gitrepo, "blob_paths_at", blob_paths_at)
    with ingest_resolve.git_text_source("mirror", "c" * 40), ingest_resolve.strict_reads(strict):
        if strict:
            with pytest.raises(gitrepo.GitTimedOut):
                await ingest_resolve._git_blob_paths({"a.py"})
        else:
            assert await ingest_resolve._git_blob_paths({"a.py"}) == set()


async def test_a_failed_module_read_keeps_the_renamed_calls_of_every_importer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call of a renamed import binds only through the module's exact text. The index
    phase cached the indexed text a failed read fell back to: the edge pass takes neither
    that answer nor its own failed read, and binds the call once the mirror answers."""
    module, text = "pkg/m.py", b"def f():\n    return 1\n"
    table = {"f": [("idF", "pkg.m::f", "function")]}

    class Repo:
        async def name_candidates(self, _o: str, _n: str, names: Any) -> dict[str, Any]:
            return {n: table[n] for n in names if n in table}

        async def live_path_set(self, *_a: object) -> set[str]:
            return {module, "pkg/a.py", "pkg/b.py"}

        async def live_paths_present(self, _o: str, _n: str, paths: Any) -> set[str]:
            return {p for p in paths if p == module}

        async def live_text_for_path(self, *_a: object) -> str:
            return text.decode()

    async def derive(path: str, *, edges_only: bool) -> tuple[str, list[str]]:
        pf = parse_file(path, b"from pkg.m import f as g\n\n\ndef h():\n    return g()\n")
        stats = FileIngestStats(path=path, edges_only=edges_only)
        edges, _ = await ingest_edges._derive_edges(Repo(), "o", "n", pf, path, stats)  # type: ignore[arg-type]
        return stats.error, [e.to_symbol_id for e in edges if e.edge_kind == "calls"]

    async def show_file(*_a: object, **_k: object) -> bytes:
        return text

    with ingest_resolve.git_text_source("mirror", "d" * 40):
        assert (await derive("pkg/a.py", edges_only=False))[0] == ""
        for path in ("pkg/a.py", "pkg/b.py"):
            error, _ = await derive(path, edges_only=True)
            assert error == "edges: GitError"
        monkeypatch.setattr(gitrepo, "show_file", show_file)
        assert await derive("pkg/b.py", edges_only=True) == ("", ["idF"])


async def test_a_header_parse_that_could_not_run_is_not_kept_for_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full ingest goes on without the header. The next edges-only file parses it again
    and fails, where a kept "no header" would retire the calls bound through it."""
    from server.code.app.index import ingest_headers
    from server.code.domain.extract.bounded_parse import ParseTimeout

    class Repo:
        async def live_paths_present(self, _o: str, _n: str, paths: Any) -> set[str]:
            return {p for p in paths if p == "src/a.h"}

        async def chunks_of_path(self, *_a: object, **_k: object) -> list[dict[str, Any]]:
            return [{"start_line": 1, "end_line": 1, "content": "int f();", "chunk_index": 0}]

    def killed(*_a: object) -> None:
        raise ParseTimeout("killed twice", ran=False)

    monkeypatch.setattr(ingest_headers, "_needs_header", lambda *_a: True)
    monkeypatch.setattr(ingest_edges.HeaderDecls, "add_source", killed)
    ingest_headers.forget_headers()
    pf = parse_file("src/a.cpp", b"int g() { return f(); }\n")

    async def context(edges_only: bool) -> object:
        stats = FileIngestStats(path="src/a.cpp", edges_only=edges_only)
        return await ingest_headers.header_context(Repo(), "o", "n", pf, "src/a.cpp", stats)  # type: ignore[arg-type]

    assert await context(False) is None
    with pytest.raises(ParseTimeout):
        await context(True)


@pytest.mark.parametrize("ran", [True, False], ids=["past-its-limits", "could-not-run"])
@pytest.mark.parametrize(
    ("path", "source", "step"),
    [
        ("src/A.java", b"class A { void f() { g(); } void g() {} }\n", "_java_edges"),
        ("src/a.rs", b"mod b;\nfn g() {}\nfn f() { g(); }\n", "_rust_edges"),
        ("a/a.go", b"package a\nfunc g() {}\nfunc f() { g() }\n", "_go_lane_context"),
    ],
    ids=["java", "rust", "go"],
)
async def test_a_sibling_parse_past_its_limits_skips_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch, path: str, source: bytes, step: str, ran: bool
) -> None:
    """Its live edges stay either way; only a parse that could not run is tried again."""

    async def stopped(*_a: object, **_k: object) -> None:
        raise ParseTimeout("stopped", ran=ran)

    async def names(*_a: object) -> ingest_edges._EdgeNames:
        return ingest_edges._EdgeNames({"g": [("id", "g", "function")]}, {}, [], {})

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(ingest_edges, step, stopped)
    monkeypatch.setattr(ingest_edges, "_edge_names", names)
    monkeypatch.setattr(ingest_edges, "_resolve_lane_includes", nothing)
    stats = FileIngestStats(path=path, edges_only=True)
    pf = parse_file(path, source)
    pf.includes = pf.includes or ["src/b.rs"]
    assert await ingest_edges._derive_edges(None, "o", "n", pf, path, stats) == ([], [])  # type: ignore[arg-type]
    assert stats.error == "edges: ParseTimeout" and stats.skipped is ran
