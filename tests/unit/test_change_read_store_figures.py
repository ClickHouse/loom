"""Reads that scan a namespace's range and drop what the request's label condition leaves
out after the granules are read: the change read (`past_time.changed_keys` and
`change_counts`, which `memory.changes` reads for its pages and counts and
`namespace.history_coverage` for a period's counts), where the documents a namespace stores
start (`knowledge.store.past_time.retained_from`, which a document read at a past time and
`namespace.history_coverage` report: a `knowledge.get` at a past time at a withheld copy's
address reads no head, so it holds through this read alone) and where its skill acts start
(`skills.first_acts`), which `namespace.history_coverage` reads at an instant or a period
(`namespace_history_coverage._history_starts`). The rows and bytes they
read grow with the rows the caller cannot read: another person's kept versions and the rows
of a set the caller does not read in the derived shadow, and the rows that carry a removal
the caller does not hold. So the request holds its store figures back by its scope before
the first statement (`request_work.withhold_store_parts_under`): always under a scope whose
condition reads a label column, and under the plain filter in an org that may hold a
labelled row, since a granule at the edge of a namespace's rows can hold rows of a derived
shadow sorted beside it. In an org that holds no labelled row the read keeps its figures.

A defect these fail on: one of these reads whose `Server-Timing` or ledger row differs
between two worlds that differ only by rows the caller cannot read; one that keeps its
figures under a scope that reads a label set or leaves removed rows out, or under the plain
filter in an org that may hold a labelled row; one that decides after its first statement;
and one that holds them back in an org that holds none.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import pytest

from server.core import label_scope, request_work
from server.core.diagnostics import private_work
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.app import namespace_history_coverage as history_coverage
from server.identity.app import past_reads
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.store import namespace_guides as guides_repo
from server.identity.store import skills as skills_repo
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import copy_freshness
from server.knowledge.app import past_time as document_past
from server.knowledge.store import past_time as document_store
from server.memory.store import past_time
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, summarized

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
# A labelled set the reader reads, a person's kept set it does not, and another set of the
# shadow it does not read either.
LABELLED, KEPT, OTHER = 23, 21, 22
READS_A_SET = LabelScope(
    targets=(NS,), shadows={SHADOW: (LABELLED,)}, kept={SHADOW: frozenset({KEPT})}, org=ORG
)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

START = datetime(2026, 1, 1, tzinfo=UTC)
V1, V2, V3 = (int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in (1, 2, 3))
# The window: a version stamped after V1 and by V3.
QUERY = past_time.ChangeQuery(
    ORG, NS, None, None, None, V1 + 1, V3 + 1, now_s=V3 // 1_000_000_000 + 3600
)

Read = Callable[[Any], Awaitable[Any]]


async def _instant(ch: Any) -> Any:
    """The starts `namespace.history_coverage` reads at an instant or a period, for a
    writer of NS, with every statement sent to `ch`."""

    async def reach(org: str, namespaces: Any, **_: Any) -> tuple[list[str], set[str], set[str]]:
        return [NS], {NS}, set()

    async def unfenced(*_: Any) -> bool:
        return False

    with (
        mock.patch.object(history_coverage, "reach", reach),
        mock.patch.object(past_reads, "fenced", unfenced),
        mock.patch.object(skills_repo, "_default_client", lambda: ch),
        mock.patch.object(guides_repo, "_default_client", lambda: ch),
        mock.patch.object(document_store, "_default_client", lambda: ch),
    ):
        return await history_coverage._history_starts(ORG, NS)


async def _withheld_get(ch: Any) -> Any:
    """A `knowledge.get` at a past time of an address whose copy is withheld, which answers
    as an address that holds nothing and reads no head, with every statement of its
    coverage sent to `ch`."""

    async def withheld(*_: Any, **__: Any) -> bool:
        return True

    async def no_window(*_: Any) -> int:
        return 0

    asked = KnowledgeGetInput(org=ORG, namespace=NS, source_uri="doc://a", known_as_of=START)
    with (
        mock.patch.object(copy_freshness, "hidden", withheld),
        mock.patch.object(document_past, "_retention_days", no_window),
        mock.patch.object(document_store, "_default_client", lambda: ch),
    ):
        return await document_past._get_at(asked, document_past._Asked.at(START))


# Each read: a page of the change read, which `memory.changes` reads, and the counts, which
# it and a period of `namespace.history_coverage` read; where a namespace's documents
# start, alone and as a past-time `knowledge.get` at a withheld copy's address reads it; and
# the starts `namespace.history_coverage` reads at an instant.
READS: dict[str, Read] = {
    "changed_keys": lambda ch: past_time.changed_keys(
        QUERY, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    ),
    "change_counts": lambda ch: past_time.change_counts(QUERY, scope=WHOLE_NAMESPACE, ch=ch),
    "documents retained_from": lambda ch: document_store.retained_from(ORG, NS, ch=ch),
    "history_coverage at an instant": _instant,
    "knowledge.get at a withheld copy": _withheld_get,
}


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


class _RangeCH:
    """A ClickHouse client over a namespace's range that answers no row. Each statement's
    summary is folded into the request as the server's client folds it, its rows and bytes
    read growing with the `hidden` rows its granules hold, and it notes whether the request
    held its figures back when the statement ran."""

    def __init__(self, hidden: int = 0) -> None:
        self.hidden = hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        read = 1000 + self.hidden
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _figures(read: Read, ch: Any) -> tuple[Any, str, dict[str, str]]:
    """What `read` answers in a request of its own, and the `Server-Timing` and the
    ledger row's statement columns that request's builders give."""
    with _request() as work:
        answer = await read(ch)
        timing = server_timing_header(1, narrowed=False)
        columns = request_work_columns(work)
    return answer, timing, columns


@pytest.mark.parametrize("name", sorted(READS))
async def test_rows_the_caller_cannot_read_leave_the_figures_as_without_them(
    name: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """The same request in a world whose range holds rows the reader cannot read and in
    one that holds none answers the same `Server-Timing` and ledger row: neither carries a
    statement count, rows or bytes read, and the row says it held them back."""
    scope_of(READS_A_SET)
    alone = await _figures(READS[name], _RangeCH())
    beside = await _figures(READS[name], _RangeCH(hidden=4000))
    assert alone == beside
    _, timing, columns = alone
    assert timing == "app;dur=1"
    assert columns == {STORE_PARTS_WITHHELD: "true"}


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_scope_that_leaves_rows_out_holds_the_figures_before_the_first_statement(
    name: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Decided by the scope before the read, whatever it finds, and with no check of the
    org: every statement runs in a request that already holds its figures back."""
    scope_of(scope)
    asked = org_labels(False)
    ch = _RangeCH()
    work = request_work.RequestWork()
    with request_work.bind(work):
        await READS[name](ch)
    assert work.store_parts_withheld
    assert ch.held and all(ch.held)
    assert asked == []


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_plain_filter_holds_them_where_the_org_may_hold_a_labelled_row(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the org decides. An org that holds
    no labelled row keeps the figures."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    ch = _RangeCH()
    work = request_work.RequestWork()
    with request_work.bind(work):
        await READS[name](ch)
    assert work.store_parts_withheld is possible
    assert ch.held and ch.held == [possible] * len(ch.held)
    assert set(asked) == {ORG}


async def test_outside_a_request_and_in_private_work_nothing_is_held_or_asked(
    scope_of: Callable[[LabelScope], None], org_labels: Callable[[bool], list[str]]
) -> None:
    scope_of(PLAIN)
    asked = org_labels(True)
    for name in sorted(READS):
        await READS[name](_RangeCH())
    work = request_work.RequestWork()
    with request_work.bind(work), private_work():
        for name in sorted(READS):
            await READS[name](_RangeCH())
    assert not work.store_parts_withheld
    assert asked == []


# A time clickhouse-local answers as its text, read back as the naive datetime the server's
# client answers.
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def _timed(value: Any) -> Any:
    return datetime.fromisoformat(value) if isinstance(value, str) and _TIME.match(value) else value


class _SummarizedCH(LocalCH):
    """A `LocalCH` that folds into the bound request the rows and bytes clickhouse-local
    reports each statement read, as the server's client folds a response's summary, with
    one fixed time, so two worlds differ only by what their statements read. `read_rows`
    sums the rows read over its statements."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.read_rows = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows, summary = summarized(self.setup, sql, params)
        self.read_rows += summary["read_rows"]
        request_work.note_ch_summary(summary | {"elapsed_ns": 1_000_000})
        return [{k: _timed(v) for k, v in r.items()} for r in rows]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, value, version,"
    " created_at, label_set_id, reach_removed, actor"
)


def _versions(table: str, namespace: str, prefix: str, version: int, keys: int, **kw: Any) -> str:
    """One version of each of `keys` keys `<prefix>NNNNN` of agent `a` in `namespace`, of
    the label set `label`, carrying the removals `removed`, all first written before V1."""
    label, removed = kw.get("label", 0), kw.get("removed", ())
    removals = ", ".join(f"'{r}'" for r in removed)
    return (
        f"INSERT INTO loom.{table} ({_COLUMNS}) SELECT '{ORG}', '{namespace}', 'a', '-', '-',"
        f" concat('{prefix}', leftPad(toString(number), 5, '0')),"
        " toUUID(concat('00000000-0000-0000-0000-', leftPad(toString(number), 12, '0'))),"
        f" repeat('x', 200), {version}, '2026-01-01 00:00:00', {label}, [{removals}],"
        f" 'human:bo' FROM numbers({keys})"
    )


def _held(namespace: str, prefix: str, version: int, keys: int, **kw: Any) -> list[str]:
    """`_versions` in the history and as the heads."""
    return [
        _versions("memory_versions", namespace, prefix, version, keys, **kw),
        _versions("memory", namespace, prefix, version, keys, **kw),
    ]


def _starts(namespace: str, prefix: str, rows: int, *, hours: int, **kw: Any) -> list[str]:
    """`rows` acts on skills `<prefix>NNNNN` and `rows` chunks of documents of that name in
    `namespace`, of the label set `label`, carrying the removals `removed`, recorded `hours`
    after the start of the day."""
    label, removed = kw.get("label", 0), kw.get("removed", ())
    removals = ", ".join(f"'{r}'" for r in removed)
    at = int((START + timedelta(hours=hours)).timestamp())
    name = f"concat('{prefix}', leftPad(toString(number), 5, '0'))"
    return [
        "INSERT INTO loom.skills (org, namespace, name, seq, act, at, label_set_id,"
        f" reach_removed) SELECT '{ORG}', '{namespace}', {name}, 1, 'publish',"
        f" toDateTime({at}, 'UTC'), {label}, [{removals}] FROM numbers({rows})",
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content,"
        " embedding_model, doc_version, created_at, label_set_id, reach_removed) SELECT"
        f" '{ORG}', '{namespace}', {name}, 0, repeat('x', 200), 'm', {at * 1_000_000_000},"
        f" '2026-01-01 00:00:00', {label}, [{removals}] FROM numbers({rows})",
    ]


# The rows the reader reads: shared keys revised in the window, and labelled keys of the
# shadow, so the reader reads the shadow's range; for the starts, skill acts and chunks of
# the namespace and of the labelled set.
_READABLE = {
    "versions": [
        _versions("memory_versions", NS, "k", V1, 500),
        *_held(NS, "k", V3, 500),
        _versions("memory_versions", SHADOW, "s", V1, 200, label=LABELLED),
        *_held(SHADOW, "s", V3, 200, label=LABELLED),
    ],
    "starts": [
        *_starts(NS, "k", 500, hours=2),
        *_starts(SHADOW, "s", 200, hours=2, label=LABELLED),
    ],
}
# The rows each reader cannot read, each first written as a part of its own: another
# person's kept versions of the shared keys and versions of another set in the shadow, and
# rows of the namespace that carry a removal the reader does not hold. The hidden skill acts
# and chunks are older than every readable one, so a start that counted them would move.
_HIDDEN = {
    ("versions", "reads a set"): [
        *_held(SHADOW, "k", V2, 500, label=KEPT),
        *_held(SHADOW, "o", V2, 500, label=OTHER),
    ],
    ("versions", "leaves removed rows out"): _held(NS, "r", V2, 1000, removed=("other",)),
    ("starts", "reads a set"): [
        *_starts(SHADOW, "k", 500, hours=1, label=KEPT),
        *_starts(SHADOW, "o", 500, hours=1, label=OTHER),
    ],
    ("starts", "leaves removed rows out"): _starts(NS, "r", 1000, hours=1, removed=("other",)),
}
_TABLES = {
    "versions": [ddl(t) for t in ("memory_versions", "memory", "erasure_requests", "label_sets")],
    "starts": [
        "SET enable_quantized_codec = 1",
        *(ddl(t) for t in ("skills", "chunks", "namespace_guides", "documents")),
    ],
}
_KINDS = {
    "changed_keys": "versions",
    "change_counts": "versions",
    "documents retained_from": "starts",
    "history_coverage at an instant": "starts",
    "knowledge.get at a withheld copy": "starts",
}
_SCOPES = {"reads a set": READS_A_SET, "leaves removed rows out": LEAVES_REMOVED_OUT}


def _world(kind: str, hidden: list[str]) -> _SummarizedCH:
    return _SummarizedCH(*_TABLES[kind], *_READABLE[kind], *hidden)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("reader", sorted(_SCOPES))
async def test_on_clickhouse_local_the_figures_do_not_tell_the_rows_the_caller_cannot_read(
    name: str, reader: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """Each read's statements, run on clickhouse-local over the production tables, read
    more rows in the world whose range holds rows the reader cannot read, a part of their
    own, and answer the same: the request's `Server-Timing` and ledger row are the same in
    both worlds."""
    scope_of(_SCOPES[reader])
    kind = _KINDS[name]
    alone_ch, beside_ch = _world(kind, []), _world(kind, _HIDDEN[kind, reader])
    alone = await _figures(READS[name], alone_ch)
    beside = await _figures(READS[name], beside_ch)
    assert beside_ch.read_rows > alone_ch.read_rows
    assert alone == beside
    answer, timing, columns = alone
    assert answer.keys if isinstance(answer, past_time.ChangedPage) else answer
    assert timing == "app;dur=1"
    assert columns == {STORE_PARTS_WITHHELD: "true"}
