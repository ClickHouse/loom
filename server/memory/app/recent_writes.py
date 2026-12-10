"""The graph write marks an insert into an entity-graph table sets. `observe_insert` is
registered on the ClickHouse client (`server.core.ch.add_insert_observer`) by
`server/wiring.py`.
"""

from __future__ import annotations

from typing import Any

# The entity-graph tables: an insert into one marks its namespace's graph as written
# (server/memory/app/graph_write_marks.py), which retires the graph walks remembered before it.
GRAPH_TABLES = frozenset(
    {
        "loom.entity_edges",
        "loom.entity_edge_memories",
        "loom.entity_triples",
        "loom.entity_triple_memories",
    }
)


def namespaces_of_rows(table: str, rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """(org, namespace) pairs a graph-table insert touches; empty for other tables or rows
    without both columns. Looks at the first rows only — a bulk insert writes one
    namespace."""
    if table not in GRAPH_TABLES or not rows:
        return set()
    out: set[tuple[str, str]] = set()
    for r in rows[:64]:
        org, ns = r.get("org"), r.get("namespace")
        if org and ns:
            out.add((str(org), str(ns)))
    return out


def observe_insert(table: str, rows: list[dict[str, Any]]) -> None:
    """After a successful insert: note a graph write for the entity-graph tables."""
    graph_namespaces = namespaces_of_rows(table, rows)
    if graph_namespaces:
        from server.memory.app.graph_write_marks import note_write

        for org, ns in graph_namespaces:
            note_write(org, ns)
