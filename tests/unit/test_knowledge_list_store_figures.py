"""`knowledge.list` reads a page of the namespaces' documents by their names, with no key
to find: the page by time (`documents.list_with_chunk_counts`, which a stale list reads
with its open marks' term), a folder's entries (`documents.directory_entries`), a stale
list's repositories (`document_parses.repos_of_namespaces`) and its stale_since page
(`document_marks.stale_page`). Each applies the label condition after the merge, and no
label column is in a sort key, so the rows and bytes it reads grow with a document the
caller is not served: another label set's document in the derived shadow, or one of the
namespace carrying a removal the caller does not hold. Those figures reach the caller in
the `ch` part of `Server-Timing` and in the request's ledger row. So each decides the
request's store figures by the scope it renders and the org before its statement
(`request_work.decided_scope`), whatever it finds. Under the plain filter the org decides:
once parts merge, a namespace's last granule can hold its shadow's first rows, and an org
with no label set and no removal entry keeps its figures. A `mine` list and a list of
deleted documents decide before their first read as well (`stewardship.attention`,
`documents.judged_scope`).

A defect these fail on: a list whose answer, statements, `Server-Timing` or ledger row
tell a namespace whose one document is hidden from one that holds no document; a list
statement sent before the figures are decided; and a list under the plain filter that
holds its figures back in an org with no labelled row, or keeps them in one that may hold
one.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    deleted_documents,
    document_reads,
    list_directory,
    source_access,
)
from server.knowledge.store import documents
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
REQUESTED_ID = "00000000-0000-0000-0000-0000000000a1"
NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry the removal `other` the reader does not hold, no shadow's set but the
# version of another document its open publication request lets in, and none of these.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
REQUESTS_ONE = LabelScope(
    targets=(NS,),
    requested={SHADOW: (label_scope.RequestedRow(REQUESTED_ID, 3, "b" * 64, NS),)},
    org=ORG,
)
PLAIN = LabelScope(targets=(NS,))
HIDING = {
    "reads a set": READS_A_SET,
    "leaves removed rows out": LEAVES_REMOVED_OUT,
    "requests a version": REQUESTS_ONE,
}

# A stored document: its namespace, label set and removal entries.
Row = tuple[str, int, tuple[str, ...]]

# The document each scope leaves out.
HIDDEN: dict[str, Row] = {
    "reads a set": (SHADOW, 2, ()),
    "leaves removed rows out": (NS, 0, ("other",)),
    "requests a version": (SHADOW, 2, ()),
}

# Each list, by the fields it sends beside `namespace`.
LISTS: dict[str, dict[str, Any]] = {
    "by time": {},
    "stale": {"stale": True},
    "stale since": {"stale": True, "order": "stale_since"},
    "folder": {"delimiter": "/"},
    "mine": {"mine": True},
    "deleted": {"deleted_only": True},
}


def _bound(value: Any) -> Iterator[str]:
    """Every text a statement parameter binds, inside lists and tuples too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | tuple | set | frozenset):
        for v in value:
            yield from _bound(v)


