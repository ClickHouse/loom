"""The `stale_section` kind of `namespace.worklist` counts and lists the open marks that
alarm under the namespace's own name (`document_marks.open_count`, `open_oldest`). A mark
holds no label column, so each statement keeps a mark only where the caller's label
condition admits its document, as a stale list keeps one (`_served_open_set`), over the
target's own rows: its entries are addressed in the namespace. Both statements read the
open rows and documents of the name in the granules they take, a hidden document's too,
so the request's store figures are decided by the scope and the org before them
(`request_work.decided_scope`).

The statements run on clickhouse-local against the production tables, and the client
folds the rows and bytes each read into the request.

A defect these fail on: a worklist whose count, entries, `Server-Timing` or ledger row
tell a namespace that holds a document hidden from the caller, with an open mark, from
one that holds none: a document under the namespace's name carrying a removal the caller
does not hold, one carrying any removal where the removals could not be read, or another
label set's document in the derived shadow.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.knowledge.app import copy_freshness
from server.knowledge.app import worklist as knowledge_worklist
from server.memory.domain.worklist import Caller
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run, summarized

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
VIEWER = Caller("viewer", "human:dana")

# A stored document: its namespace, address, label set and removal entries.
Doc = tuple[str, str, int, tuple[str, ...]]

# The document every scope serves: it holds the one entry both worlds list.
SERVED: Doc = (NS, "a.md", 0, ())

# The scopes a reader of NS may hold, each with the document it hides: a removal of NS the
# reader does not hold, removals that could not be read, and the shadow's label set 1
# beside a document of set 2.
HIDING: dict[str, tuple[LabelScope, Doc]] = {
    "leaves removed rows out": (
        LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG),
        (NS, "d.md", 0, ("other",)),
    ),
    "removals unread": (
        LabelScope(targets=(NS,), summary_unread=True, org=ORG),
        (NS, "d.md", 0, ("other",)),
    ),
    "reads a set": (
        LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG),
        (SHADOW, "c.md", 2, ()),
    ),
}

TABLES = ("documents", "document_parses", "document_open_marks", "document_marks")


def _documents(docs: Sequence[Doc]) -> list[str]:
    """`docs` in one part of each table, so in one granule: each document, an open mark
    that alarms and the mark's episode, which carries the document's label."""
    rows = [
        f"('{ORG}', '{ns}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label}, {list(removed)},"
        " toDateTime('2026-05-17 12:00:00', 'UTC'))"
        for ns, uri, label, removed in docs
    ]
    marks = [
        f"('{ORG}', '{ns}', '{uri}', 's', 'code', '00000000-0000-4000-8000-0000000000{n:02d}',"
        " ['Guide', 's'], ['r1'], 'changed', 0, 0, toDateTime64('2026-03-01 09:00:00', 3),"
        f" toDateTime64('2026-03-0{n} 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3), 1)"
        for n, (ns, uri, _l, _r) in enumerate(docs, start=1)
    ]
    episodes = [
        f"('{ORG}', '{ns}', '{uri}', 's', 'code', '00000000-0000-4000-8000-0000000000{n:02d}',"
        " 1, 'changed', toDateTime64('2026-03-01 09:00:00', 3),"
        f" toDateTime64('2026-03-01 09:00:00', 3), 1, {label}, 0)"
        for n, (ns, uri, label, _r) in enumerate(docs, start=1)
    ]
    return [
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES " + ", ".join(rows),
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES " + ", ".join(marks),
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, open, worst_state, opened_at, changed_at, version, label_set_id, withheld)"
        " VALUES " + ", ".join(episodes),
    ]


class WorldCH:
    """A ClickHouse client over a clickhouse-local database kept under `path`: each
    statement answers the rows its condition admits, and its rows and bytes read are
    folded into the request as the client folds a statement's summary. Whether the
    request held its figures back when each statement was sent is kept."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        rows, summary = summarized([], sql, params, path=self.path)
        request_work.note_ch_summary({**summary, "elapsed_ns": 1_000_000})
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


@pytest.fixture
def world() -> Iterator[Callable[[Sequence[Doc]], Path]]:
    """A database of the tables the kind reads, holding the documents given, each made
    apart."""
    with tempfile.TemporaryDirectory(prefix="loom-worklist-world-") as root:
        made = 0

        def make(docs: Sequence[Doc]) -> Path:
            nonlocal made
            made += 1
            path = Path(root) / str(made)
            run([*(ddl(t) for t in TABLES), *_documents(docs)], "SELECT 1", path=path)
            return path

        yield make


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, over a namespace with no withheld copy, where this
    replica's org check has seen no label."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def withheld(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def labels_possible(org: str) -> bool:
        return False

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@dataclasses.dataclass(frozen=True)
class Listed:
    """What the kind answered, what the request reported, and whether each statement was
    sent with the request's figures already held back."""

    answer: tuple[int, bool, list[Any]]
    timing: str
    ledger: dict[str, str]
    held: list[bool]


async def _listed(path: Path, limit: int, monkeypatch: pytest.MonkeyPatch) -> Listed:
    """The kind's answer for NS over the database under `path`, as an HTTP request reads
    it."""
    clear_all()
    client = WorldCH(path)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        answer = await knowledge_worklist.stale_sections(ORG, NS, limit, VIEWER)
        timing = server_timing_header(1, narrowed=False)
    return Listed(answer, timing, request_work_columns(work), client.held)


@pytest.mark.parametrize("limit", [10, 0], ids=["listed", "count only"])
@pytest.mark.parametrize("scope", sorted(HIDING))
async def test_a_hidden_marked_document_answers_and_reports_as_no_document(
    scope: str,
    limit: int,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace that holds, beside a served document with a mark that alarms, a
    document the scope hides with a mark of its own answers as the namespace without it: the
    same count and entries, and the same `Server-Timing` and ledger row, which carry no
    store figures, before this replica's org check has seen a label. Every statement is
    sent with the figures already held back."""
    found, hidden_doc = HIDING[scope]
    scope_of(found)
    none = await _listed(world([SERVED]), limit, monkeypatch)
    hidden = await _listed(world([SERVED, hidden_doc]), limit, monkeypatch)
    assert hidden.answer == none.answer
    assert hidden.answer[:2] == (1, False)
    assert [e.target_key for e in hidden.answer[2]] == (["a.md"] if limit else [])
    assert (hidden.timing, hidden.ledger) == (none.timing, none.ledger)
    assert hidden.timing == "app;dur=1"
    assert "out_ch_statements" not in hidden.ledger, hidden.ledger
    assert hidden.held and all(hidden.held), hidden.held


async def test_a_plain_reader_is_listed_a_document_that_carries_a_removal(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader who holds the removal reads the document, so its mark is counted and
    listed, the oldest first; in an org this replica has seen no label in, the plain
    filter keeps the request's figures."""
    scope_of(LabelScope(targets=(NS,)))
    listed = await _listed(world([SERVED, (NS, "d.md", 0, ("other",))]), 10, monkeypatch)
    assert listed.answer[:2] == (2, False)
    assert [e.target_key for e in listed.answer[2]] == ["a.md", "d.md"]
    assert "ch;dur=" in listed.timing, listed.timing
