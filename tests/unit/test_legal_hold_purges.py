"""The purges a legal hold keeps from a held document: the retired-version purge, the
purge of old tombstones of what documents derive, and the original-blob sweep. Each
reads which namespaces hold anything once per batch and org; holds that cannot be read
keep everything of their org. The retired-version purge reads a held namespace's holds
by address beside its deletes, the old-tombstone purge adds the hold filter to its page
only where a namespace holds one, and the sweep reads a namespace's holds again next to
each delete of its originals."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, held_params
from server.knowledge.store import blobs, pg_documents
from server.knowledge.store import document_purge as purge_store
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


def _by_address(
    monkeypatch: pytest.MonkeyPatch, covered: dict[str, Any]
) -> list[tuple[str, str, list[str]]]:
    """`held_documents`, answering per namespace the addresses of `covered` among those
    asked, or raising for None; the reads it was sent."""
    reads: list[tuple[str, str, list[str]]] = []

    async def read(org: str, namespace: str, uris: Sequence[str]) -> dict[str, tuple[int, ...]]:
        reads.append((org, namespace, sorted(uris)))
        got = covered.get(namespace, set())
        if got is None:
            raise HoldsUnreadable("ReadTimeout")
        return {u: (1,) for u in uris if u in got}

    monkeypatch.setattr(legal_holds, "held_documents", read)
    return reads


# ---- the retired-version purge ----


class _Batch(_Client):
    """The walk's one batch of `keys`, every address purgeable but those of `left_out`,
    which the read of what may go does not answer."""

    def __init__(
        self, keys: list[tuple[str, str, str, str, int]], *, left_out: Sequence[str] = ()
    ) -> None:
        super().__init__()
        self.keys = keys
        self.left_out = frozenset(left_out)
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        if "FROM loom.chunk_supersessions FINAL" in sql:
            names = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
            after = [k for k in self.keys if k > tuple(params["after"])]
            return [dict(zip(names, k, strict=True)) for k in after[: params["batch"]]]
        if "FROM loom.discussion_turns" in sql:
            return []
        if "FROM loom.documents FINAL" in sql:
            may_go = [u for u in params["uris"] if u not in self.left_out]
            return [{"source_uri": u, "revision": 0, "deleted": False} for u in may_go]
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
        self.executed.append((sql, dict(params or {})))
        if sql.startswith("DELETE FROM loom.chunk_supersessions"):
            gone = {(params["org"], params["namespace"], *r) for r in params["rows"]}
            self.keys = [k for k in self.keys if k not in gone]

    def purgeable_reads(self) -> list[tuple[str, str]]:
        return [
            (p["org"], p["namespace"])
            for sql, p in self.calls
            if "FROM loom.documents FINAL" in sql
        ]


def _keys() -> list[tuple[str, str, str, str, int]]:
    return [
        ("a", "held", "m", "u1", 1),
        ("a", "open", "m", "u2", 1),
        ("b", "other", "m", "u3", 1),
    ]


def test_a_held_namespace_reads_its_holds_by_address_and_the_statement_names_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with an active hold deletes without the read by address of
    its purgeable addresses, when a namespace without one asks it, or when a statement
    of the pass names the hold table or binds a hold parameter."""
    reads = _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {})
    table = _Batch(_keys())
    asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert reads == [("a", ["held", "open"]), ("b", ["other"])]
    assert by_address == [("a", "held", ["u1"])]
    assert table.purgeable_reads() == [("a", "held"), ("a", "open"), ("b", "other")]
    assert not any("loom.legal_holds" in sql or "held_ns" in p for sql, p in table.calls)
    assert table.keys == []


def test_a_held_namespace_keeps_every_version_of_an_address_a_hold_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an address the read by address answers as covered loses a chunk, a
    copy, a turn map or a retirement row, or when its version is not counted as kept."""
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {"held": {"u1"}})
    table = _Batch(_keys())
    result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert by_address == [("a", "held", ["u1"])]
    assert table.keys == [("a", "held", "m", "u1", 1)]
    assert not any(p.get("namespace") == "held" for _, p in table.executed)
    turn_reads = [p for sql, p in table.calls if "FROM loom.discussion_turns" in sql]
    assert turn_reads and not any("held" in p.values() for p in turn_reads)
    assert (result.purged, result.kept) == (2, 1)


def test_a_held_namespace_asks_the_read_by_address_for_what_may_go_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with an active hold asks the read by address for an address
    the read of what may go did not answer, or deletes a version of such an address."""
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {})
    table = _Batch([("a", "held", "m", "u1", 1), ("a", "held", "m", "u2", 1)], left_out=["u2"])
    result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert by_address == [("a", "held", ["u1"])]
    assert table.keys == [("a", "held", "m", "u2", 1)]
    assert not any("u2" in row for _, p in table.executed for row in p.get("rows", ()))
    assert (result.purged, result.kept) == (1, 1)