class WorldCH:
    """A ClickHouse client over `rows`, which reads as a scan by the namespace names does:
    each statement reads every row whose namespace it binds, whatever the label condition
    then keeps, and answers no row. A statement reads 4 kB a row it takes and 4 kB more,
    folded into the request as the client folds a statement's summary. Each statement, its
    parameters and whether the request held its figures back when it was sent are kept."""

    def __init__(self, rows: list[Row]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, dict[str, Any], bool]] = []

    def _read(self, sql: str, params: dict[str, Any] | None) -> None:
        self.sent.append((sql, dict(params or {}), request_work.store_parts_withheld()))
        names = {t for v in (params or {}).values() for t in _bound(v)}
        n = sum(1 for ns, _set, _removed in self.rows if ns in names)
        request_work.note_ch_summary(
            {"read_rows": n + 1, "read_bytes": 4096 * (n + 1), "elapsed_ns": 1_000_000}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._read(sql, params)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._read(sql, params)
        return None


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, over a namespace with no mirrored source and no
    withheld copy, at a fixed time."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    async def withheld(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def prepare(org: str, namespaces: list[str]) -> source_access.ReadPlan:
        return source_access.ReadPlan(org)

    for module in (document_reads, list_directory, deleted_documents):
        monkeypatch.setattr(module, "readable_namespaces", named)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(deleted_documents, "utc_now", lambda: NOW)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@dataclasses.dataclass(frozen=True)
class Listed:
    """What a list answered and reported, and whether each statement it sent was sent
    with the request's figures already held back."""

    answer: dict[str, Any]
    statements: list[tuple[str, dict[str, Any]]]
    timing: str
    ledger: dict[str, str]
    held: list[bool]


async def _listed(shape: str, rows: list[Row], monkeypatch: pytest.MonkeyPatch) -> Listed:
    """A `shape` list of NS over `rows`, as an HTTP request runs it."""
    clear_all()
    world = WorldCH(rows)
    monkeypatch.setattr(ch_mod, "_ch", world)
    with _request() as work:
        out = await document_reads.handle_knowledge_list(
            KnowledgeListInput(org=ORG, namespace=NS, **LISTS[shape])
        )
        timing = server_timing_header(1, narrowed=False)
    return Listed(
        out.model_dump(),
        [(sql, params) for sql, params, _held in world.sent],
        timing,
        request_work_columns(work),
        [held for _sql, _params, held in world.sent],
    )


@pytest.mark.parametrize("shape", sorted(LISTS))
@pytest.mark.parametrize("scope", sorted(HIDING))
async def test_a_hidden_document_answers_and_reports_as_no_document(
    shape: str,
    scope: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose one document the scope hides answers as one that holds no
    document: the same answer, the same statements and the same figures, none of which
    reach the caller, before this replica's org check has seen a label. Every statement
    is sent with the figures already held back."""
    scope_of(HIDING[scope])
    org_labels(False)
    empty = await _listed(shape, [], monkeypatch)
    hidden = await _listed(shape, [HIDDEN[scope]], monkeypatch)
    assert (hidden.answer, hidden.statements) == (empty.answer, empty.statements)
    assert (hidden.timing, hidden.ledger) == (empty.timing, empty.ledger)
    assert hidden.timing == "app;dur=1"
    assert "out_ch_statements" not in hidden.ledger, hidden.ledger
    assert hidden.held and all(hidden.held), hidden.held


@pytest.mark.parametrize("shape", sorted(LISTS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_list_under_the_plain_filter_decides_by_the_org_check(
    shape: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the plain filter the list's statement names the target alone, whose last
    granule can hold its shadow's first rows once parts merge: in an org that may hold a
    labelled row the figures are held back before the first statement, and in one that
    holds none they are kept."""
    scope_of(PLAIN)
    org_labels(possible)
    listed = await _listed(shape, [], monkeypatch)
    if possible:
        assert listed.timing == "app;dur=1"
        assert "out_ch_statements" not in listed.ledger, listed.ledger
        assert listed.held and all(listed.held), listed.held
    else:
        assert "ch;dur=" in listed.timing, listed.timing
        assert int(listed.ledger["out_ch_statements"]) > 0, listed.ledger
        assert not any(listed.held), listed.held


class _Statements:
    """A client that keeps each statement and its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []


def _documents(*rows: tuple[str, str, int, tuple[str, ...]]) -> str:
    """Documents of `(namespace, address, label set, removal entries)` in one part, so in
    one granule."""
    values = ", ".join(
        f"('{ORG}', '{ns}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label}, {list(removed)},"
        " toDateTime('2026-05-17 12:00:00', 'UTC'))"
        for ns, uri, label, removed in rows
    )
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        f" content_sha256, label_set_id, reach_removed, ingested_at) VALUES {values}"
    )


# A list read of NS, given the client it reads through.
PAGE_READS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "list_with_chunk_counts": lambda ch: documents.list_with_chunk_counts(ORG, [NS], ch=ch),
    "directory_entries": lambda ch: documents.directory_entries(
        ORG, [NS], prefix="", limit=51, ch=ch
    ),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("read", sorted(PAGE_READS))
@pytest.mark.parametrize("scope", ["reads a set", "leaves removed rows out"])
async def test_a_hidden_document_grows_the_rows_a_list_statement_reads(
    read: str, scope: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """Why the figures are held back: the list's statement, run on clickhouse-local over
    the production table, answers alike with and without a document the scope hides in
    the granule of the documents it serves, and reads one more row with it there. No skip
    index can leave that granule out: it holds a row the list serves."""
    scope_of(HIDING[scope])
    recorded = _Statements()
    await PAGE_READS[read](recorded)
    (sql, params), *_ = recorded.calls
    ns, label, removed = HIDDEN[scope]
    served = [(NS, "a.md", 0, ()), (SHADOW, "b.md", 1, ())]
    worlds = {
        "alone": [_documents(*served)],
        "beside a hidden document": [_documents(*served, (ns, "c.md", label, removed))],
    }
    found = {}
    for case, rows in worlds.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("documents"), *rows]
            found[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = found["alone"], found["beside a hidden document"]
    assert alone == beside != []
    assert n_beside > n_alone, found
