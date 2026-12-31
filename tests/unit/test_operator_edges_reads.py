"""The edge reads the upstream rule and a hypothesis's status take their edges from
(`server.memory.store.operator_edges`): each reads when the edge was first declared and
answers an edge once out of its authors' rows (`collapse`). The paged reads read every
page of a key slice, each from the cursor at the last page's last author row, at most
`EDGE_KEYS` keys a slice, so no status is derived from part of a hypothesis's edges. On
clickhouse-local, whether the namespace holds a counted edge, where a window of the
worklist's walk ends, the edges of a window and the edges into a key the worklist is asked
about count only an edge out of a key that holds a live row the request reads
(`_served_only`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_OID, uuid5

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.upstream_edges

# Stored naive, to the microsecond; `created_at` is stored to the second.
DECLARED = datetime(2026, 3, 1, 12, 0, 0, 250)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "from_key": "decisions/db",
        "to_key": "assumption/pg",
        "relation": "depends_on",
        "created_at": DECLARED.replace(microsecond=0),
        "author": "ana",
        "run_id": "-",
        "tombstoned_at": None,
        "declared_at": DECLARED,
    } | over


async def _served_window(ch: RecordingCH) -> list[Edge]:
    """The edges of the walk's first window where a row may be hidden from the request."""
    _labels(PLAIN)
    window = await operator_edges.edge_window("o", "n", after="", rows=10, scope=OWN_USER, ch=ch)
    return window.edges


@pytest.mark.parametrize(
    "read",
    [
        lambda ch: operator_edges.counted_edges("o", "n", ["decisions/db"], ch=ch),
        lambda ch: operator_edges.edges_into("o", "n", ["assumption/pg"], ch=ch),
        lambda ch: operator_edges.counted_edge_window("o", "n", after="", end=None, ch=ch),
        lambda ch: _served_window(ch),
        lambda ch: operator_edges.evidence_into("o", "n", ["assumption/pg"], ch=ch),
    ],
    ids=["counted_edges", "edges_into", "counted_edge_window", "edge_window", "evidence_into"],
)
async def test_every_reader_of_as_edge_selects_declared_at(
    read: Callable[[RecordingCH], Awaitable[list[Edge]]],
) -> None:
    # Fails when a statement that feeds `as_edge` leaves the column out: every edge it
    # read would look declared by an older build.
    ch = RecordingCH().on("FROM loom.operator_edges", [_row()])
    (edge,) = await read(ch)
    assert "declared_at" in ch.calls[0].sql.split("FROM", 1)[0]
    assert edge.declared == DECLARED.replace(tzinfo=UTC)


def test_as_edge_reads_a_missing_declaration_as_none() -> None:
    edge = operator_edges.as_edge(_row(declared_at=None))
    assert edge.declared is None
    assert edge.written_at == DECLARED.replace(microsecond=0, tzinfo=UTC)


