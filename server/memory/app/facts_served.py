"""How facts reads serve the namespace's registered relation names.

Triples keep the verb as the writer stored it. A read serves each stored form the relation
map resolves under its registered name: a row stored under the inverse is served under the
verb's name with its ends swapped, unless one end anchors the read
(`relation_map.serve`), and rows that then state one fact are merged into one row. A walk
serves its edges the same way, in the orientation of the relation it asked for
(`relation_map.edge_reading`). A namespace with no registered verb is served as stored,
row for row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.identity.domain import relation_map
from server.identity.domain.relation_map import Anchor, Forms, RelationMap, stored_form
from server.memory.api.models_facts import FactRow, FactsListInput, SourceRef
from server.memory.domain.graph_quality import lemma_relation
from server.memory.store.graph_support import SOURCE_KEYS

# The rank of a provenance tier, strongest first, as `fact_graph.tier_rank_sql` ranks it.
_TIER_RANK: Final = {"extracted": 0, "facet": 2}
_FLIPPED: Final = {"out": "in", "in": "out"}


def anchor_of(input: FactsListInput) -> Anchor:
    """What anchors a `facts.list`: `entity` wins over `subject` and `object`, as the read
    filters by it alone."""
    if input.entity is not None:
        return "entity"
    if input.subject is not None and input.object is not None:
        return "pair"
    if input.subject is not None or input.object is not None:
        return "side"
    return "none"


def asked_forms(rmap: RelationMap, relation: str | None) -> Forms | None:
    """What `relation=` reads in the map; None for none sent and for a spelling no
    accepted verb holds. Stemmed with `lemma_relation`, not the cached `stored_form`,
    which would keep every spelling a caller sends."""
    return rmap.forms(lemma_relation(relation)) if relation else None


def _stronger(a: str, b: str) -> str:
    """The stronger of two provenance tiers; the first on a tie."""
    return b if _TIER_RANK.get(b, 1) < _TIER_RANK.get(a, 1) else a


def _kept_stored(stored: str, shown: str, rmap: RelationMap) -> str | None:
    """`relation_stored` of a row stored under `stored`, served as `shown`: the stored form
    when the map holds it and it is not the served name's own (an alias's, the inverse's),
    which a reader cannot tell from the name. A form outside the map is served as stored."""
    if stored not in rmap.by_stored or stored == stored_form(shown):
        return None
    return stored


def _served_row(row: FactRow, served: relation_map.Served, rmap: RelationMap) -> FactRow:
    """`row` as `served` names it, with each end's type."""
    update: dict[str, Any] = {
        "subject": served.subject,
        "relation": served.relation,
        "object": served.object,
    }
    if served.swapped:
        update |= {
            "subject_type": row.object_type,
            "object_type": row.subject_type,
            "via_inverse": True,
            "read_from": served.read_from,
        }
    update["relation_stored"] = _kept_stored(row.relation, served.relation, rmap)
    return row.model_copy(update=update)


def _combined(held: FactRow, row: FactRow) -> FactRow:
    """Two served rows of one fact as one: counts summed, the latest sighting and the
    strongest tier, the source keys and sources of both, held first and at most
    `SOURCE_KEYS` as a row read alone, stale only when both are, current only when both
    are, and the first of each optional field that one sets."""
    sources: dict[str, SourceRef] = {ref.memory_key: ref for ref in held.sources}
    for ref in row.sources:
        sources.setdefault(ref.memory_key, ref)
    merged = held.model_copy(
        update={
            "co_occur": held.co_occur + row.co_occur,
            "last_seen": max(held.last_seen, row.last_seen),
            "provenance": _stronger(held.provenance, row.provenance),
            "subject_type": held.subject_type or row.subject_type,
            "object_type": held.object_type or row.object_type,
            "source_keys": list(dict.fromkeys([*held.source_keys, *row.source_keys]))[:SOURCE_KEYS],
            "sources": list(sources.values())[:SOURCE_KEYS],
            "stale": held.stale and row.stale,
            "current": held.current and row.current,
            "not_current_reason": held.not_current_reason or row.not_current_reason,
            "via_inverse": held.via_inverse or row.via_inverse,
            "read_from": held.read_from or row.read_from,
            "relation_stored": held.relation_stored or row.relation_stored,
        }
    )
    merged._stored = tuple(dict.fromkeys((*held._stored, *row._stored)))
    return merged


