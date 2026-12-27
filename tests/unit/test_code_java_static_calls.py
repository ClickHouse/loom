"""Java static calls require an indexed method and a matching declaration at the commit."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import gitrepo, ingest_edges, ingest_resolve
from server.code.app.index.ingest_reconcile import write_edge_diff
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract import lang_java
from server.code.domain.extract.edges_treesitter import Edge, extract_edges_and_misses
from server.code.domain.extract.lang_java import parse_java
from server.settings import settings
from tests.unit.lane_walks import NameRepo, name_table

pytest.importorskip("tree_sitter_java")

CALLER = "src/main/java/app/Request.java"
TARGET = "src/main/java/lib/Checks.java"
IMPORT = "package app;\nimport lib.Checks;\n"
BODY = "class Request { void send() { Checks.checkLength(1); } }"
SOURCE = "package lib; public class Checks { public static void checkLength(int n) {} }"


@pytest.fixture(autouse=True)
def _mirror(monkeypatch: pytest.MonkeyPatch) -> Any:
    files = {TARGET}

    async def present(git_dir: str, sha: str, paths: set[str]) -> set[str]:
        assert 1 <= len(paths) <= 9
        return files & paths

    monkeypatch.setattr(gitrepo, "blob_paths_at", present)
    ingest_resolve.forget_index_reads()
    yield files
    ingest_resolve.forget_index_reads()


class _Repo(NameRepo):
    def __init__(self, source: str, paths: set[str]) -> None:
        super().__init__(name_table(parse_java(TARGET, source.encode())))
        self.paths = paths

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        return self.paths


async def _calls(repo: Any, src: str = IMPORT + BODY, *, revision: str = "a" * 40) -> list[Edge]:
    pf = parse_java(CALLER, src.encode())
    stats = FileIngestStats(path=CALLER)
    with ingest_resolve.git_text_source("mirror", revision):
        edges, _ = await ingest_edges._derive_edges(repo, "o", "java", pf, CALLER, stats)
    assert not stats.error
    return [edge for edge in edges if edge.edge_kind == "calls"]


async def test_import_picks_the_live_overload_by_arity_and_keeps_each_call_site(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = SOURCE[:-1] + " public static void checkLength(int n, String reason) {} }"
    repo = _Repo(source, {TARGET})
    reads = []

    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        reads.append((git_dir, sha, path, max_bytes))
        return source.encode()

    monkeypatch.setattr(gitrepo, "show_file", read)
    src = IMPORT + BODY.replace(
        "Checks.checkLength(1);", 'Checks.checkLength(/* n */ 1);\nChecks.checkLength(2, "why");'
    )
    first, second = await asyncio.gather(_calls(repo, src), _calls(repo, src))
    assert first == second == await _calls(repo, src)
    assert [edge.confidence for edge in first] == [0.9, 0.9]
    assert [edge.to_symbol_id for edge in first] == [sid for sid, _, _ in repo.table["checkLength"]]
    assert [src[start:end] for e in first for start, end in e.site_ranges] == [
        "Checks.checkLength(/* n */ 1)",
        'Checks.checkLength(2, "why")',
    ]
    assert reads == [("mirror", "a" * 40, TARGET, 65536)]


async def test_target_changes_drop_confidence_even_when_the_symbol_id_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo(SOURCE, {TARGET})
    revisions = {
        "a": SOURCE,
        "b": SOURCE.replace("static", "/* static */"),
        "c": SOURCE[:-1] + " public static void checkLength(String n) {} }",
        "d": SOURCE.replace("package lib", "package other"),
    }

    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes | None:
        return revisions[sha[0]].encode() if sha[0] in revisions else None

    monkeypatch.setattr(gitrepo, "show_file", read)
    edges = [(await _calls(repo, revision=sha * 40))[0] for sha in "abcdea"]
    assert [edge.confidence for edge in edges] == [0.9, 0.6, 0.6, 0.6, 0.6, 0.9]
    assert len({edge.to_symbol_id for edge in edges}) == 1


async def test_reingest_replaces_the_grade_then_retires_the_deleted_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo(SOURCE, {TARGET})
    store = AsyncMock()
    store.live_edges_for_path.return_value = []
    overloaded = SOURCE[:-1] + " public static void checkLength(String s) {} }"

    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        return (SOURCE if sha[0] == "a" else overloaded).encode()

    monkeypatch.setattr(gitrepo, "show_file", read)
    for revision, source in (("a", SOURCE), ("b", overloaded), ("c", "")):
        repo.table = name_table(parse_java(TARGET, source.encode()))
        edges = await _calls(repo, revision=revision * 40)
        stats = FileIngestStats(path=CALLER)
        await write_edge_diff(store, "o", "java", CALLER, edges, revision * 40, stats)
        table, rows = store.insert_rows.call_args.args
        assert table == "code_edges"
        if source:
            live = [row for row in rows if row["tombstoned_at"] is None]
            assert [row["confidence"] for row in live] == [0.9 if revision == "a" else 0.6]
            store.live_edges_for_path.return_value = live
        else:
            assert not edges and stats.edges_tombstoned == 1
            assert rows[0]["tombstoned_at"] is not None


@pytest.mark.parametrize(
    "src",
    [
        IMPORT.replace("lib.Checks", "external.Checks") + BODY,
        IMPORT.replace("lib.Checks", "lib.*") + BODY,
        IMPORT + "import lib2.Checks;\n" + BODY,
        IMPORT + "import lib2./* alternate */ Checks;\n" + BODY,
        IMPORT + "import lib2.// alternate\n Checks;\n" + BODY,
        IMPORT + "import static lib2.Fields.*;\n" + BODY,
        IMPORT + "import static lib2.Fields.Checks;\n" + BODY,
        IMPORT + "import static lib2.Fields./* canonical */ Checks;\n" + BODY,
        IMPORT + "import static lib2.Fields.// canonical\n Checks;\n" + BODY,
        IMPORT + BODY.replace("send()", "send(Object Checks)"),
        IMPORT + BODY.replace("void send", "Object Checks; void send"),
        IMPORT + BODY.replace("Checks.checkLength", "var Checks = service; Checks.checkLength"),
        IMPORT + BODY.replace("Request", "Request<Checks>"),
        IMPORT + BODY.replace("Request", "Request extends Base"),
        IMPORT + BODY.replace("Request", "Request implements Service"),
        IMPORT + BODY.replace("void send", "Object x = new Object(){void send(){}}; void send"),
        IMPORT + "package other;\n" + BODY,
        IMPORT + BODY.replace("void send", "class Checks {} void send"),
        IMPORT + BODY.replace("Checks.", "this.Checks."),
        IMPORT + BODY.replace("Checks.", "service."),
        IMPORT + BODY.replace("Checks.", "forEach(Checks -> Checks.").replace("(1);", "(1));"),
        IMPORT
        + BODY.replace("Checks.", "new Object() { void f() { Checks.").replace("(1);", "(1); } };"),
        IMPORT + BODY.replace("Checks.", "other.checkLength(2); Checks."),
        IMPORT + BODY.replace("Checks.", r"/* \u000a */ Checks."),
        IMPORT + BODY + " broken",
    ],
)
async def test_an_unproved_receiver_stays_weak_without_reading_any_blob(
    src: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = []

    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        reads.append(path)
        return SOURCE.encode()

    monkeypatch.setattr(gitrepo, "show_file", read)
    calls = await _calls(_Repo(SOURCE, {TARGET}), src)
    assert [edge.confidence for edge in calls] == [0.6]
    assert not reads


@pytest.mark.parametrize(
    "source",
    [
        SOURCE.replace("class Checks", "class Checks extends Parent"),
        SOURCE.replace("public class", "class"),
        SOURCE.replace("public static", "private static"),
        SOURCE.replace("public static", "public /* static */"),
        SOURCE.replace("public static", "public private static"),
        SOURCE.replace("public static", "public abstract static"),
        SOURCE.replace(") {}", ");"),
        SOURCE.replace("package lib;", "package lib; package other;"),
        SOURCE[:-1] + " public static void checkL\u200cength(String s) {} }",
        SOURCE.replace("int n", "int... args"),
        SOURCE.replace("int n", "int n, int limit"),
        SOURCE.replace("int n", "String text"),
        SOURCE.replace("class Checks", "class Alternate"),
        SOURCE[:-1] + " public static void checkLength(int... args) {} }",
        SOURCE[:-1] + " private void checkLength(String s) {} }",
        SOURCE + " class Checks {}",
        SOURCE + " broken",
    ],
)
async def test_the_live_name_alone_cannot_prove_the_declaration(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        return source.encode()

    monkeypatch.setattr(gitrepo, "show_file", read)
    assert [e.confidence for e in await _calls(_Repo(SOURCE, {TARGET}))] == [0.6]


@pytest.mark.parametrize(
    "peer",
    [
        "src/main/kotlin/lib/Checks.kt",
        "src/main/scala/lib/Checks.scala",
        "src/main/kotlin/lib/Checks.java",
        "src/main/java/lib/Checks.kt",
        "src/main/java/lib/Checks.scala",
    ],
)
async def test_a_sibling_appears_and_disappears_ahead_of_the_live_path_cache(
    peer: str, _mirror: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _Repo(SOURCE, {TARGET})
    read = AsyncMock(return_value=SOURCE.encode())
    monkeypatch.setattr(gitrepo, "show_file", read)
    assert [e.confidence for e in await _calls(repo)] == [0.9]
    _mirror.add(peer)
    assert [e.confidence for e in await _calls(repo, revision="b" * 40)] == [0.6]
    ingest_resolve.forget_index_reads()
    repo.paths.add(peer)
    assert [e.confidence for e in await _calls(repo, revision="b" * 40)] == [0.6]
    _mirror.remove(peer)
    assert [e.confidence for e in await _calls(repo, revision="c" * 40)] == [0.9]
    assert [call.args[2] for call in read.await_args_list] == [TARGET, TARGET]


async def test_missing_revision_and_failed_owner_lookup_cannot_promote_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo(SOURCE, {TARGET})
    read = AsyncMock(return_value=SOURCE.encode())
    monkeypatch.setattr(gitrepo, "show_file", read)
    assert [e.confidence for e in await _calls(repo, revision="")] == [0.6]
    with monkeypatch.context() as patch:
        patch.setattr(gitrepo, "blob_paths_at", AsyncMock(side_effect=gitrepo.GitError("offline")))
        assert [e.confidence for e in await _calls(repo)] == [0.6]
    assert not read.await_count
    assert [e.confidence for e in await _calls(repo)] == [0.9]


async def test_git_cannot_create_an_unindexed_import(monkeypatch: pytest.MonkeyPatch) -> None:
    metadata = AsyncMock(return_value={TARGET})
    monkeypatch.setattr(gitrepo, "blob_paths_at", metadata)
    assert [edge.confidence for edge in await _calls(_Repo(SOURCE, set()))] == [0.6]
    assert not metadata.await_count


@pytest.mark.parametrize(
    "root,package",
    [("src/test/java", "lib"), ("src/main/java", "lib.Outer"), ("src/main/java", "lib.java")],
)
def test_every_possible_import_owner_must_trigger_the_same_repair(root: str, package: str) -> None:
    target = f"{root}/{package.replace('.', '/')}/Checks.java"
    pf = parse_java(f"{root}/app/Request.java", (IMPORT.replace("lib", package) + BODY).encode())
    pf.includes = [target]
    owner = parse_java(target, SOURCE.replace("lib", package).encode())
    edges, _ = extract_edges_and_misses(pf, name_table(owner))
    assert [e.confidence for e in edges if e.edge_kind == "calls"] == [0.6]
    assert not lang_java.static_sites(pf, edges)


async def test_one_caller_limits_sibling_reads_and_respects_the_ingest_cap(
    _mirror: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = {
        TARGET.replace("Checks", "Checks" + i): SOURCE.replace("Checks", "Checks" + i).replace(
            "checkLength", "checkLength" + i
        )
        for i in "1234"
    }
    repo = _Repo(SOURCE, set(sources))
    _mirror.update(sources)
    repo.table = name_table(*(parse_java(p, s.encode()) for p, s in sources.items()))
    reads = []

    async def read(git_dir: str, sha: str, path: str, max_bytes: int) -> bytes:
        reads.append((path, max_bytes))
        return sources[path].encode()

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1024)
    monkeypatch.setattr(gitrepo, "show_file", read)
    imports = "".join(f"import lib.Checks{i};\n" for i in "1234")
    calls = "".join(f"Checks{i}.checkLength{i}(1);\n" for i in "1234")
    src = "package app;\n" + imports + BODY.replace("Checks.checkLength(1);", calls)
    assert [e.confidence for e in await _calls(repo, src)] == [0.9, 0.9, 0.9, 0.6]
    assert reads == [(path, 1024) for path in list(sources)[:3]]


async def test_a_large_caller_skips_the_probe_and_a_failed_parse_can_retry_at_the_same_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = AsyncMock(return_value=SOURCE.encode())
    monkeypatch.setattr(gitrepo, "show_file", read)
    repo = _Repo(SOURCE, {TARGET})
    assert [e.confidence for e in await _calls(repo, IMPORT + BODY + " " * 131072)] == [0.6]
    assert read.await_count == 0

    def unavailable(path: str, package: str, source: bytes) -> None:
        raise TimeoutError("parse budget exhausted")

    with monkeypatch.context() as patch:
        patch.setattr(lang_java, "static_methods", unavailable)
        assert [e.confidence for e in await _calls(repo)] == [0.6]
    assert [e.confidence for e in await _calls(repo)] == [0.9]
    assert read.await_count == 2
