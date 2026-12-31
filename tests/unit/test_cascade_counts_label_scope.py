"""The decision cascade's counts (`decision_sources.cascade_counts` and `cascade_by_sources`),
which the namespace report's `cascade` and `knowledge.source.list`'s and
`knowledge.source.inspect`'s `cascade` show, count an edge in an org that may hold a
labelled row only where the caller's label condition admits the head of its decision. A
decision a move stored in a shadow set the caller does not read (the move leaves a plain
tombstone under the namespace, which admits nothing), one whose head carries a removal the
caller does not hold, and an earlier incarnation's edge count nowhere. A purged decision,
whose row is gone, has no head to judge: `deleted` is null there rather than a count of
none. The request's `Server-Timing` and ledger figures are those of a namespace without
the hidden decisions. In an org that holds no labelled row no reader is left out of a row,
and every edge counts as stored, with the figures kept. The edge store's other reads that
judge decisions by the label condition (`source_decisions`, behind
`knowledge.source.inspect`'s `decisions`, and `kept_edges`) hold the figures back too.

Real SQL over clickhouse-local (schema.sql); each statement folds the rows it read into
the request, as the client folds a response's summary.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.app import inspect as knowledge_inspect
from server.memory.app import decision_lineage
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources as store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "docs"
SHADOW = shadow_of(NS)
LAPSED = "r#0:default_label"
# The caller reads the shadow's set 1 and does not hold the namespace's lapsed removal.
CALLER = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (LAPSED,)})


@dataclasses.dataclass(frozen=True)
class _Decision:
    """A mined decision: its edge's state and source, and its head (`stored` None for a
    purged decision, whose row is gone; SHADOW for one a move stored there, which leaves
    the namespace's version tombstoned with `SUPERSEDED_TRACE`). `head_id` names the id of
    a later incarnation the key's head holds, which makes the edge an earlier one's."""

    key: str
    memory_id: str
    state: str
    source: str
    stored: str | None = NS
    label_set_id: int = 0
    removed: tuple[str, ...] = ()
    tombstoned: bool = False
    head_id: str | None = None


SERVED = (
    _Decision("decision:retired", "00000000-0000-0000-0000-0000000000a1", "retired", "calls",
              tombstoned=True),
    _Decision("decision:kept", "00000000-0000-0000-0000-0000000000a2", "kept", "calls"),
    _Decision("decision:mine", "00000000-0000-0000-0000-0000000000a3", "retired", "calls",
              stored=SHADOW, label_set_id=1, tombstoned=True),
    _Decision("decision:live", "00000000-0000-0000-0000-0000000000a4", "live", "calls"),
    # An earlier incarnation's edge: the key was mined again under another id.
    _Decision("decision:again", "00000000-0000-0000-0000-0000000000a5", "retired", "calls",
              head_id="00000000-0000-0000-0000-0000000000a6"),
)  # fmt: skip
HIDDEN = (
    _Decision("decision:shadowed", "00000000-0000-0000-0000-0000000000b1", "kept", "decks",
              stored=SHADOW, label_set_id=2),
    _Decision("decision:removed", "00000000-0000-0000-0000-0000000000b2", "retired", "calls",
              removed=(LAPSED,), tombstoned=True),
    _Decision("decision:purged", "00000000-0000-0000-0000-0000000000b3", "deleted", "calls",
              stored=None),
    _Decision("decision:unread", "00000000-0000-0000-0000-0000000000b4", "live", "calls",
              stored=SHADOW, label_set_id=2),
)  # fmt: skip


class _CountedCH(KeptCH):
    """clickhouse-local whose every read folds the rows it read into the request's bag."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        read = self.rows_read(sql, params)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        return rows


def _edge(d: _Decision) -> LineageEdge:
    return LineageEdge(
        org=ORG,
        key=(NS, EXTRACTOR_AGENT, "-", "-", d.key),
        doc_namespace=NS,
        source_uri="" if d.state == "deleted" else f"{d.key}.md",
        memory_id=d.memory_id,
        source_name=d.source,
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=d.state,
        cause="deleted",
        kept_by="pinned" if d.state == "kept" else "",
        pass_id="",
        doc_user_id="",
        version=1,
    )


async def _head(ch: _CountedCH, d: _Decision, namespace: str, version: int, **over: Any) -> None:
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": d.key,
        "memory_id": d.head_id or d.memory_id,
        "memory_type": "decision",
        "value": "x",
        "version": version,
        "status": "active",
        "tombstoned_at": "2026-01-02 00:00:00" if d.tombstoned else None,
        "source_trace": "",
        "label_set_id": d.label_set_id,
        "input_namespaces": [NS] if d.label_set_id else [],
        "reach_removed": list(d.removed),
    }
    await ch.insert("loom.memory", [row | over])


async def _world(tmp_path: Path, decisions: tuple[_Decision, ...]) -> _CountedCH:
    ch = _CountedCH(tmp_path, ddl("decision_sources"), ddl("memory"))
    for d in decisions:
        await ch.insert(store.TABLE, [store._row(_edge(d), 1)])
        if d.stored == SHADOW:
            # The move: the namespace's plain version, then its tombstone at the same id,
            # beside the labelled row in the shadow.
            plain: dict[str, Any] = {
                "tombstoned_at": None,
                "label_set_id": 0,
                "input_namespaces": [],
            }
            await _head(ch, d, NS, 1, **plain)
            gone = {"tombstoned_at": "2026-01-01 00:00:00", "source_trace": SUPERSEDED_TRACE}
            await _head(ch, d, NS, 2, **(plain | gone))
        if d.stored is not None:
            await _head(ch, d, d.stored, 2)
    return ch


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope, bool], None]:
    """Install the caller's scope over the targets asked and the org's label check."""

    def install(scope: LabelScope, possible: bool) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(scope, targets=targets)

        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