class _CH:
    """Answers each statement from `pages`, in order, and keeps the parameters sent."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.params.append(params)
        return self.pages.pop(0) if self.pages else []


def _rows(n: int, start: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "from_key": f"exp:{i:05d}",
            "to_key": "hyp:x",
            "relation": "refutes",
            "created_at": datetime(2026, 12, 14),
            "declared_at": datetime(2026, 12, 14, 9, 30, 0, 123456),
            "author": "agent:a",
            "run_id": "-",
            "tombstoned_at": None,
        }
        for i in range(start, start + n)
    ]


def test_evidence_into_reads_every_page() -> None:
    ch = _CH(_rows(operator_edges.EDGE_PAGE), _rows(3, operator_edges.EDGE_PAGE))
    edges = asyncio.run(operator_edges.evidence_into("o", "n", ["hyp:x"], ch=ch))  # type: ignore[arg-type]
    assert len(edges) == operator_edges.EDGE_PAGE + 3 and len(ch.params) == 2
    first, second = ch.params
    assert (first["af"], first["at"], first["ar"]) == ("", "", "")
    last = f"exp:{operator_edges.EDGE_PAGE - 1:05d}"
    assert (second["af"], second["at"], second["ar"]) == (last, "hyp:x", "refutes")
    assert first["relations"] == ["refutes", "supports", "tests", "validates"]
    # When it was declared, to the microsecond.
    assert edges[0].declared is not None and edges[0].declared.microsecond == 123456


def test_edge_reads_slice_at_edge_keys() -> None:
    ch = _CH()
    keys = [f"hyp:{i:03d}" for i in range(250)]
    assert asyncio.run(operator_edges.evidence_into("o", "n", keys, ch=ch)) == []  # type: ignore[arg-type]
    assert [len(p["keys"]) for p in ch.params] == [100, 100, 50]
    assert [k for p in ch.params for k in p["keys"]] == keys


def test_the_evidence_statement_reads_one_page_past_the_cursor() -> None:
    sql = operator_edges._EVIDENCE_INTO_SQL
    assert "declared_at" in sql and "LIMIT {page:UInt32}" in sql
    assert "ORDER BY from_key, to_key, relation" in sql and "from_key >= {af:String}" in sql


# Each author holds its own row of an edge; every read answers an edge once.

T1, T2 = datetime(2026, 3, 1, 12, 0, 0), datetime(2026, 3, 1, 12, 0, 5)


def _authored(author: str, at: datetime, *, gone: bool = False, **over: Any) -> dict[str, Any]:
    return _row(author=author, created_at=at, tombstoned_at=at if gone else None) | over


def test_two_live_authors_collapse_to_the_newer_row() -> None:
    (row,) = operator_edges.collapse([_authored("ana", T2), _authored("bo", T1)])
    assert (row["author"], row["created_at"]) == ("ana", T2)


def test_a_live_row_outranks_another_authors_newer_tombstone() -> None:
    (row,) = operator_edges.collapse([_authored("ana", T1), _authored("bo", T2, gone=True)])
    assert row["author"] == "ana" and row["tombstoned_at"] is None


def test_an_edge_every_author_removed_collapses_to_the_newest_tombstone() -> None:
    rows = [_authored("ana", T1, gone=True), _authored("bo", T2, gone=True)]
    (row,) = operator_edges.collapse(rows)
    assert row["author"] == "bo" and row["tombstoned_at"] == T2


def test_a_tie_on_the_write_second_keeps_the_greater_author_in_any_order() -> None:
    rows = [_authored("ana", T1), _authored("bo", T1)]
    assert [r["author"] for r in operator_edges.collapse(rows)] == ["bo"]
    assert [r["author"] for r in operator_edges.collapse(rows[::-1])] == ["bo"]


def test_collapse_keeps_each_edge_apart() -> None:
    rows = [_authored("ana", T1), _authored("bo", T1, to_key="assumption/mysql")]
    assert sorted(r["to_key"] for r in operator_edges.collapse(rows)) == [
        "assumption/mysql",
        "assumption/pg",
    ]


async def test_counted_edges_answer_an_edge_another_author_holds_live() -> None:
    # One author removed the edge after the other linked it: still live, once.
    ch = RecordingCH().on(
        "FROM loom.operator_edges", [_authored("ana", T1), _authored("bo", T2, gone=True)]
    )
    (edge,) = await operator_edges.counted_edges("o", "n", ["decisions/db"], ch=ch)
    assert edge.author == "ana" and not edge.tombstoned


def test_a_page_that_ends_inside_an_edges_author_rows_goes_on_with_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three authors of one edge across a page of two: the cursor carries the author, so
    # the third row is read (an edge-only cursor would skip it).
    monkeypatch.setattr(operator_edges, "EDGE_PAGE", 2)
    rows = [{**r, "author": a} for r, a in zip(_rows(1) * 3, ("a", "b", "c"), strict=True)]
    ch = _CH(rows[:2], rows[2:])
    read = asyncio.run(
        operator_edges.author_rows_out("o", "n", ["exp:00000"], relations={"refutes"}, ch=ch)  # type: ignore[arg-type]
    )
    assert [r["author"] for r in read] == ["a", "b", "c"]
    first, second = ch.params
    assert (first["af"], first["at"], first["ar"], first["aa"]) == ("", "", "", "")
    assert (second["af"], second["at"], second["ar"], second["aa"]) == (
        "exp:00000",
        "hyp:x",
        "refutes",
        "b",
    )
    assert "(from_key, to_key, relation, author) >" in operator_edges._EDGE_ROWS_OUT_SQL
    assert "ORDER BY from_key, to_key, relation, author" in operator_edges._EDGE_ROWS_OUT_SQL
    # Each edge once to a caller that reads it as an edge.
    ch = _CH(rows[:2], rows[2:])
    once = asyncio.run(
        operator_edges.edge_rows_out("o", "n", ["exp:00000"], relations={"refutes"}, ch=ch)  # type: ignore[arg-type]
    )
    assert [r["author"] for r in once] == ["c"]


# --- whether a counted edge goes out of a row the request reads (`any_counted_edge`) -----

local_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)
# A removal the request does not hold, and the derived shadow of namespace `n`.
LAPSED = "team#0:everyone"
SHADOW = shadow_of("n")
OWN_USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
PLAIN = LabelScope(targets=("n",))


def _head(
    key: str,
    *,
    ns: str = "n",
    removed: tuple[str, ...] = (),
    label_set: int = 0,
    user: str = "-",
    version: int = 1,
    gone: bool = False,
) -> str:
    """A head of `key` in `ns`, the memory id the key's."""
    mid = uuid5(NAMESPACE_OID, key)
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, reach_removed, label_set_id, tombstoned_at, version) "
        f"VALUES ('o', '{ns}', 'a', '{user}', '-', '{key}', '{mid}', '\"t\"', 'active', "
        f"{list(removed)!r}, {label_set}, {'now()' if gone else 'NULL'}, {version})"
    )


