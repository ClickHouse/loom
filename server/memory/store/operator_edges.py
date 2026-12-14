"""Reads over `loom.operator_edges` for the bundle and for upstream notes.

The table is `ReplacingMergeTree(created_at)` keyed
`(org, namespace, from_key, to_key, relation)`, so a namespace's live edges
are one keyed range read, and the same tuple is the keyset cursor. The
`memory.export_evidence kind=edges` handler reads through here. The writers
(`memory.link`, the digest chain, trajectory notes) insert in their own modules.

The table is partitioned by the month of `created_at`, and `FINAL` merges one
partition's rows only: an edge written again in a later month keeps a row in each.
The watched-edge reads (`counted_edges`, `edges_into`, `watched_edge_rows`) therefore
read the tombstones too and keep each edge's newest row, so a re-link or a tombstone in
another month reads as the last write.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.upstream import WATCHED, Edge

EDGE_COLS = "from_key, to_key, relation, confidence, explanation, created_at"


async def list_live(
    org: str,
    namespace: str,
    *,
    limit: int,
    after: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` live edges of the namespace ordered by the table key,
    starting strictly after the `(from_key, to_key, relation)` cursor."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    where = ["org = {org:String}", "namespace = {ns:String}", "tombstoned_at IS NULL"]
    if after is not None:
        where.append(
            "(from_key, to_key, relation) > ({c_from:String}, {c_to:String}, {c_rel:String})"
        )
        params["c_from"], params["c_to"], params["c_rel"] = after
    return await ch.query_all(
        f"""
        SELECT {EDGE_COLS}
        FROM loom.operator_edges FINAL
        WHERE {" AND ".join(where)}
        ORDER BY from_key ASC, to_key ASC, relation ASC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The watched edges out of a key list, a primary-key range per `from_key`. Under FINAL a
# tombstone and a re-link in one second read as the last insert; `argMax` would skip a
# NULL `tombstoned_at`.
_WATCHED_EDGES_SQL = """
        SELECT from_key, to_key, relation, created_at, author, run_id, tombstoned_at
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND from_key IN {keys:Array(String)}
          AND relation IN {watched:Array(String)}
        """


def _newest(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each edge's newest row."""
    newest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in rows:
        key = (str(r["from_key"]), str(r["to_key"]), str(r["relation"]))
        if key not in newest or r["created_at"] >= newest[key]["created_at"]:
            newest[key] = r
    return list(newest.values())


def as_edge(r: dict[str, Any]) -> Edge:
    """An `operator_edges` row as the upstream rule reads it."""
    return Edge(
        from_key=str(r["from_key"]),
        to_key=str(r["to_key"]),
        relation=str(r["relation"]),
        written_at=as_aware_utc(r["created_at"]),
        author=str(r["author"] or ""),
        run_id=str(r["run_id"] or "-"),
        tombstoned=r["tombstoned_at"] is not None,
    )


async def counted_edges(
    org: str, namespace: str, from_keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[Edge]:
    """The live `depends_on` and `derived_from` edges out of `from_keys`, each as its newest
    row; a run reflection's included (`upstream.counted` tells it apart)."""
    if not from_keys:
        return []
    params = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(from_keys)),
        "watched": sorted(WATCHED),
    }
    rows = await query_all_sliced(ch or _default_client(), _WATCHED_EDGES_SQL, params, "keys")
    return [e for e in map(as_edge, _newest(rows)) if not e.tombstoned]


# The watched edges into a key list: `to_key` has a bloom filter index.
_EDGES_INTO_SQL = """
        SELECT from_key, to_key, relation, created_at, author, run_id, tombstoned_at
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND to_key IN {keys:Array(String)}
          AND relation IN {watched:Array(String)}
        """


async def edges_into(
    org: str, namespace: str, to_keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[Edge]:
    """The live `depends_on` and `derived_from` edges into `to_keys`, each as its newest
    row; a run reflection's included (`upstream.counted` tells it apart)."""
    if not to_keys:
        return []
    params = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(to_keys)),
        "watched": sorted(WATCHED),
    }
    rows = await query_all_sliced(ch or _default_client(), _EDGES_INTO_SQL, params, "keys")
    return [e for e in map(as_edge, _newest(rows)) if not e.tombstoned]


# Every stored column of the watched edges out of one key, for an edge write that copies a
# stored edge (a re-affirm, a re-point, a move).
_WATCHED_EDGE_ROWS_SQL = """
        SELECT from_key, to_key, relation, label, explanation, evidence, confidence, weight,
               author, run_id, created_at, tombstoned_at
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND from_key = {key:String}
          AND relation IN {watched:Array(String)}
        """


async def watched_edge_rows(
    org: str, namespace: str, from_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest row of each `depends_on` and `derived_from` edge out of `from_key`, with
    every stored column, tombstones included."""
    params = {"org": org, "ns": namespace, "key": from_key, "watched": sorted(WATCHED)}
    rows = await (ch or _default_client()).query_all(_WATCHED_EDGE_ROWS_SQL, params=params)
    return _newest(rows)