def serve_rows(
    rows: Sequence[FactRow], rmap: RelationMap, *, asked: Forms | None, anchor: Anchor
) -> list[FactRow]:
    """The stored rows of a `facts.list` read as served (`relation_map.serve`), the rows of
    one served `(subject, relation, object)` merged into the first, in the order read. The
    rows themselves when the map holds no verb."""
    if rmap.identity:
        return list(rows)
    out: dict[tuple[str, str, str], FactRow] = {}
    for row in rows:
        served = relation_map.serve(
            row.relation, row.subject, row.object, rmap, asked=asked, anchor=anchor
        )
        shown = _served_row(row, served, rmap)
        key = (served.subject, served.relation, served.object)
        held = out.get(key)
        out[key] = shown if held is None else _combined(held, shown)
    return list(out.values())


def _merge_edge(held: dict[str, Any], row: Mapping[str, Any]) -> None:
    """Fold `row` into `held`, an edge of the same served pair, relation and direction."""
    held["pair_co_occur"] = int(held.get("pair_co_occur") or 0) + int(row.get("pair_co_occur") or 0)
    if "provenance" in held:
        held["provenance"] = _stronger(str(held["provenance"] or ""), str(row["provenance"] or ""))
    # A bound one observation leaves open is open for the edge, as `_VALIDITY_SQL` reads it.
    for bound, pick in (("valid_from", min), ("valid_to", max)):
        if bound in held:
            ours, theirs = held[bound], row.get(bound)
            held[bound] = None if ours is None or theirs is None else pick(ours, theirs)
    if held.get("degree") is not None or row.get("degree") is not None:
        held["degree"] = max(int(held.get("degree") or 0), int(row.get("degree") or 0))
    held["via_inverse"] = bool(held.get("via_inverse") or row.get("via_inverse"))
    for field in ("read_from", "relation_stored"):
        held[field] = held.get(field) or row.get(field)


def serve_edges(
    rows: Iterable[Mapping[str, Any]],
    asked: Sequence[Forms],
    rmap: RelationMap = relation_map.IDENTITY,
) -> list[dict[str, Any]]:
    """The edges of one hop or path frontier as served: a walk over the relations `asked`
    (their `forms`) serves each in the orientation asked, one over every typed edge each
    stored relation `rmap` holds under its registered name (`relation_map.edge_reading`).
    An edge read the other way has its `direction` flipped, `via_inverse` and `read_from`,
    and the edges of one served `(src, dst, relation, direction)` are merged. Edges with no
    relation, and every edge when nothing is asked and the map holds no verb, as read."""
    if not asked and rmap.identity:
        return [dict(row) for row in rows]
    out: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        edge = dict(row)
        stored = str(edge.get("relation") or "")
        reading = relation_map.edge_reading(stored, rmap, asked) if stored else None
        if reading is not None:
            shown, swap, read_from = reading
            edge["relation"] = shown
            if swap:
                direction = str(edge.get("direction") or "")
                edge["direction"] = _FLIPPED.get(direction, direction)
                edge["via_inverse"] = True
                edge["read_from"] = read_from
            if stored != stored_form(shown):
                edge["relation_stored"] = stored
        key = (
            str(edge["src"]),
            str(edge["dst"]),
            str(edge.get("relation") or ""),
            str(edge.get("direction") or ""),
        )
        held = out.get(key)
        if held is None:
            out[key] = edge
        else:
            _merge_edge(held, edge)
    return list(out.values())