def _edge(
    from_key: str,
    *,
    to_key: str = "up",
    relation: str = "depends_on",
    run_id: str = "-",
    gone: bool = False,
) -> str:
    """A `relation` edge of `n` from `from_key` to `to_key`."""
    return (
        "INSERT INTO loom.operator_edges (org, namespace, from_key, to_key, relation, author, "
        f"run_id, created_at, tombstoned_at) VALUES ('o', 'n', '{from_key}', '{to_key}', "
        f"'{relation}', 'human:a', '{run_id}', '2026-12-01 09:00:00', "
        f"{'now()' if gone else 'NULL'})"
    )


def _labels(scope: LabelScope, *, labelled_org: bool = True) -> None:
    """The request's label scope of `n` is `scope`; `labelled_org` False: the org holds no
    row that not every reader of its namespace reads."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    async def possible(org: str) -> bool:
        return labelled_org

    label_scope.install(load, possible)


async def _probe(
    rows: list[str],
    label: LabelScope,
    scope: ReadFilters = WHOLE_NAMESPACE,
    *,
    labelled_org: bool = True,
) -> bool:
    """`any_counted_edge` of `n` over `rows` under `label` and the read `scope`; a row the
    request reads at `k2`, out of which no edge goes, beside them."""
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"), clickhouse_local.ddl("operator_edges"), _head("k2"), *rows
    )
    _labels(label, labelled_org=labelled_org)
    return await operator_edges.any_counted_edge("o", "n", scope=scope, ch=ch)


@local_clickhouse
@pytest.mark.parametrize(
    ("rows", "held"),
    [
        ([_head("k1"), _edge("k1")], True),
        ([_head("k1"), _edge("k1", relation="derived_from")], True),
        ([_head("k1"), _edge("k1", relation="supports")], False),
        ([_head("k1"), _edge("k1", gone=True)], False),
        ([_head("reflection:r1"), _edge("reflection:r1", run_id="r1")], False),
        ([_edge("k1")], False),
        ([_head("k1", gone=True), _edge("k1")], False),
    ],
    ids=[
        "depends_on",
        "derived_from",
        "not watched",
        "edge removed",
        "reflection",
        "no row",
        "row deleted",
    ],
)
async def test_a_counted_edge_counts_beside_a_live_row_out_of_its_key(
    rows: list[str], held: bool
) -> None:
    """Fails when the check counts an edge that raises no note, or misses one that may: a
    live watched edge out of a key a live row holds, and no other. A key no live row holds
    takes no note: the walk judges only the live rows at an edge's `from_key`."""
    assert await _probe(rows, PLAIN) is held


