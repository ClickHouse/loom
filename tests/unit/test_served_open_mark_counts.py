"""Two reads count a namespace's open marks for a caller: the `stale_section` kind of
`namespace.worklist`, which counts and lists the marks that alarm
(`document_marks.open_count`, `open_oldest`), and the `open_marks` of a
`namespace.list_mine` row asked with `include_review_counts`
(`document_marks.namespace_open_counts`). A mark holds no label column, so each statement
keeps a mark only where the caller's label condition admits its document, as a stale list
keeps one (`_served_open_set`), over the namespace's own rows: a worklist entry is
addressed in the namespace, and a row's drafts are counted under its own name. Each
statement reads the open rows and documents of the name in the granules it takes, a
hidden document's too, so the request's store figures are decided by the scope and the
org before it (`request_work.decided_scope`). Label state that cannot be read fails the
read, which each answers as it answers any failed read.

The statements run on clickhouse-local against the production tables, and the client
folds the rows and bytes each read into the request.

A defect these fail on: a count, a worklist entry, a `Server-Timing` or a ledger row that
tells a namespace holding a document hidden from the caller, with an open mark, from one
that holds none: a document under the namespace's name carrying a removal the caller does
not hold, one carrying, while the removals are unread, an entry whose holder the caller
does not hold, or another label set's document in the derived shadow. Also: a row's
`open_marks` that counts a withheld document's mark, which its drafts count leaves out,
or a count over more names than one form field that drops a piece.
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
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.api.models import _MineEntry
from server.identity.app import namespace_membership
from server.knowledge.app import copy_freshness
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.domain.assigned_source import COPY_ADDRESSES
from server.knowledge.store import document_marks
from server.memory.domain.worklist import Caller
from server.observability import degradations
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

TABLES = (
    "documents",
    "document_parses",
    "document_open_marks",
    "document_marks",
    "document_drafts",
)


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
    """A database of the tables the two reads read, holding the documents given, each
    made apart."""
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
    replica's org check has seen no label, for a caller with no token, whose grant rows
    decide where it publishes."""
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
    """What a read answered, with what it noted in `degraded`, what the request reported,
    and whether each statement was sent with the request's figures already held back."""

    answer: Any
    degraded: list[str]
    timing: str
    ledger: dict[str, str]
    held: list[bool]


async def _answered(read: Callable[[], Any], path: Path, monkeypatch: pytest.MonkeyPatch) -> Listed:
    """What `read` answers over the database under `path`, as an HTTP request reads it."""
    clear_all()
    client = WorldCH(path)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work, degradations.scoped():
        answer = await read()
        timing = server_timing_header(1, narrowed=False)
        degraded = degradations.current()
    return Listed(answer, degraded, timing, request_work_columns(work), client.held)


async def _listed(path: Path, limit: int, monkeypatch: pytest.MonkeyPatch) -> Listed:
    """The worklist kind's answer for NS, `limit` entries at most."""
    return await _answered(
        lambda: knowledge_worklist.stale_sections(ORG, NS, limit, VIEWER), path, monkeypatch
    )


async def _review_counts(path: Path, monkeypatch: pytest.MonkeyPatch) -> Listed:
    """The review counts `namespace.list_mine` sets on a row of NS its caller writes:
    `open_document_drafts` and `open_marks`."""

    async def read() -> tuple[int | None, int | None]:
        row = _MineEntry(namespace=NS, role="writer")
        await namespace_membership._say_review_counts(ORG, [row])
        return row.open_document_drafts, row.open_marks

    return await _answered(read, path, monkeypatch)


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


