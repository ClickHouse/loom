"""The reads of a document's marks at its address, a page's open marks
(`document_marks.open_reads`, whose term reads a derived shadow's open row's episode) and a
history's episodes (`document_marks.history_reads`), prune by the address alone and judge
each episode after the merge. One shadow address holds in turn the documents of label sets
a caller may not read, and both mark tables sort by namespace name, so a granule at the edge
of a target's rows can hold rows of the derived shadow sorted beside it: the rows and bytes
either read takes grow with the episodes and open rows a hidden document left in the shadow,
at a shadow's address or a target's. A request that reads one holds its store figures back
by the scope and the org (`request_work.withhold_store_parts_under`, and
`withhold_store_parts_in` for a page of target addresses alone), decided before the
statement: its answer, `Server-Timing` and the ledger row's `out_ch_*` columns are the same
whether or not such a document left marks there. A caller in an org with no labelled row,
whose shadows hold nothing, keeps them.

The org here is small: one granule of each table holds every mark of the org, so each
statement below notes every row of the tables it reads, the hidden document's too, and
answers the rows the caller is served at the address it asks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.core import ch, label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import links_read
from server.knowledge.store import document_links, document_marks
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "doc://a.md"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 7, 9  # the shadow's set the reader reads, and one it does not
T0 = datetime(2026, 3, 1, 9, 0)
TAG = "knowledge.inspect req-1"
MARK = "00000000-0000-4000-8000-0000000000{:02d}"
READS_SET = LabelScope(
    targets=(NS,), shadows={SHADOW: (SHARED,)}, loaded={SHADOW: frozenset({SHARED})}
)
PLAIN = LabelScope(targets=(NS,))


def _row(n: int, label: int, *, table: str, namespace: str = SHADOW) -> dict[str, Any]:
    """Mark `n`'s row at `namespace`'s address, of an open episode of set `label` (0: a
    target's): its open row (`document_marks.OPEN`) or its episode version
    (`document_marks.EPISODES`)."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "source_uri": URI,
        "section_key": f"s{n}",
        "cause": "code",
        "mark_id": MARK.format(n),
        "section_path": ["Guide", f"s{n}"],
        "repo_ids": ["r1"],
        "code_namespaces": [],
        "worst_state": "changed",
        "demotes": False,
        "sorts_last": False,
        "first_commit": "",
        "latest_commit": "",
        "latest_commit_author": "",
        "section_sha256": "",
        "parts": "[]",
        "opened_at": T0,
        "changed_at": T0,
        "version": 1,
        "label_set_id": label,
        "withheld": 0,
    }
    if table == document_marks.OPEN:
        return {**row, "tombstoned_at": None}
    return {**row, "open": 1, "closed_at": None, "closed_how": ""}