# Each form of a row at `k1` the request may not read, the scope that hides it and the one
# that reads it: a removal the request does not hold, the removal summary unread, a row of
# a label set in the derived shadow (where a labelled record is stored, its edges under the
# namespace's own name), and a row outside the read scope.
HIDDEN = {
    "removal": (
        _head("k1", removed=(LAPSED,)),
        LabelScope(targets=("n",), unheld={"n": (LAPSED,)}),
        PLAIN,
        WHOLE_NAMESPACE,
    ),
    "summary unread": (
        _head("k1", removed=(LAPSED,)),
        LabelScope(targets=("n",), summary_unread=True),
        PLAIN,
        WHOLE_NAMESPACE,
    ),
    "shadow": (
        _head("k1", ns=SHADOW, label_set=7),
        PLAIN,
        LabelScope(targets=("n",), shadows={SHADOW: (7,)}),
        WHOLE_NAMESPACE,
    ),
    "read scope": (_head("k1", user="u2"), PLAIN, PLAIN, OWN_USER),
}


@local_clickhouse
@pytest.mark.parametrize("form", sorted(HIDDEN))
async def test_an_edge_out_of_a_key_whose_rows_are_hidden_is_not_counted(form: str) -> None:
    """Fails when `memory.health`'s `upstream_edges`, and the worklist's choice to walk,
    count an edge out of a key whose only row the request may not read: the namespace
    answers as one that holds no counted edge, as where the row and its edge were never
    written, while a request that reads the row is told of the edge."""
    row, hiding, reading, scope = HIDDEN[form]
    assert await _probe([row, _edge("k1")], hiding, scope) is False
    assert await _probe([], hiding, scope) is False
    assert await _probe([row, _edge("k1")], reading) is True


@local_clickhouse
@pytest.mark.parametrize("newest_hidden", [False, True], ids=["removal-lifted", "removal-added"])
async def test_the_row_at_an_edges_key_is_judged_by_its_newest_version(newest_hidden: bool) -> None:
    """Fails when the check judges a row by a version older than its newest: `k1` holds
    two versions in two parts, one carrying a removal the request does not hold."""
    older, newer = ((), (LAPSED,)) if newest_hidden else ((LAPSED,), ())
    rows = [
        "SYSTEM STOP MERGES loom.memory",
        _head("k1", removed=older, version=1),
        _head("k1", removed=newer, version=2),
        _edge("k1"),
    ]
    hiding = LabelScope(targets=("n",), unheld={"n": (LAPSED,)})
    assert await _probe(rows, hiding) is not newest_hidden


async def test_the_check_holds_the_store_figures_back_where_labels_may_be() -> None:
    """The check reads rows the request may not read to leave them out, so in an org that
    may hold a labelled row the request's store figures are held back, as a read at keys
    holds them."""
    _labels(LabelScope(targets=("n",), unheld={"n": (LAPSED,)}))
    ch, work = RecordingCH().on("FROM loom.operator_edges", []), request_work.RequestWork()
    with request_work.bind(work):
        assert await operator_edges.any_counted_edge("o", "n", scope=OWN_USER, ch=ch) is False
    assert work.store_parts_withheld
    (call,) = ch.calls
    assert "FROM loom.memory FINAL" in call.sql and "user_id" in call.sql


@local_clickhouse
async def test_where_no_row_can_be_hidden_the_edges_alone_are_read() -> None:
    """In an org that holds no labelled row, a request that reads the whole namespace
    sends the edge read alone, which stops at the first counted edge, and an edge out of
    a key no live row holds counts: no row is hidden from any reader there. A request
    bound below the namespace reads the rows at the edges' keys inside its read scope, as
    every request in an org that may hold a labelled row does."""
    plain = {"labelled_org": False}
    assert await _probe([_edge("k1")], PLAIN, **plain) is True
    assert await _probe([], PLAIN, **plain) is False
    assert await _probe([_head("k1", user="u2"), _edge("k1")], PLAIN, OWN_USER, **plain) is False
    sent: dict[str, str] = {}
    for name, scope, labelled_org in (
        ("plain", WHOLE_NAMESPACE, False),
        ("narrowed", OWN_USER, False),
        ("labelled", WHOLE_NAMESPACE, True),
    ):
        _labels(PLAIN, labelled_org=labelled_org)
        ch = RecordingCH().on("FROM loom.", [])
        await operator_edges.any_counted_edge("o", "n", scope=scope, ch=ch)
        (call,) = ch.calls
        sent[name] = " ".join(call.sql.split())
    assert all(
        sql.startswith("SELECT 1 AS found FROM loom.operator_edges PREWHERE")
        and sql.endswith("LIMIT 1")
        for sql in sent.values()
    )
    assert "loom.memory" not in sent["plain"]
    assert "FROM loom.memory FINAL" in sent["narrowed"]
    assert "user_id = {scope_uid:String}" in sent["narrowed"]
    # Only a set of at most one key is handed the index: a larger one prunes no granule of
    # the namespace, and analysing it costs more than the scan.
    assert "use_index_for_in_with_subqueries_max_values = 1)" in sent["labelled"]


