"""What a removal, or a restore, of documents would do to the decisions mined from them,
counted over the decisions the caller is served: a decision whose row carries a removal
entry the caller does not hold counts as a decision with no row, under either memory
authority (`decision_lineage.removal_effects`, `decision_lineage.restorable_counts`).

Each case runs one request against two worlds that differ by one decision: in the first
its row carries a removal entry the caller does not hold, in the second it has no row.
The answer, the degradation notes and every store read with what it was asked must be
the same in both."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.knowledge.app import document_state
from server.memory.app import decision_lineage
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources, reads
from server.memory.store.rows import MemoryRow, identity_key
from server.observability import degradations

NS = "ns"
REMOVED = "e1#4:everyone"
SEEN = "00000000-0000-0000-0000-0000000000a1"
HIDDEN = "00000000-0000-0000-0000-0000000000a2"
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)

ARMS = ("clickhouse", "postgres")


def _row(key: str, memory_id: str, **over: Any) -> MemoryRow:
    base: dict[str, Any] = dict(
        org="o",
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=memory_id,
        memory_type="decision",
        value="Decided.",
        version=3,
        confidence=1.0,
        pinned=False,
        created_at=NOW.replace(tzinfo=None),
        expires_at=None,
        tags=["decision"],
    )
    base.update(over)
    return MemoryRow(**base)


def _edge(row: MemoryRow, **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=decision_lineage.memory_key_of(row),
        doc_namespace="docs",
        source_uri="a.md",
        memory_id=row.memory_id,
        section="Intro",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        version=7,
    )
    base.update(over)
    return LineageEdge(**base)


class _World:
    """The stores one request reads: the edges `edges`, the heads `heads` (as the memory
    authority `arm` answers them), a caller who may read `ns` and whose label scope holds
    no removal entry of `ns` unless `holds`, and no other document. `reads` lists every
    read with what it was asked, label scope loads included."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        arm: str,
        edges: list[LineageEdge],
        heads: list[MemoryRow],
        *,
        holds: bool = False,
    ) -> None:
        self.reads: list[tuple[Any, ...]] = []
        stored = {identity_key(h): h.model_dump() for h in heads}

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            self.reads.append(("edges_of_documents", dns, sorted(uris)))
            return [e for e in edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            self.reads.append(("edges_of_decisions", sorted(keys)))
            return {k: [e for e in edges if e.key == k] for k in keys}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            self.reads.append(("content_authors", ns, sorted(pairs)))
            return {k: "worker:knowledge-source-sync" for k, _ in pairs}

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, Any]:
            self.reads.append(("head_facts", ns, sorted(uris)))
            return {}

        async def in_scope(org: str, ns: str, role: Any, **kw: Any) -> bool:
            self.reads.append(("row_in_scope", ns))
            return True

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            self.reads.append(("label_scope", targets))
            unheld = {} if holds else {NS: (REMOVED,)}
            return LabelScope(targets=targets, unheld=unheld)

        def found(keys: Any, include_tombstoned: bool) -> dict[Any, dict[str, Any]]:
            return {
                k: stored[k]
                for k in keys
                if k in stored and (include_tombstoned or stored[k]["tombstoned_at"] is None)
            }

        async def sliced(ch: Any, sql: str, params: dict[str, Any], key: str, **kw: Any) -> Any:
            self.reads.append(("clickhouse heads", sorted(params[key])))
            return list(found(params[key], "tombstoned_at IS NULL" not in sql).values())

        async def heads_by_keys(keys: Any, *, include_tombstoned: bool = False, **kw: Any) -> Any:
            self.reads.append(("postgres heads", sorted(keys)))
            return found(keys, include_tombstoned)

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr(pg, "enabled", lambda: arm == "postgres")
        monkeypatch.setattr(reads, "_default_client", lambda: object())
        monkeypatch.setattr(reads, "query_all_sliced", sliced)
        monkeypatch.setattr(reads.pg_memory, "heads_by_keys", heads_by_keys)


async def _effects(world: _World) -> tuple[Any, list[str], list[tuple[Any, ...]]]:
    with degradations.scoped():
        got = await decision_lineage.removal_effects("o", "docs", ["a.md"])
        return got, degradations.current(), world.reads


@pytest.mark.parametrize("arm", ARMS)
async def test_a_removal_preview_counts_no_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """Two decisions mined from `a.md`: one every reader of `ns` reads, and one whose row
    carries a removal entry the caller does not hold, or no row at all. Fails when the
    hidden row counts as a decision a removal retires (`{'a.md': (2, 0)}`), or when the
    reads that follow (the decision's other edges and the author of its text) ask for it."""
    seen = _row("decision:seen", SEEN)
    hidden = _row("decision:hidden", HIDDEN, reach_removed=[REMOVED])
    edges = [_edge(seen), _edge(hidden)]
    there = await _effects(_World(monkeypatch, arm, edges, [seen, hidden]))
    gone = await _effects(_World(monkeypatch, arm, edges, [seen]))
    assert there[0] == {"a.md": (1, 0)}
    assert there == gone


@pytest.mark.parametrize("arm", ARMS)
async def test_a_removal_preview_counts_a_labelled_decision_for_a_reader_of_its_label(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """The same decision counts for a caller who holds the removal entry it carries."""
    seen = _row("decision:seen", SEEN)
    held = _row("decision:held", HIDDEN, reach_removed=[REMOVED])
    world = _World(monkeypatch, arm, [_edge(seen), _edge(held)], [seen, held], holds=True)
    assert (await _effects(world))[0] == {"a.md": (2, 0)}


async def _restorable(world: _World) -> tuple[Any, list[str], list[tuple[Any, ...]]]:
    with degradations.scoped():
        got = await decision_lineage.restorable_counts(
            "o", "docs", {"a.md": NOW - timedelta(hours=1)}
        )
        return got, degradations.current(), world.reads


@pytest.mark.parametrize("arm", ARMS)
async def test_the_deleted_list_counts_and_names_no_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """A deleted `a.md` whose cascade retired two decisions, one every reader of `ns`
    reads and one whose row carries a removal entry the caller does not hold, or no row at
    all, retired earlier. Fails when the hidden one counts as retired or restorable, names
    its id, or moves the time the first restorable decision stops being restorable."""
    now = datetime.now(UTC)
    gone = {"tombstoned_at": now.replace(tzinfo=None), "source_trace": "decision_cascade:deleted"}
    seen = _row("decision:seen", SEEN, **gone)
    hidden = _row("decision:hidden", HIDDEN, reach_removed=[REMOVED], **gone)
    edges = [
        _edge(seen, state="retired", changed_at=now - timedelta(days=1)),
        _edge(hidden, state="retired", changed_at=now - timedelta(days=2)),
    ]
    there = await _restorable(_World(monkeypatch, arm, edges, [seen, hidden]))
    away = await _restorable(_World(monkeypatch, arm, edges, [seen]))
    (counts,) = there[0].values()
    assert (counts.retired, counts.restorable, counts.ids) == (1, 1, (SEEN,))
    assert there == away
    held = _World(monkeypatch, arm, edges, [seen, hidden], holds=True)
    (counts,) = (await _restorable(held))[0].values()
    assert (counts.retired, counts.ids) == (2, (SEEN, HIDDEN))
