"""The reads of a derived shadow's marks at a document's address under the request's label
condition, a page's open marks (`document_marks.open_reads`, whose term reads each open
row's episode) and a history's episodes (`document_marks.history_reads`), prune by the
address alone and judge each episode after the merge. One shadow address holds in turn the
documents of label sets a caller may not read, so the rows and bytes those reads take grow
with the episodes and open rows a hidden document left there. A request that reads one
holds its store figures back by the scope and the org
(`request_work.withhold_store_parts_under`), decided before the statement: its answer,
`Server-Timing` and the ledger row's `out_ch_*` columns are the same whether or not such a
document left marks at the address. A caller in an org with no labelled row, whose shadows
hold nothing, keeps them.

Each statement below notes the rows ClickHouse reads at the address, the hidden
document's too, and answers the rows the caller is served."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.core import ch, label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.store import document_marks
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "doc://a.md"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 7, 9  # the shadow's set the reader reads, and one it does not
T0 = datetime(2026, 3, 1, 9, 0)
TAG = "knowledge.inspect req-1"
MARK = "00000000-0000-4000-8000-0000000000{:02d}"


def _row(n: int, label: int, *, table: str) -> dict[str, Any]:
    """Mark `n`'s row at the shadow address, of an open episode of set `label`: its open
    row (`document_marks.OPEN`) or its episode version (`document_marks.EPISODES`)."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": SHADOW,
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
    """The two mark tables at the address. A statement notes on the bound work the rows
    ClickHouse reads there, 100 bytes a row: a history every episode version, a page every
    open row and, through its term, every episode version, each before the condition
    judges it. It answers the rows whose episode carries a set `scope` reads, and records
    whether the request held its figures back by then."""

    def __init__(self, world: dict[str, Any]) -> None:
        self.world = world

    def _served(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        readable = self.world["scope"].shadows.get(SHADOW, ())
        labels = {r["mark_id"]: r["label_set_id"] for r in self.world[document_marks.EPISODES]}
        return [dict(r) for r in rows if labels.get(r["mark_id"]) in readable]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        episodes = self.world[document_marks.EPISODES]
        if sql.startswith(f"SELECT * FROM {document_marks.EPISODES} FINAL"):
            read, rows = len(episodes), episodes
        else:
            assert f"FROM {document_marks.OPEN} FINAL" in sql, sql
            opened = self.world[document_marks.OPEN]
            read, rows = len(opened) + len(episodes), opened
        self.world["held_at_statement"].append(request_work.store_parts_withheld())
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 100 * read, "elapsed_ns": 1_000_000}
        )
        return self._served(rows)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The shadow address holds the readable document's open mark 1, of set `SHARED`; the
    reader's scope reads that set of the shadow."""
    state: dict[str, Any] = {
        document_marks.OPEN: [_row(1, SHARED, table=document_marks.OPEN)],
        document_marks.EPISODES: [_row(1, SHARED, table=document_marks.EPISODES)],
        "scope": LabelScope(
            targets=(NS,), shadows={SHADOW: (SHARED,)}, loaded={SHADOW: frozenset({SHARED})}
        ),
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
    """A document of set `HIDDEN`, which held the address before, left its marks there: a
    closed episode, and an open mark whose episode carries its set (its delete effects
    deferred)."""
    closed = {**_row(2, HIDDEN, table=document_marks.EPISODES), "open": 0, "closed_at": T0}
    world[document_marks.EPISODES] += [
        {**closed, "closed_how": "document_deleted"},
        _row(3, HIDDEN, table=document_marks.EPISODES),
    ]
    world[document_marks.OPEN].append(_row(3, HIDDEN, table=document_marks.OPEN))


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> list[str]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    async def check(org: str) -> bool:
        asked.append(org)
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)
    return asked


async def _page() -> Any:
    found = await document_marks.open_reads(ORG, [(SHADOW, URI)])
    return {k: [r.mark.mark_id for r in rs] for k, rs in found.items()}


async def _history() -> Any:
    found = await document_marks.history_reads(ORG, SHADOW, URI, limit=10)
    return [r.mark.mark_id for r in found]


_READERS: dict[str, Callable[[], Awaitable[Any]]] = {"page": _page, "history": _history}
# What each reader serves of the readable document, under a scope that reads its set.
_SERVED: dict[str, Any] = {"page": {(SHADOW, URI): [MARK.format(1)]}, "history": [MARK.format(1)]}
# What each serves under the plain filter of the target, which reads no set of the shadow.
_NONE: dict[str, Any] = {"page": {}, "history": []}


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
@pytest.mark.parametrize("reader", list(_READERS))
async def test_a_hidden_documents_marks_at_a_shadow_address_tell_nothing_by_the_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reader: str, plain: bool
) -> None:
    """Fails when a page's open marks or a history at a shadow address keep the request's
    store figures while the hidden document's episodes and open row there add to the rows
    and bytes read: `Server-Timing` and the ledger row would tell an address that held a
    document of a set the caller does not read from one that never did. The scope decides
    first (one that reads a set of the shadow reads a label column), then the org (the
    plain filter of the target, in an org that may hold a labelled row), before the
    statement and whatever it finds. The answer is the readable document's marks either
    way, or none under the plain filter."""
    if plain:
        world["scope"] = LabelScope(targets=(NS,))
    asked = _org_labels(monkeypatch, True)
    read = _READERS[reader]
    missing = await _figures(read)
    _leave_hidden_marks(world)
    hidden = await _figures(read)
    assert hidden == missing
    assert missing == ((_NONE if plain else _SERVED)[reader], "app;dur=5", {}, True)
    assert world["held_at_statement"] == [True, True]
    assert asked == ([ORG, ORG] if plain else [])


@pytest.mark.parametrize("reader", list(_READERS))
async def test_an_org_with_no_labelled_row_keeps_its_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when a read at a shadow address under the plain filter loses its store figures
    in an org that holds no label set and no removal entry: no shadow there holds a row,
    so nothing the caller is not served can add to them. The org is asked once, before
    the statement."""
    world["scope"] = LabelScope(targets=(NS,))
    world[document_marks.OPEN], world[document_marks.EPISODES] = [], []
    asked = _org_labels(monkeypatch, False)
    answer, timing, ledger, withheld = await _figures(_READERS[reader])
    assert (answer, withheld, asked) == (_NONE[reader], False, [ORG])
    assert 'ch;dur=1.0;desc="1 statement, 0 kB"' in timing
    assert ledger["out_ch_statements"] == "1"