async def _walk_reads(
    rows: list[str], label: LabelScope, scope: ReadFilters = WHOLE_NAMESPACE
) -> tuple[list[tuple[list[str], str | None]], list[str]]:
    """The worklist walk's edge reads of `n` over `rows` under `label` and the read
    `scope`, a row the request reads at `k2` beside them: each window of one edge row and
    the rest of its key, as its edges' source keys and where it ends, from the first to
    the one that reaches the end; and the source keys of the edges into `up`."""
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"), clickhouse_local.ddl("operator_edges"), _head("k2"), *rows
    )
    _labels(label)
    windows: list[tuple[list[str], str | None]] = []
    after: str | None = ""
    while after is not None:
        edges, after = await operator_edges.edge_window(
            "o", "n", after=after, rows=0, scope=scope, ch=ch
        )
        windows.append((sorted(e.from_key for e in edges), after))
    into = await operator_edges.edges_into("o", "n", ["up"], scope=scope, ch=ch)
    return windows, sorted(e.from_key for e in into)


@local_clickhouse
@pytest.mark.parametrize("form", sorted(HIDDEN))
async def test_the_walk_takes_no_edge_out_of_a_key_whose_rows_are_hidden(form: str) -> None:
    """Fails when the worklist's walk takes an edge out of a key whose only row the request
    may not read into a window, into where a window ends, or into the edges into a key it
    is asked about: its prefilter would count that edge's upstream, which can fill it and
    cap the answer, and would date the upstream's change from that edge, and the walk
    would read one window more. The reads answer as where the row and its edge were never
    written, while a request that reads the row walks its edge. A window holds every edge
    out of its last key (`k3` holds two)."""
    row, hiding, reading, scope = HIDDEN[form]
    shown = [_head("k3", user=scope.user_id or "-"), _edge("k3"), _edge("k3", to_key="up2")]
    alone = ([(["k3", "k3"], "k3"), ([], None)], ["k3"])
    assert await _walk_reads([row, _edge("k1"), *shown], hiding, scope) == alone
    assert await _walk_reads(shown, hiding, scope) == alone
    assert await _walk_reads([row, _edge("k1"), *shown], reading) == (
        [(["k1"], "k1"), (["k3", "k3"], "k3"), ([], None)],
        ["k1", "k3"],
    )


async def test_a_window_is_one_statement_where_a_row_may_be_hidden() -> None:
    """Where a row may be hidden from the request, a window and where it ends come from one
    statement that judges the rows at the edges' keys, so how many statements the walk
    sends follows the edges the request may read alone; elsewhere a window is the two
    statements that read the edges alone. The edges into a key read with no scope take
    every edge, as `memory.backlinks` and a move read them."""
    for labelled, sent in ((True, 1), (False, 2)):
        _labels(LabelScope(targets=("n",), unheld={"n": (LAPSED,)}), labelled_org=labelled)
        ch = RecordingCH().on("FROM loom.operator_edges", [_row()])
        await operator_edges.edge_window(
            "o", "n", after="", rows=100_000, scope=WHOLE_NAMESPACE, ch=ch
        )
        assert len(ch.calls) == sent
        assert [("loom.memory" in c.sql) for c in ch.calls] == [labelled] * sent
        assert ("WITH TIES" in ch.calls[0].sql) is labelled
    ch = RecordingCH().on("FROM loom.operator_edges", [])
    await operator_edges.edges_into("o", "n", ["up"], ch=ch)
    assert "loom.memory" not in ch.calls[0].sql