@pytest.mark.document_drafts
@pytest.mark.parametrize("scope", sorted(HIDING))
async def test_a_list_mine_rows_open_marks_count_a_hidden_document_as_none(
    scope: str,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of `namespace.list_mine` asked with `include_review_counts` counts the open
    marks of the documents the caller is served under the namespace's own name, as its
    drafts are counted: a namespace that holds a document the scope hides, with its mark,
    answers the same `open_marks`, `Server-Timing` and ledger row as the namespace without
    it, and neither carries store figures."""
    found, hidden_doc = HIDING[scope]
    scope_of(found)
    none = await _review_counts(world([SERVED]), monkeypatch)
    hidden = await _review_counts(world([SERVED, hidden_doc]), monkeypatch)
    assert (hidden.answer, hidden.degraded) == (none.answer, none.degraded)
    assert hidden.answer == (0, 1)
    assert (hidden.timing, hidden.ledger) == (none.timing, none.ledger)
    assert hidden.timing == "app;dur=1"
    assert "out_ch_statements" not in hidden.ledger, hidden.ledger


@pytest.mark.document_drafts
async def test_a_list_mine_row_whose_label_state_is_unread_carries_no_count(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the label state cannot be read, no count of the row can be told from its
    hidden rows: the row carries neither count, as after any failed count read, and
    `degraded` names `review_counts_unread`."""
    scope_of(LabelScope(targets=(NS,)))

    async def unread(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable()

    monkeypatch.setattr(label_scope, "_loader", unread)
    answered = await _review_counts(world([SERVED]), monkeypatch)
    assert answered.answer == (None, None)
    assert any("review_counts_unread" in str(note) for note in answered.degraded)


@pytest.mark.document_drafts
async def test_a_readable_shadow_documents_mark_is_counted_by_neither_read(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both reads count the marks under the namespace's own name alone: a document of the
    shadow's label set 1, which the scope reads, takes no place of the worklist's count or
    entries, nor of a row's `open_marks` or the store's counts, which name no shadow."""
    scope_of(HIDING["reads a set"][0])
    path = world([SERVED, (SHADOW, "r.md", 1, ())])
    listed = await _listed(path, 10, monkeypatch)
    assert listed.answer[:2] == (1, False)
    assert [e.target_key for e in listed.answer[2]] == ["a.md"]
    counted = await _answered(
        lambda: document_marks.namespace_open_counts(ORG, [NS]), path, monkeypatch
    )
    assert counted.answer == {NS: 1}
    row = await _review_counts(path, monkeypatch)
    assert row.answer == (0, 1)


async def test_names_past_one_form_field_are_counted_a_piece_at_a_time_and_merged(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`namespace_open_counts` over more names than one form field carries loads the
    scope of each piece and sends one statement for it, and merges their counts: each
    namespace counts the marks its piece's scope serves."""
    last = "zeta"
    names = [NS, *(f"u{i:03d}" + "x" * 200 for i in range(200)), last]
    pieces = list(label_scope.pieces(names))
    assert len(pieces) == 2 and NS in pieces[0] and last in pieces[1]
    scope_of(LabelScope(targets=None, unheld={NS: ("other",), last: ("other",)}, org=ORG))
    loaded: list[tuple[str, ...] | None] = []
    load = label_scope._loader
    assert load is not None

    async def recorded(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loaded.append(targets)
        return await load(org, targets)

    monkeypatch.setattr(label_scope, "_loader", recorded)
    docs: list[Doc] = [
        SERVED,
        (NS, "d.md", 0, ("other",)),
        (last, "b.md", 0, ()),
        (last, "e.md", 0, ("other",)),
    ]
    counted = await _answered(
        lambda: document_marks.namespace_open_counts(ORG, names), world(docs), monkeypatch
    )
    assert counted.answer == {NS: 1, last: 1}
    assert loaded == [tuple(piece) for piece in pieces]
    assert len(counted.held) == len(pieces)


@pytest.mark.document_drafts
async def test_a_list_mine_rows_open_marks_count_no_withheld_document(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row's `open_marks` leaves out a withheld document's marks, as its drafts count
    leaves out the document: both counts take the one withhold read of the row's
    namespaces. Here the copy stamps of the namespace could not be read, so every copy
    address there is withheld."""
    scope_of(LabelScope(targets=(NS,)))
    path = world([SERVED, (NS, f"{COPY_ADDRESSES}wiki/p.md", 0, ())])
    assert (await _review_counts(path, monkeypatch)).answer == (0, 2)
    reads: list[list[str]] = []

    async def unread_stamps(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        reads.append(list(namespaces))
        return copy_freshness.Withheld(unread=frozenset({NS}))

    monkeypatch.setattr(copy_freshness, "withheld", unread_stamps)
    held = await _review_counts(path, monkeypatch)
    assert held.answer == (0, 1)
    assert reads == [[NS]]