Read = Callable[[], Awaitable[Any]]
READS: dict[str, Read] = {
    "namespace report": lambda: knowledge_inspect._cascade(ORG, NS),
    "source inspect": lambda: decision_lineage.cascade_by_source(ORG, NS, "calls"),
    "source list": lambda: decision_lineage.cascade_by_sources(ORG, NS, ["calls", "decks"]),
}


async def _kept_keys() -> list[str]:
    return [e.key[4] for e in await store.kept_edges(ORG, NS, 20)]


# The edge store's other reads under the label condition, and what each answers of the
# decisions served.
JUDGED: dict[str, tuple[Read, Any]] = {
    "source decisions": (
        lambda: decision_lineage.source_decisions(ORG, NS, "calls"),
        decision_lineage.SourceTally(unfrozen=1),
    ),
    "kept edges": (_kept_keys, ["decision:kept"]),
}


async def _figures(read: Read) -> tuple[Any, str, dict[str, str]]:
    """The answer of `read` in its own HTTP request, its `Server-Timing` and the store
    figures of its ledger row."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger


async def _in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: str, read: Read) -> Any:
    ch = await _world(tmp_path / world, SERVED + (HIDDEN if world == "hidden" else ()))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    return await _figures(read)


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_decision_the_caller_is_not_served_counts_nowhere_and_moves_no_figure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when an edge of a decision a move stored in a shadow set the caller does not
    read, of one whose head carries a removal the caller does not hold, of a purged one or
    an earlier incarnation's is counted, when `deleted` answers a count, or when the
    request keeps its store figures, which grow with those rows: the answer,
    `Server-Timing` and the ledger row are the same with and without them."""
    labels(CALLER, True)
    alone = await _in(tmp_path, monkeypatch, "alone", READS[name])
    beside = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert beside == alone
    assert alone[1:] == ("app;dur=5", {})
    assert alone[0] == _judged(name, retired=2, kept=1)


def _judged(name: str, *, retired: int, kept: int, decks: int = 0) -> Any:
    """What `name` answers where the counts judge each decision by its head: `deleted`
    uncounted, `decks` its kept decisions."""
    calls = decision_lineage.CascadeTally(retired=retired, deleted=None, kept=kept)
    if name == "namespace report":
        return CascadeCounts(retired=retired, deleted=None, kept=kept + decks)
    if name == "source inspect":
        return calls
    return {"calls": calls, "decks": decision_lineage.CascadeTally(deleted=None, kept=decks)}


@pytest.mark.parametrize("name", sorted(JUDGED))
async def test_the_other_judged_reads_hold_their_figures_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when a read that judges the decisions' heads by the label condition after
    their merge keeps the request's store figures, which grow with a head the caller is
    not served."""
    labels(CALLER, True)
    read, served = JUDGED[name]
    alone = await _in(tmp_path, monkeypatch, "alone", read)
    beside = await _in(tmp_path, monkeypatch, "hidden", read)
    assert beside == alone == (served, "app;dur=5", {})


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_reader_of_the_set_counts_its_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when the head of a decision stored in a shadow set the caller reads, or one
    whose removal the caller holds, does not admit its edge. A purged decision and an
    earlier incarnation's edge have no head to judge, for this reader too."""
    labels(LabelScope(targets=(NS,), shadows={SHADOW: (1, 2)}), True)
    answer, timing, _ = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert answer == _judged(name, retired=3, kept=1, decks=1)
    assert timing == "app;dur=5"


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_plain_reader_where_labels_may_be_counts_the_namespace_s_own_heads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when a caller whose condition reads no label column, in an org that may hold
    a labelled row, counts as stored: a decision moved into the shadow counts for it by
    the plain tombstone its move left, and a purged one, with no head to judge, as a
    count. It reads the namespace's own heads, the one carrying a removal included, as no
    removal lapsed for it, and holds its figures back."""
    labels(LabelScope(targets=(NS,)), True)
    answer, timing, ledger = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert answer == _judged(name, retired=2, kept=1)
    assert (timing, ledger) == ("app;dur=5", {})


@pytest.mark.parametrize("name", sorted(READS))
async def test_an_org_that_holds_no_labelled_row_counts_every_edge_and_keeps_its_figures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when the counts of an org whose every reader reads every row leave an edge
    out, a purged decision's or an earlier incarnation's included, or when its request
    loses its store figures."""
    labels(LabelScope(targets=(NS,)), False)
    world = tuple(d for d in SERVED + HIDDEN if d.stored != SHADOW and not d.removed)
    ch = await _world(tmp_path, world)
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    answer, timing, ledger = await _figures(READS[name])
    counts = {
        "namespace report": CascadeCounts(retired=2, deleted=1, kept=1),
        "source inspect": decision_lineage.CascadeTally(retired=2, deleted=1, kept=1),
        "source list": {
            "calls": decision_lineage.CascadeTally(retired=2, deleted=1, kept=1),
            "decks": decision_lineage.CascadeTally(),
        },
    }
    assert answer == counts[name]
    assert "ch;" in timing and ledger["out_ch_statements"] == "1"