def test_a_held_namespace_where_nothing_may_go_asks_no_read_by_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with an active hold whose read of what may go answers no
    address asks the read by address or sends a delete, or when its versions are not
    counted as kept."""
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {})
    keys = [("a", "held", "m", "u1", 1), ("a", "held", "m", "u2", 1)]
    table = _Batch(list(keys), left_out=["u1", "u2"])
    result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert by_address == [] and table.executed == []
    assert table.keys == keys and (result.purged, result.kept) == (0, 2)


def test_a_held_namespace_asks_one_read_by_address_over_all_slices_of_what_may_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with an active hold whose addresses go to the read of what
    may go in two slices asks the read by address for each slice or for one of them, when
    the address of the first slice a hold covers loses its version, or when the address
    no hold covers keeps its own."""
    # Each address is wider than half of one bound parameter, so each is a slice alone.
    first, second = (f"doc://made-up/{letter * 40_000}" for letter in "ab")
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {"held": {first}})
    table = _Batch([("a", "held", "m", first, 1), ("a", "held", "m", second, 1)])
    result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert table.purgeable_reads() == [("a", "held"), ("a", "held")]
    assert by_address == [("a", "held", [first, second])]
    assert table.keys == [("a", "held", "m", first, 1)]
    assert not any(first in row for _, p in table.executed for row in p.get("rows", ()))
    assert (result.purged, result.kept) == (1, 1)


def test_unread_holds_purge_nothing_of_that_org(monkeypatch: pytest.MonkeyPatch) -> None:
    _held_reads(monkeypatch, {"a": None})
    table = _Batch(_keys())
    ctx = pass_context.begin(worker.WORKER)
    try:
        result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert table.purgeable_reads() == [("b", "other")]
    assert [k[1] for k in table.keys] == ["held", "open"] and result.kept == 2
    assert ctx.count == 1


def test_holds_unread_beside_a_held_namespace_keep_its_versions_and_the_next_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose read by address cannot answer loses a version, when
    the pass notes no failure under the legal holds for it, or when the namespaces after
    it are not purged."""
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {"held": None})
    table = _Batch(_keys())
    ctx = pass_context.begin(worker.WORKER)
    try:
        result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert by_address == [("a", "held", ["u1"])]
    assert table.keys == [("a", "held", "m", "u1", 1)]
    assert not any(p.get("namespace") == "held" for _, p in table.executed)
    assert (result.purged, result.kept) == (2, 1)
    noted = ctx.first()
    assert ctx.count == 1 and noted is not None and noted[0] == "legal holds"


ONE, TWO = "doc://made-up/one", "doc://made-up/two"


@pytest.mark.parametrize("head", ["stored", "committed"])
def test_a_source_hold_covers_an_address_by_either_head(
    monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    """Fails when a hold on a source keeps no version of an address whose head carries
    the source's tag: the head ClickHouse stores (`stored`), or under the Postgres
    authority the head committed in Postgres while the stored head carries another
    source's (`committed`); or when an address under another source by each head read
    stays."""
    _held_reads(monkeypatch, {"org-a": {"a"}})
    heads_read: list[tuple[str, str, list[str]]] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        return HeldSet({"plans": (1,)}, {})

    async def source_tags_of(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        first = "plans" if head == "stored" else "other"
        return {ONE: (frozenset({first}), ""), TWO: (frozenset({"other"}), "")}

    async def heads(org: str, namespace: str, uris: Sequence[str], **_: Any) -> Any:
        heads_read.append((org, namespace, sorted(uris)))
        row = {"source_uri": ONE, "version": 2, "tags": ["source:plans"]}
        other = {"source_uri": TWO, "version": 2, "tags": ["source:other"]}
        return {ONE: pg_documents.Head(row, True), TWO: pg_documents.Head(other, True)}

    monkeypatch.setattr(pg, "enabled", lambda: head == "committed")
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    monkeypatch.setattr(pg_documents, "heads", heads)
    table = _Batch([("org-a", "a", "m", ONE, 1), ("org-a", "a", "m", TWO, 1)])
    result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert table.keys == [("org-a", "a", "m", ONE, 1)]
    assert (result.purged, result.kept) == (1, 1)
    assert heads_read == ([("org-a", "a", [ONE, TWO])] if head == "committed" else [])


def test_a_failed_read_of_what_may_go_raises_before_any_delete_in_a_held_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with an active hold answers a failed read of the documents
    that may go as holds that cannot be read, or sends a delete or the read by address
    after it."""
    _held_reads(monkeypatch, {"a": {"held"}})
    by_address = _by_address(monkeypatch, {})
    table = _Batch([("a", "held", "m", "u1", 1)])
    real = table.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "FROM loom.documents FINAL" in sql:
            raise RuntimeError("the read of what may go failed")
        return await real(sql, params, **kw)

    table.query_all = query_all  # type: ignore[method-assign]
    ctx = pass_context.begin(worker.WORKER)
    try:
        with pytest.raises(RuntimeError, match="the read of what may go failed"):
            asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert table.executed == [] and by_address == [] and ctx.count == 0
    assert table.keys == [("a", "held", "m", "u1", 1)]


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
