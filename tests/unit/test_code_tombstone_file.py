"""A file deleted at HEAD leaves no live row behind: tombstone_file retires its chunks,
parser symbols, parser edges, caller guards, declined call sites, test facets, contract
facts, registration facts and file row, each as a newer version of the same key, and
forgets the file's cached header text. Its calls go to the commit's risk refresh as gone.
The two disclosure tables are best effort: their failure never keeps the file's own rows
alive. The test facets, contract and registration facts are not: their failure fails the
delete before the file row goes.

`ingest_file` retires a path the same way when the denylist now refuses it, and when no
parser reads its new content. A file grown past `code_ingest_max_file_bytes` is retired
too, all but its file row, which is rewritten with the reason."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import pytest

from server.code.app.index import ingest, ingest_headers, ingest_stats
from server.code.app.index.denylist import GENERATED_REFUSAL
from server.code.app.index.gitrepo import BlobTooLarge
from server.code.app.index.ingest_parse import detect_lang
from server.code.app.unit_risk import CallerMove
from server.code.domain.extract.lang_sql_dialect import CONF_FOLDER, FACET_DIALECT
from server.code.store.index import ScipSite
from server.settings import settings
from tests.unit.code_fixtures import NODE_SCRIPT

PATH = "src/gone.cpp"
NODE_PATH = "tools/bin/grep"  # holds `NODE_SCRIPT`


def _live(**key: Any) -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "path": PATH, "version": 1, "tombstoned_at": None, **key}


class _Repo:
    def __init__(
        self,
        *,
        fail: str = "",
        facets: list[dict[str, Any]] | None = None,
        contracts: list[dict[str, Any]] | None = None,
        registrations: list[dict[str, Any]] | None = None,
    ) -> None:
        self.fail = fail
        self.facets = facets or []
        self.contracts = contracts or []
        self.registrations = registrations or []
        self.inserted: dict[str, list[dict[str, Any]]] = {}
        self.order: list[str] = []
        self.tiers: list[tuple[str, str]] = []

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str, *, with_embedding: bool
    ) -> list[dict[str, Any]]:
        assert with_embedding, "a tombstone keeps the vector the live row had"
        return [_live(chunk_id="c1", path=path), _live(chunk_id="c2", path=path)]

    async def live_symbols_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        self.tiers.append(("symbols", tier))
        return [_live(symbol_id="s1", name="f", qualified_name="DB::f", path=path)]

    async def live_edges_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        self.tiers.append(("edges", tier))
        ends = {"from_symbol_id": "s1", "to_symbol_id": "s9"}
        names = {"from_qualified_name": "DB::f", "to_qualified_name": "DB::g"}
        return [_live(edge_kind="calls", line=4, path=path, **ends, **names)]

    async def live_call_guards_for_path(self, org: str, ns: str, path: str) -> list[Any]:
        if self.fail == "guards":
            raise RuntimeError("code_caller_guards unavailable")
        return [_live(from_symbol_id="s1", path=path)]

    async def live_call_misses_for_path(self, org: str, ns: str, path: str) -> list[Any]:
        if self.fail == "misses":
            raise RuntimeError("code_call_sites_unresolved unavailable")
        return [_live(callee_name="helper", line=7, path=path)]

    async def live_facets_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        if self.fail == "facets":
            raise RuntimeError("code_test_facets unavailable")
        return list(self.facets)

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        if self.fail == "contracts":
            raise RuntimeError("code_contract_facets unavailable")
        return list(self.contracts)

    async def live_registrations_for_path(self, org: str, ns: str, path: str) -> list[Any]:
        if self.fail == "registrations":
            raise RuntimeError("code_registrations unavailable")
        return list(self.registrations)

    async def live_files_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return [_live(lang="cpp", path=path)]

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.order.append(table)
        self.inserted.setdefault(table, []).extend(rows)


def _tombstone(repo: _Repo) -> ingest_stats.FileIngestStats:
    return asyncio.run(
        ingest.tombstone_file(repo, "o", "n", path=PATH, embedding_model="m")  # type: ignore[arg-type]
    )


def test_every_live_row_of_the_file_gets_a_tombstone_in_its_own_table() -> None:
    repo = _Repo()
    stats = _tombstone(repo)

    assert {t: len(rows) for t, rows in repo.inserted.items()} == {
        "code_chunks": 2,
        "code_symbols": 1,
        "code_edges": 1,
        "code_caller_guards": 1,
        "code_call_sites_unresolved": 1,
        "code_files": 1,
    }
    for rows in repo.inserted.values():
        # a newer version of the same key, marked retired
        assert all(r["tombstoned_at"] is not None and r["version"] > 1 for r in rows)
        assert all(r["path"] == PATH and r["namespace"] == "n" for r in rows)
    assert [r["chunk_id"] for r in repo.inserted["code_chunks"]] == ["c1", "c2"]
    assert [r["callee_name"] for r in repo.inserted["code_call_sites_unresolved"]] == ["helper"]
    # only the parser tier's rows: compiler-tier rows belong to their own pass
    assert repo.tiers == [("symbols", "treesitter"), ("edges", "treesitter")]
    assert (stats.chunks_tombstoned, stats.symbols_tombstoned, stats.edges_tombstoned) == (2, 1, 1)
    assert (stats.guards_tombstoned, stats.misses_tombstoned) == (1, 1)
    assert stats.symbol_names_removed == ["f"] and stats.symbols_tombstoned_ids == ["s1"]
    # the deleted call leaves its target one caller fewer and its caller one callee fewer
    assert stats.caller_moves == [CallerMove("s9", (ScipSite("calls", "f", "g", PATH, 4),), ())]
    assert stats.call_sources == ["s1"]
    # a file with no contract row writes nothing to that table
    assert stats.contracts_tombstoned == 0


class _Refuse:
    def refusal(self, path: str, source: bytes) -> str:
        return "excluded: vendored path"


def test_a_file_the_denylist_now_refuses_hands_its_calls_to_the_risk_refresh() -> None:
    """The denylist refusal tombstones the file as a delete does, through either reader."""
    move = CallerMove("s9", (ScipSite("calls", "f", "g", PATH, 4),), ())
    stats = asyncio.run(
        ingest.ingest_file(
            _Repo(),  # type: ignore[arg-type]
            "o",
            "n",
            path=PATH,
            source=b"int f();",
            commit_sha="a" * 40,
            embedding_model="m",
            denylist=_Refuse(),  # type: ignore[arg-type]
        )
    )
    assert (stats.excluded, stats.caller_moves, stats.call_sources) == (
        "excluded: vendored path",
        [move],
        ["s1"],
    )
    too_large = BlobTooLarge(PATH, 10**9, "b" * 40, 10**6, b"int f();")
    stats = asyncio.run(
        ingest.record_oversize(
            _Repo(),  # type: ignore[arg-type]
            "o",
            "n",
            path=PATH,
            too_large=too_large,
            commit_sha="a" * 40,
            embedding_model="m",
            denylist=_Refuse(),  # type: ignore[arg-type]
        )
    )
    assert (stats.caller_moves, stats.call_sources) == ([move], ["s1"])


def _ingest_no_parser(repo: _Repo, **kw: Any) -> ingest_stats.FileIngestStats:
    return asyncio.run(
        ingest.ingest_file(
            repo,  # type: ignore[arg-type]
            "o",
            "n",
            path=NODE_PATH,
            source=NODE_SCRIPT,
            commit_sha="a" * 40,
            embedding_model="m",
            **kw,
        )
    )


def test_a_file_no_parser_now_reads_is_tombstoned_as_a_delete_is() -> None:
    """Fails when the ingest skips the file and leaves its earlier rows live: they answer
    for bytes the path no longer holds."""
    assert detect_lang(NODE_PATH, NODE_SCRIPT) == ""
    contracts = [_live(facet_kind="http_call", name="GET /v1/orders/{}", path=NODE_PATH)]
    registrations = [_live(role="table", key="T.run", path=NODE_PATH)]
    repo = _Repo(contracts=contracts, registrations=registrations)
    stats = _ingest_no_parser(repo)
    assert stats.skipped and not stats.excluded
    assert {t: len(rows) for t, rows in repo.inserted.items()} == {
        "code_chunks": 2,
        "code_symbols": 1,
        "code_edges": 1,
        "code_caller_guards": 1,
        "code_call_sites_unresolved": 1,
        "code_contract_facets": 1,
        "code_registrations": 1,
        "code_files": 1,
    }
    assert all(r["path"] == NODE_PATH for rows in repo.inserted.values() for r in rows)
    assert repo.order[-1] == "code_files"
    move = CallerMove("s9", (ScipSite("calls", "f", "g", NODE_PATH, 4),), ())
    assert (stats.caller_moves, stats.call_sources) == ([move], ["s1"])


class _NoRows(_Repo):
    async def live_chunks_for_path(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    async def live_symbols_for_path(self, *a: Any) -> list[dict[str, Any]]:
        return []

    async def live_edges_for_path(self, *a: Any) -> list[dict[str, Any]]:
        return []

    async def live_call_guards_for_path(self, *a: Any) -> list[Any]:
        return []

    async def live_call_misses_for_path(self, *a: Any) -> list[Any]:
        return []

    async def live_files_for_path(self, *a: Any) -> list[dict[str, Any]]:
        return []


def test_a_file_no_parser_reads_with_no_live_rows_writes_no_row() -> None:
    """A path no parser reads that was never indexed (an extension no parser claims) is
    retired as a refused path is, and finds nothing to tombstone."""
    repo = _NoRows()
    stats = _ingest_no_parser(repo)
    assert stats.skipped and not any(repo.inserted.values())


def test_a_dependents_reextraction_of_a_file_no_parser_reads_writes_nothing() -> None:
    """The content did not change under `edges_only`: its rows are the last full ingest's to
    keep or retire."""
    repo = _Repo()
    stats = _ingest_no_parser(repo, edges_only=True)
    assert stats.skipped and (repo.tiers, repo.inserted) == ([], {})


@pytest.mark.parametrize(
    ("live_hash", "retired"),
    [(hashlib.sha256(NODE_SCRIPT).hexdigest(), False), ("0" * 64, True)],
    ids=["unchanged", "changed"],
)
def test_a_scoped_heal_retires_a_file_no_parser_reads_only_when_its_bytes_changed(
    live_hash: str, retired: bool
) -> None:
    """The extractor walk heals a stage scope over bytes its live row's hash names: their
    rows were read from those bytes, by a build that reads them, and stay. Fails when the
    walk retires them. A scope over changed bytes is not honoured, so the rows go."""
    repo = _Repo()
    stats = _ingest_no_parser(repo, stages=frozenset({"chunk"}), live_content_hash=live_hash)
    assert stats.skipped and bool(repo.inserted) is retired


class _Generated:
    def refusal(self, path: str, source: bytes) -> str:
        return f"{GENERATED_REFUSAL} (marker:@generated)"


def test_a_generated_file_no_parser_reads_keeps_its_reason() -> None:
    """A generated file is indexed for its declarations; one no parser reads keeps the
    reason the counters report it under, and its earlier rows go."""
    repo = _Repo()
    stats = _ingest_no_parser(repo, denylist=_Generated())
    assert (stats.excluded, stats.declared_only) == (
        f"{GENERATED_REFUSAL} (marker:@generated)",
        True,
    )
    assert stats.call_sources == ["s1"] and len(repo.inserted["code_files"]) == 1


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
    assert repo.order.index("code_contract_facets") < repo.order.index("code_files")
    assert repo.order[-1] == "code_files"


def test_a_deleted_file_takes_its_registration_rows_before_its_file_row() -> None:
    held = [
        _live(role="table", key="T.run", line=4, ordinal=0, symbol="run_get"),
        _live(role="file", key="", line=0, ordinal=0, symbol="b" * 40),
    ]
    repo = _Repo(registrations=held)
    _tombstone(repo)

    rows = repo.inserted["code_registrations"]
    assert [(r["role"], r["key"], r["path"]) for r in rows] == [
        ("table", "T.run", PATH),
        ("file", "", PATH),
    ]
    assert all(r["tombstoned_at"] is not None and r["version"] > 1 for r in rows)
    assert repo.order[-2:] == ["code_registrations", "code_files"]


def test_a_deleted_file_takes_its_test_facet_rows_before_its_file_row() -> None:
    """Fails when the delete leaves the rows `code.tests_for` and the closest-test scoring
    read: each names a test at a path that no longer exists. A dialect row the folder
    pass wrote goes with the file too."""
    held = [
        _live(facet_kind="table", name="orders", ordinal=0, line=3, confidence=1.0),
        _live(
            facet_kind=FACET_DIALECT, name="clickhouse", ordinal=0, line=1, confidence=CONF_FOLDER
        ),
    ]
    repo = _Repo(facets=held)
    _tombstone(repo)

    rows = repo.inserted["code_test_facets"]
    assert [(r["facet_kind"], r["name"], r["path"]) for r in rows] == [
        ("table", "orders", PATH),
        ("dialect", "clickhouse", PATH),
    ]
    assert all(r["tombstoned_at"] is not None and r["version"] > 1 for r in rows)
    assert repo.order.index("code_test_facets") < repo.order.index("code_files")


def _grown(repo: _Repo, **kw: Any) -> ingest_stats.FileIngestStats:
    return asyncio.run(
        ingest.ingest_file(
            repo,  # type: ignore[arg-type]
            "o",
            "n",
            path="src/app.py",
            source=b"def f():\n    return 1\n" * 8,
            commit_sha="a" * 40,
            embedding_model="m",
            **kw,
        )
    )


def _error_row_replaces_the_file_row(repo: _Repo, path: str) -> None:
    """Every earlier row of `path` has its tombstone, and the one live file row is the
    error row written after them: no tombstone of the file row, which would hide it."""
    tombstoned = {t: len(rows) for t, rows in repo.inserted.items() if t != "code_files"}
    assert tombstoned == {
        "code_chunks": 2,
        "code_symbols": 1,
        "code_edges": 1,
        "code_caller_guards": 1,
        "code_call_sites_unresolved": 1,
        "code_test_facets": 1,
        "code_contract_facets": 1,
        "code_registrations": 1,
    }
    for table, rows in repo.inserted.items():
        if table != "code_files":
            assert all(r["tombstoned_at"] is not None and r["path"] == path for r in rows)
    (file,) = repo.inserted["code_files"]
    assert (file["path"], file["tombstoned_at"], file["chunk_count"]) == (path, None, 0)
    assert file["index_error"].startswith(f"{ingest_stats.SKIPPED}: ")
    assert repo.order[-1] == "code_files" and repo.order.count("code_files") == 1


def _held_rows(path: str) -> _Repo:
    return _Repo(
        facets=[_live(facet_kind="env_var", name="API_TOKEN", path=path)],
        contracts=[_live(facet_kind="http_call", name="GET /v1/orders/{}", path=path)],
        registrations=[_live(role="table", key="T.run", path=path)],
    )


def test_a_file_that_grows_past_the_size_cap_keeps_no_row_of_its_earlier_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the ingest records the error and leaves the earlier content's chunks,
    symbols and facets live: search, grep and the symbol reads serve them as the file's
    current text, under a file row that says it has no chunk."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 16)
    repo = _held_rows("src/app.py")
    stats = _grown(repo)
    assert stats.error.startswith(ingest_stats.SKIPPED) and not stats.excluded
    _error_row_replaces_the_file_row(repo, "src/app.py")
    move = CallerMove("s9", (ScipSite("calls", "f", "g", "src/app.py", 4),), ())
    assert (stats.caller_moves, stats.call_sources) == ([move], ["s1"])


def test_a_blob_the_mirror_holds_past_the_size_cap_keeps_no_row_of_its_earlier_content() -> None:
    """The same verdict from the blob's size alone, for a file the commit pass and the
    reconcile do not read."""
    path = "src/app.py"
    too_large = BlobTooLarge(path, 10**9, "b" * 40, 10**6, b"def f():\n")
    repo = _held_rows(path)
    stats = asyncio.run(
        ingest.record_oversize(
            repo,  # type: ignore[arg-type]
            "o",
            "n",
            path=path,
            too_large=too_large,
            commit_sha="a" * 40,
            embedding_model="m",
        )
    )
    assert stats.error.startswith(ingest_stats.SKIPPED) and not stats.excluded
    _error_row_replaces_the_file_row(repo, path)
    (file,) = repo.inserted["code_files"]
    assert (file["blob_sha"], file["size_bytes"]) == ("b" * 40, 10**9)
    move = CallerMove("s9", (ScipSite("calls", "f", "g", path, 4),), ())
    assert (stats.caller_moves, stats.call_sources) == ([move], ["s1"])


def test_a_dependents_reextraction_of_a_file_past_the_size_cap_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under `edges_only` the content did not change: its rows are the last full
    ingest's."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 16)
    repo = _held_rows("src/app.py")
    stats = _grown(repo, edges_only=True)
    assert stats.skipped and repo.inserted == {}


def test_with_the_facts_off_a_delete_neither_reads_nor_retires_registration_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_registration_facts", False)
    repo = _Repo(fail="registrations", registrations=[_live(role="file", key="")])
    _tombstone(repo)
    assert "code_registrations" not in repo.inserted
    assert repo.order[-1] == "code_files"


@pytest.mark.parametrize("fail", ["facets", "contracts", "registrations"])
def test_a_failing_fact_read_fails_the_delete_and_keeps_the_file_row(fail: str) -> None:
    repo = _Repo(fail=fail, registrations=[_live(role="file", key="")])
    with pytest.raises(RuntimeError, match="unavailable"):
        _tombstone(repo)
    assert "code_registrations" not in repo.inserted
    assert "code_files" not in repo.inserted


@pytest.mark.parametrize("fail", ["guards", "misses"])
def test_a_failing_disclosure_table_still_retires_the_file(fail: str) -> None:
    repo = _Repo(fail=fail)
    stats = _tombstone(repo)
    table = "code_caller_guards" if fail == "guards" else "code_call_sites_unresolved"
    assert table not in repo.inserted
    assert len(repo.inserted["code_files"]) == 1
    assert len(repo.inserted["code_chunks"]) == 2
    assert (stats.guards_tombstoned if fail == "guards" else stats.misses_tombstoned) == 0


def test_the_cached_header_text_of_a_deleted_file_is_forgotten() -> None:
    ingest_headers._header_cache.put(("o", "n", PATH), "struct Gone {};")
    _tombstone(_Repo())
    assert ("o", "n", PATH) not in ingest_headers._header_cache


def test_a_tombstone_names_the_commit_of_the_row_it_retires() -> None:
    """code.branch.diff counts tombstones after `git_head` whatever commit they name: a
    deletion's rows say where the file was last written, not the commit being ingested."""

    class Repo(_Repo):
        async def live_files_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
            return [_live(lang="py", indexed_commit="h" * 40)]

        async def live_symbols_for_path(
            self, org: str, ns: str, path: str, tier: str
        ) -> list[dict[str, Any]]:
            return [_live(symbol_id="s1", name="f", indexed_commit="h" * 40)]

    repo = Repo()
    _tombstone(repo)
    for table in ("code_files", "code_symbols"):
        (row,) = repo.inserted[table]
        assert row["tombstoned_at"] is not None and row["indexed_commit"] == "h" * 40
