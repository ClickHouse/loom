"""The purges a legal hold keeps from a held document: the retired-version purge, the
purge of old tombstones of what documents derive, and the original-blob sweep. Each
reads which namespaces hold anything once per batch and org, and adds the hold filter
only in those; holds that cannot be read keep everything of their org. The sweep reads
a namespace's holds again next to each delete of its originals."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HoldsUnreadable, held_params
from server.knowledge.store import blobs
from server.knowledge.store import document_purge as purge_store
from server.knowledge.store import retired_purge as store
from server.knowledge.workers import blob_gc
from server.knowledge.workers import retired_purge as worker
from server.workers import pass_context

NOW = datetime(2030, 1, 1, 12, 0, 0)
HELD_PREDICATE = "(namespace, source_uri) NOT IN ("


class _Client:
    """A ClickHouse client noting each statement; reads answer `rows` by a needle."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows or {}
        self.fail: str = ""  # a needle whose statement raises

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        if self.fail and self.fail in sql:
            raise RuntimeError("legal hold target of an unknown kind")
        return next((r for k, r in self.rows.items() if k in sql), [])


def _held_reads(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[tuple]:
    """`namespaces_with_active_holds`, answering per org a set or raising for None."""
    reads: list[tuple] = []

    async def read(org: str, namespaces: Sequence[str] | None = None) -> set[str]:
        reads.append((org, None if namespaces is None else sorted(namespaces)))
        got = answers.get(org, set())
        if got is None:
            raise HoldsUnreadable("ReadTimeout")
        return set(got)

    monkeypatch.setattr(legal_holds, "namespaces_with_active_holds", read)
    return reads


# ---- the retired-version purge ----


def _purgeable(held: bool) -> tuple[str, dict[str, Any]]:
    client = _Client()
    asyncio.run(
        store.purgeable_documents(
            client,  # type: ignore[arg-type]
            "o",
            "n",
            ["u1"],
            deleted_before=NOW,
            written_before=1,
            holds=held_params("o", ["n"], owners={}) if held else None,
        )
    )
    ((sql, params),) = client.calls
    return sql, params


def test_a_held_namespaces_purgeable_read_leaves_out_held_documents() -> None:
    sql, params = _purgeable(True)
    assert HELD_PREDICATE in sql and "loom.legal_holds" in sql and params["held_ns"] == ["n"]
    sql, params = _purgeable(False)
    assert "loom.legal_holds" not in sql and "held_ns" not in params


class _Batch(_Client):
    """The walk's one batch over two orgs, every address purgeable."""

    def __init__(self, keys: list[tuple[str, str, str, str, int]]) -> None:
        super().__init__()
        self.keys = keys

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        if "FROM loom.chunk_supersessions FINAL" in sql:
            names = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
            after = [k for k in self.keys if k > tuple(params["after"])]
            return [dict(zip(names, k, strict=True)) for k in after[: params["batch"]]]
        if "FROM loom.discussion_turns" in sql:
            return []
        if "FROM loom.documents FINAL" in sql:
            return [{"source_uri": u, "revision": 0, "deleted": False} for u in params["uris"]]
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.calls.append((sql, dict(params or {})))
        if "system.mutations" in sql:
            return {"n": 0}
        if "chunk_terms" in sql:
            return {"n": 0}
        return {"ids": list(range(len((params or {}).get("rows", []))))}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append((sql, dict(params or {})))
        if sql.startswith("DELETE FROM loom.chunk_supersessions"):
            gone = {(params["org"], params["namespace"], *r) for r in params["rows"]}
            self.keys = [k for k in self.keys if k not in gone]

    def purgeable_reads(self) -> list[tuple[str, str, bool]]:
        return [
            (p["org"], p["namespace"], HELD_PREDICATE in sql)
            for sql, p in self.calls
            if "FROM loom.documents FINAL" in sql
        ]


def _keys() -> list[tuple[str, str, str, str, int]]:
    return [
        ("a", "held", "m", "u1", 1),
        ("a", "open", "m", "u2", 1),
        ("b", "other", "m", "u3", 1),
    ]


def test_one_hold_read_per_org_and_the_filter_only_where_a_hold_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _held_reads(monkeypatch, {"a": {"held"}})
    table = _Batch(_keys())
    asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert reads == [("a", ["held", "open"]), ("b", ["other"])]
    assert table.purgeable_reads() == [
        ("a", "held", True),
        ("a", "open", False),
        ("b", "other", False),
    ]


def test_unread_holds_purge_nothing_of_that_org(monkeypatch: pytest.MonkeyPatch) -> None:
    _held_reads(monkeypatch, {"a": None})
    table = _Batch(_keys())
    ctx = pass_context.begin(worker.WORKER)
    try:
        result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert [p[:2] for p in table.purgeable_reads()] == [("b", "other")]
    assert [k[1] for k in table.keys] == ["held", "open"] and result.kept == 2
    assert ctx.count == 1


def test_a_failing_held_read_keeps_that_namespace_and_the_next_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _held_reads(monkeypatch, {"a": {"held"}})
    table = _Batch(_keys())
    real = table.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "loom.legal_holds" in sql:
            raise RuntimeError("legal hold target of an unknown kind")
        return await real(sql, params, **kw)

    table.query_all = query_all  # type: ignore[method-assign]
    ctx = pass_context.begin(worker.WORKER)
    try:
        asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert [k[1] for k in table.keys] == ["held"] and ctx.count == 1


# ---- old tombstones of what documents derive ----


def test_purge_page_names_held_documents_only_with_held_namespaces() -> None:
    client = _Client()
    table = "loom.document_parses"

    async def go() -> None:
        await purge_store.purge_page("o", table, None, ch=client)  # type: ignore[arg-type]
        holds = held_params("o", ["n"], owners={})
        await purge_store.purge_page("o", table, None, holds=holds, ch=client)  # type: ignore[arg-type]

    asyncio.run(go())
    (plain, _), (held, params) = client.calls
    assert HELD_PREDICATE not in plain and "loom.legal_holds" not in plain
    assert HELD_PREDICATE in held and params["held_ns"] == ["n"] and params["org"] == "o"


def test_unread_holds_skip_the_orgs_tombstones(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an org whose holds cannot be read loses a tombstone, or when the hold
    parameters are read again for each page rather than once for the org's walk."""
    reads = _held_reads(monkeypatch, {"a": None, "b": {"n"}})
    pages: list[tuple[str, str, Any]] = []
    bound: list[tuple[str, list[str]]] = []

    async def orgs(*, ch: Any = None) -> list[str]:
        return ["a", "b"]

    async def params(org: str, namespaces: Sequence[str]) -> dict[str, Any]:
        bound.append((org, list(namespaces)))
        return held_params(org, namespaces, owners={})

    async def page(org: str, table: str, after: Any, *, holds: Any = None, ch: Any = None):
        pages.append((org, table, holds))
        return None, 0

    class _Cursor:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def read(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(worker.documents, "document_orgs", orgs)
    monkeypatch.setattr(legal_holds, "held_params_of", params)
    monkeypatch.setattr(worker.document_purge, "purge_page", page)
    monkeypatch.setattr(worker, "Cursor", _Cursor)
    monkeypatch.setattr(worker, "_tombstone_turns", iter([0]))
    ctx = pass_context.begin(worker.WORKER)
    try:
        asyncio.run(worker.purge_document_tombstones(object(), until=float("inf")))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert reads == [("a", None), ("b", None)] and ctx.count == 1
    assert {p[0] for p in pages} == {"b"} and all(p[2]["held_ns"] == ["n"] for p in pages)
    assert len(pages) == len(purge_store.DOCUMENT_KEYS) and bound == [("b", ["n"])]


# ---- the original-blob sweep ----


def test_the_sweep_skips_a_held_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _held_reads(monkeypatch, {"a": {"held"}, "b": None})
    swept: list[tuple[str, str]] = []

    async def namespaces(after: Any, limit: int) -> list[tuple[str, str]]:
        return [("a", "held"), ("a", "open"), ("b", "x")] if after == ("", "") else []

    async def sweep(org: str, ns: str, min_age: int, *, after: str) -> int:
        swept.append((org, ns))
        return 0

    monkeypatch.setattr(blob_gc.blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc, "sweep_namespace", sweep)
    monkeypatch.setattr(blob_gc.settings, "document_s3_bucket", "")
    ctx = pass_context.begin("document_blob_gc")
    try:
        asyncio.run(blob_gc.run_pass())
    finally:
        pass_context.clear()
    assert swept == [("a", "open")] and ctx.count == 1
    assert reads == [("a", ["held", "open"]), ("b", ["x"])]


def _originals(
    monkeypatch: pytest.MonkeyPatch,
    orphans: dict[tuple[str, str], set[str]],
    *,
    at_read: Callable[[str, str], None] | None = None,
    at_delete: Callable[[str, str], None] | None = None,
) -> list[tuple[str, str, list[str]]]:
    """The sweep's store over `orphans`, each namespace's originals no live document
    names; answers the deletes it is sent. `at_read` runs when a namespace's candidates
    are asked for, `at_delete` once a delete is recorded."""
    deleted: list[tuple[str, str, list[str]]] = []

    async def namespaces(after: tuple[str, str], limit: int, **_: Any) -> list[tuple[str, str]]:
        return [k for k in sorted(orphans) if k > after][:limit]

    async def unreferenced(
        org: str, ns: str, min_age_s: int, limit: int, *, after: str = "", **_: Any
    ) -> blobs.Unreferenced:
        if at_read:
            at_read(org, ns)
        found = [s for s in sorted(orphans[(org, ns)]) if s > after][:limit]
        return blobs.Unreferenced(found, found[-1] if len(found) == limit else "")

    async def delete(
        org: str, ns: str, shas: list[str], *, min_age_s: int = 0, **_: Any
    ) -> blobs.Deleted:
        deleted.append((org, ns, list(shas)))
        orphans[(org, ns)] -= set(shas)
        if at_delete:
            at_delete(org, ns)
        return blobs.Deleted(len(shas))

    monkeypatch.setattr(blob_gc.blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc.blobs, "unreferenced", unreferenced)
    monkeypatch.setattr(blob_gc.blobs, "delete", delete)
    return deleted


def test_the_sweep_reads_a_namespace_s_holds_next_to_each_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace's originals are deleted on the read of the walk's page
    alone: a hold of `later` that is active once the delete in `first` ran keeps the
    original of `later`."""
    answers: dict[str, Any] = {}
    reads = _held_reads(monkeypatch, answers)

    def hold_later(org: str, ns: str) -> None:
        if ns == "first":
            answers[org] = {"later"}

    orphans = {("org-a", "first"): {"1"}, ("org-a", "later"): {"2"}}
    deleted = _originals(monkeypatch, orphans, at_delete=hold_later)
    assert asyncio.run(blob_gc._sweep_namespaces(3600)) == (1, 1)
    assert deleted == [("org-a", "first", ["1"])]
    # The page's read, then one next to the delete of each namespace.
    assert reads == [("org-a", ["first", "later"]), ("org-a", ["first"]), ("org-a", ["later"])]


@pytest.mark.parametrize(
    ("pg_on", "positions"), [(True, ["1"]), (False, [])], ids=["postgres", "clickhouse"]
)
def test_a_namespace_with_a_hold_at_a_delete_stops_there_and_keeps_its_position(
    monkeypatch: pytest.MonkeyPatch, pg_on: bool, positions: list[str]
) -> None:
    """Fails when a batch is deleted after a read that finds its namespace held, when the
    walk of the namespace reads on, or when, under Postgres, the namespace's position
    moves past a batch that was not deleted. What the batch before deleted stays counted;
    under ClickHouse the walk writes no position."""
    monkeypatch.setattr(pg, "enabled", lambda: pg_on)
    monkeypatch.setattr(blob_gc, "_BATCH", 1)
    answers: dict[str, Any] = {}
    reads = _held_reads(monkeypatch, answers)
    written: list[str] = []

    async def nothing(*_: Any) -> set[str]:
        return set()

    async def put(org: str, consumer: str, ns: str, scope: str, row: Any) -> None:
        assert (org, consumer, ns, scope) == ("org-a", blob_gc.SWEEP_POSITIONS, "team", "")
        written.append(row.value)

    monkeypatch.setattr(blobs, "owed_originals", nothing)
    monkeypatch.setattr(blobs, "uploads_holding", nothing)
    monkeypatch.setattr(blob_gc.pg_cursors, "put", put)
    orphans = {("org-a", "team"): {"1", "2", "3"}}
    deleted = _originals(
        monkeypatch, orphans, at_delete=lambda org, ns: answers.update({org: {ns}})
    )
    assert asyncio.run(blob_gc.sweep_namespace("org-a", "team", 3600)) == 1
    assert deleted == [("org-a", "team", ["1"])] and orphans[("org-a", "team")] == {"2", "3"}
    assert reads == [("org-a", ["team"]), ("org-a", ["team"])]
    assert written == positions


def test_holds_unread_at_a_delete_keep_the_namespace_and_the_walk_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose holds cannot be read next to its delete loses an
    original, when the pass notes no failure for it, or when the namespaces after it are
    not swept."""
    answers: dict[str, Any] = {}
    _held_reads(monkeypatch, answers)

    def unreadable(org: str, ns: str) -> None:
        if org == "org-a":
            answers[org] = None

    orphans = {("org-a", "team"): {"1"}, ("org-b", "team"): {"2"}}
    deleted = _originals(monkeypatch, orphans, at_read=unreadable)
    ctx = pass_context.begin("document_blob_gc")
    try:
        assert asyncio.run(blob_gc._sweep_namespaces(3600)) == (1, 1)
    finally:
        pass_context.clear()
    assert deleted == [("org-b", "team", ["2"])]
    noted = ctx.first()
    assert ctx.count == 1 and noted is not None and noted[0] == "legal holds"


def test_a_namespace_with_nothing_to_delete_reads_no_hold_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the walk reads a namespace's holds where it deletes nothing: before each
    namespace's sweep, or for a batch with no candidate."""
    reads = _held_reads(monkeypatch, {})
    orphans: dict[tuple[str, str], set[str]] = {
        ("org-a", "a"): set(),
        ("org-a", "b"): set(),
        ("org-a", "c"): {"3"},
    }
    deleted = _originals(monkeypatch, orphans)
    assert asyncio.run(blob_gc._sweep_namespaces(3600)) == (1, 1)
    assert deleted == [("org-a", "c", ["3"])]
    assert reads == [("org-a", ["a", "b", "c"]), ("org-a", ["c"])]


def test_a_page_whose_candidates_an_upload_holds_reads_no_hold_of_its_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the walk reads a namespace's holds for a page with no candidate left to
    delete: an unexpired upload holds the page's one original."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    reads = _held_reads(monkeypatch, {})
    written: list[str] = []

    async def nothing(*_: Any) -> set[str]:
        return set()

    async def holding(org: str, ns: str, shas: list[str]) -> set[str]:
        return set(shas)

    async def put(org: str, consumer: str, ns: str, scope: str, row: Any) -> None:
        written.append(row.value)

    monkeypatch.setattr(blobs, "owed_originals", nothing)
    monkeypatch.setattr(blobs, "uploads_holding", holding)
    monkeypatch.setattr(blob_gc.pg_cursors, "put", put)
    orphans = {("org-a", "a"): {"1"}}
    deleted = _originals(monkeypatch, orphans)
    assert asyncio.run(blob_gc.sweep_namespace("org-a", "a", 3600)) == 0
    assert deleted == [] and orphans[("org-a", "a")] == {"1"}
    assert reads == [] and written == []
