"""Confirmed publication under the Postgres authority on a replicated ClickHouse
(`server.core.unconfirmed`): the confirm, one statement through `clusterAllReplicas`
asking every replica the cluster lists what its plain read shows of given rows, and the
sweep of unconfirmed markers.

Each table's block aggregates inside `view()`, so a replica that shows none of the rows
still answers, with an empty list; `skip_unavailable_shards = 0` fails the statement
when a listed replica does not answer, and an answer from fewer replicas than the
listing names confirms nothing. The read is a replica's plain one: no FINAL, no
sequential consistency, no query cache. storage-authority.md, "Confirmed publication".
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import cell_ch, pg, unconfirmed
from server.core.ch import query_tag
from server.core.ch_writes import Partition
from server.core.repo_base import _default_client
from server.observability import pg_pipeline

# system.query_log's log_comment of a confirm.
TAG = "publish.confirm"
# not a setting: the markers a lane's sweep reads and confirms in one statement a pass
SWEEP_ROWS = 1000
# The cluster read's settings, and a plain read on each replica whatever a profile sets.
_SETTINGS = f"{cell_ch.CLUSTER_SQL}, select_sequential_consistency = 0"


class Witness(NamedTuple):
    """A row a confirm looks for: its table, its key (org, namespace, then the table's
    witness columns, `unconfirmed.WITNESS`) as text, and its version."""

    table: str
    key: tuple[str, ...]
    version: int


def witness(table: str, row: Mapping[str, Any]) -> Witness:
    return Witness(
        table,
        (str(row["org"]), str(row["namespace"]), *unconfirmed.witness_of(table, row)),
        unconfirmed.version_of(table, row),
    )


def _parts(
    table: str, rows: Sequence[Mapping[str, Any]], partition: Partition | None
) -> list[list[Witness]]:
    """The rows of one insert into `table` as witnesses, one list per part they land in
    (by `partition`, None for an unpartitioned table), its newest version first: the row
    the part keeps of its key."""
    groups: dict[Hashable, list[Witness]] = {}
    for r in rows:
        groups.setdefault(partition(r) if partition else None, []).append(witness(table, r))
    return [sorted(g, key=lambda w: w.version, reverse=True) for g in groups.values()]


def _value(ch_type: str, text: str) -> Any:
    return int(text) if ch_type.startswith("UInt") else text


async def shown(
    witnesses: Sequence[Witness], found: unconfirmed.Listing, *, ch: Any = None
) -> list[list[int | None]] | None:
    """What each replica's plain read shows of each witness's key: for each witness, the
    newest version each replica holds (None: no row of the key; 0 for a table whose rows
    carry none). None when fewer replicas answered than `found` lists."""
    index: dict[str, dict[tuple[str, ...], int]] = {}
    for w in witnesses:
        keys = index.setdefault(w.table, {})
        keys.setdefault(w.key, len(keys) + 1)
    blocks = []
    params: dict[str, Any] = {"cluster": found.cluster}
    for n, (table, keys) in enumerate(index.items()):
        spec = unconfirmed.WITNESS[table]
        columns = ", ".join(("org", "namespace", *(c for c, _ in spec.columns)))
        types = ("String", "String", *(t for _, t in spec.columns))
        param = f"{{w{n}:Array(Tuple({', '.join(types)}))}}"
        params[f"t{n}"] = table
        params[f"w{n}"] = [
            tuple(_value(t, v) for t, v in zip(types, key, strict=True)) for key in keys
        ]
        version = f"max({spec.version})" if spec.version else "toUInt64(0)"
        blocks.append(
            f"SELECT {{t{n}:String}} AS t, h, seen FROM clusterAllReplicas({{cluster:String}}, "
            "view(SELECT hostName() AS h, groupArray((i, v)) AS seen FROM ("
            f"SELECT indexOf({param}, ({columns})) AS i, {version} AS v FROM loom.{table} "
            f"WHERE ({columns}) IN {param} GROUP BY i)))"
        )
    with query_tag(TAG):
        rows = await (ch or _default_client()).query_all(
            " UNION ALL ".join(blocks) + f" {_SETTINGS}", params
        )
    answers: dict[str, list[dict[int, int]]] = {}
    for r in rows:
        answers.setdefault(str(r["t"]), []).append({int(i): int(v) for i, v in r["seen"]})
    if any(len(answers.get(table, [])) < found.replicas for table in index):
        return None
    return [[a.get(index[w.table][w.key]) for a in answers[w.table]] for w in witnesses]


async def confirm(
    sends: Sequence[tuple[str, Sequence[Mapping[str, Any]]]], found: unconfirmed.Listing
) -> bool:
    """Whether every replica shows every row of these inserts, each (table, rows): one
    witness a part (by the table's partition in `found`), at its own version. A newer
    version of a witness does not prove its part arrived, so where a replica shows one,
    every row of that part is looked for at its version or newer."""
    parts = [p for table, rows in sends for p in _parts(table, rows, found.partitions.get(table))]
    if not parts:
        return True
    seen = await shown([p[0] for p in parts], found)
    if seen is None:
        return False
    again: list[Witness] = []
    for part, versions in zip(parts, seen, strict=True):
        if any(v is None or v < part[0].version for v in versions):
            return False
        if any(v > part[0].version for v in versions if v is not None):
            again += part
    if not again:
        return True
    seen = await shown(again, found)
    return seen is not None and all(
        v is not None and v >= w.version
        for w, versions in zip(again, seen, strict=True)
        for v in versions
    )


async def sweep(found: unconfirmed.Listing, limit: int = SWEEP_ROWS) -> int:
    """Up to `limit` of the oldest markers in one confirm: those whose row every replica
    shows at its version or newer are deleted, and so are those whose row no replica shows
    once the insert bound has passed since the marker (an erased row, or one that never
    landed). Records the markers read and the oldest one's age. Returns how many went."""
    stored = await unconfirmed.oldest(limit)
    pg_pipeline.set_unconfirmed(len(stored), stored[0].age_s if stored else None)
    known = [s for s in stored if s.marker.table in unconfirmed.WITNESS]
    if not known:
        return 0
    marked = [
        Witness(m.table, (m.org, m.namespace, *m.witness), m.version)
        for m in (s.marker for s in known)
    ]
    seen = await shown(marked, found)
    if seen is None:
        return 0
    bound = pg.insert_bound_s()
    gone = [
        s
        for s, w, versions in zip(known, marked, seen, strict=True)
        if all(v is not None and v >= w.version for v in versions)
        or (s.age_s > bound and all(v is None for v in versions))
    ]
    await unconfirmed.delete(gone)
    return len(gone)
