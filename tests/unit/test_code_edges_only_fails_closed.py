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
        edges_only=edges_only,
    )


@pytest.mark.parametrize(
    "case",
    [_header, _go_analysis, _go_declarations, _java_static, _python_reads],
    ids=["header", "go-range-analysis", "go-range-declarations", "java-static", "python-reads"],
)
@pytest.mark.parametrize("edges_only", [False, True], ids=["ingest", "edges-only"])
async def test_a_failed_read_fails_only_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch, case: Callable[[pytest.MonkeyPatch], Run], edges_only: bool
) -> None:
    run = case(monkeypatch)
    with ingest_resolve.git_text_source("mirror", "a" * 40):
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
    with ingest_resolve.git_text_source("mirror", "b" * 40):
        assert await ingest_resolve._git_text("o", "n", "gone.py", 8, strict=True) is None
        assert await ingest_resolve._git_text("o", "n", "big.py", 8, strict=True) == ""


@pytest.mark.parametrize("strict", [False, True], ids=["ingest", "edges-only"])
async def test_a_failed_blob_listing_fails_only_an_edges_only_file(
    monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    async def blob_paths_at(git_dir: str, sha: str, paths: set[str]) -> set[str]:
        raise gitrepo.GitTimedOut("git cat-file timed out")

    monkeypatch.setattr(gitrepo, "blob_paths_at", blob_paths_at)
    with ingest_resolve.git_text_source("mirror", "c" * 40):
        if strict:
            with pytest.raises(gitrepo.GitTimedOut):
                await ingest_resolve._git_blob_paths({"a.py"}, strict=True)
        else:
            assert await ingest_resolve._git_blob_paths({"a.py"}) == set()