class _CH:
    """The two mark tables of the org, one granule each. A statement notes on the bound
    work every row of the tables it reads, 100 bytes a row: a history every episode
    version, a page every open row and, when its term reads a shadow's episodes, every
    episode version too, each before the condition judges it. It answers the rows at the
    address asked (`world["at"]`, or the page's documents): a target's whole, a shadow's
    whose episode carries a set the scope reads. It records whether the request held its
    figures back by then."""

    def __init__(self, world: dict[str, Any]) -> None:
        self.world = world

    def _served(self, rows: list[dict[str, Any]], at: set[str]) -> list[dict[str, Any]]:
        readable = self.world["scope"].shadows.get(SHADOW, ())
        labels = {r["mark_id"]: r["label_set_id"] for r in self.world[document_marks.EPISODES]}
        return [
            dict(r)
            for r in rows
            if r["namespace"] in at
            and (r["namespace"] == NS or labels.get(r["mark_id"]) in readable)
        ]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        episodes = self.world[document_marks.EPISODES]
        if sql.startswith(f"SELECT * FROM {document_marks.EPISODES} FINAL"):
            read, rows, at = len(episodes), episodes, {self.world["at"]}
        else:
            assert f"FROM {document_marks.OPEN} FINAL" in sql, sql
            opened = self.world[document_marks.OPEN]
            at = {ns for ns, _ in params["docs"]}
            read = len(opened) + (len(episodes) if SHADOW in at else 0)
            rows = opened
        self.world["held_at_statement"].append(request_work.store_parts_withheld())
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 100 * read, "elapsed_ns": 1_000_000}
        )
        return self._served(rows, at)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The shadow address holds the readable shadow document's open mark 1, of set
    `SHARED`, and the target's address its document's open mark 4; the reader's scope
    reads that set of the shadow."""
    state: dict[str, Any] = {
        document_marks.OPEN: [
            _row(1, SHARED, table=document_marks.OPEN),
            _row(4, 0, table=document_marks.OPEN, namespace=NS),
        ],
        document_marks.EPISODES: [
            _row(1, SHARED, table=document_marks.EPISODES),
            _row(4, 0, table=document_marks.EPISODES, namespace=NS),
        ],
        "scope": READS_SET,
        "at": SHADOW,
        "held_at_statement": [],
    }

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        scope: LabelScope = state["scope"]
        return scope

    monkeypatch.setattr(document_marks, "_default_client", lambda: _CH(state))
    monkeypatch.setattr(label_scope, "scope", scope_of)
    return state


def _leave_hidden_marks(world: dict[str, Any]) -> None:
    """A document of set `HIDDEN`, which held the shadow address before, left its marks
    there: a closed episode, and an open mark whose episode carries its set (its delete
    effects deferred)."""
    closed = {**_row(2, HIDDEN, table=document_marks.EPISODES), "open": 0, "closed_at": T0}
    world[document_marks.EPISODES] += [
        {**closed, "closed_how": "document_deleted"},
        _row(3, HIDDEN, table=document_marks.EPISODES),
    ]
    world[document_marks.OPEN].append(_row(3, HIDDEN, table=document_marks.OPEN))


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    async def check(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)


def _page(at: str) -> Callable[[], Awaitable[Any]]:
    async def read() -> Any:
        found = await document_marks.open_reads(ORG, [(at, URI)])
        return {k: [r.mark.mark_id for r in rs] for k, rs in found.items()}

    return read


def _history(world: dict[str, Any], at: str) -> Callable[[], Awaitable[Any]]:
    async def read() -> Any:
        world["at"] = at
        found = await document_marks.history_reads(ORG, at, URI, limit=10)
        return [r.mark.mark_id for r in found]

    return read


def _reader(world: dict[str, Any], reader: str, at: str) -> Callable[[], Awaitable[Any]]:
    return _page(at) if reader == "page" else _history(world, at)


def _served(reader: str, at: str, scope: LabelScope) -> Any:
    """What `reader` serves at `at`: the target's mark 4 under any scope, the readable
    shadow document's mark 1 under a scope that reads its set, and nothing of the shadow
    under the plain filter of the target, which reads no set of it."""
    marks = [MARK.format(4)] if at == NS else [MARK.format(1)] if scope is READS_SET else []
    if reader == "history":
        return marks
    return {(at, URI): marks} if marks else {}


async def _figures(read: Callable[[], Awaitable[Any]]) -> tuple[Any, str, dict[str, str], bool]:
    """The answer of one read in its own HTTP request, its `Server-Timing`, the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`) and whether it holds them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


@pytest.mark.parametrize("plain", [False, True], ids=["reads the shadow's set", "plain filter"])
@pytest.mark.parametrize("at", [SHADOW, NS], ids=["shadow address", "target address"])
@pytest.mark.parametrize("reader", ["page", "history"])
async def test_a_hidden_documents_marks_in_a_shadow_tell_nothing_by_the_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reader: str, at: str, plain: bool
) -> None:
    """Fails when a page's open marks or a history keep the request's store figures while
    the hidden document's episodes and open row in the shadow add to the rows and bytes
    read: `Server-Timing` and the ledger row would tell a shadow address that held a
    document of a set the caller does not read from one that never did, at that address
    or at the target's beside it. The scope decides first: at a shadow's address one
    whose condition reads a set of the shadow reads a label column and holds whatever
    this replica knows yet of the org's labels, so the org check answers no there. Then
    the org: the plain filter, and any read at a target's address, which takes the plain
    filter or the target's own condition, hold in an org that may hold a labelled row.
    Both decide before the statement, whatever it finds. The answer is the same either
    way."""
    scope = world["scope"] = PLAIN if plain else READS_SET
    _org_labels(monkeypatch, plain or at == NS)
    read = _reader(world, reader, at)
    missing = await _figures(read)
    _leave_hidden_marks(world)
    hidden = await _figures(read)
    assert hidden == missing
    assert missing == (_served(reader, at, scope), "app;dur=5", {}, True)
    assert world["held_at_statement"] == [True, True]


@pytest.mark.parametrize("at", [SHADOW, NS], ids=["shadow address", "target address"])
@pytest.mark.parametrize("reader", ["page", "history"])
async def test_an_org_with_no_labelled_row_keeps_its_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reader: str, at: str
) -> None:
    """Fails when a read under the plain filter loses its store figures in an org that
    holds no label set and no removal entry: no shadow there holds a row, so nothing the
    caller is not served can add to them."""
    world["scope"] = PLAIN
    world[document_marks.OPEN] = [r for r in world[document_marks.OPEN] if r["namespace"] == NS]
    world[document_marks.EPISODES] = [
        r for r in world[document_marks.EPISODES] if r["namespace"] == NS
    ]
    _org_labels(monkeypatch, False)
    answer, timing, ledger, withheld = await _figures(_reader(world, reader, at))
    assert (answer, withheld) == (_served(reader, at, PLAIN), False)
    assert 'ch;dur=1.0;desc="1 statement, 0 kB"' in timing
    assert ledger["out_ch_statements"] == "1"


async def test_inspects_sources_hold_the_figures_whatever_edges_were_found(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect's sources of a shadow document (`links_read.derived_from`) read
    its open marks only where the edge read found an edge: an edge row carries no label,
    and a hidden document's live edge at the address would decide whether the request
    holds its figures back. With no edge found, the open marks are still read and the
    figures held."""

    async def of_documents(org: str, docs: Any, **_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    _org_labels(monkeypatch, True)

    async def read() -> Any:
        return await links_read.derived_from(ORG, [(SHADOW, URI)])

    answer, timing, ledger, withheld = await _figures(read)
    assert (answer, timing, ledger, withheld) == ({(SHADOW, URI): []}, "app;dur=5", {}, True)
    assert world["held_at_statement"] == [True]
