"""The one-statement fill of a namespace's Matryoshka-prefix twin from its
served rows, and the purge of the twin rows FINAL no longer serves (see
`server.code.domain.index.prefix_twin`)."""

from __future__ import annotations

from typing import Any

from server.code.domain.index.prefix_twin import TWIN_COLUMNS
from server.code.store.index.base import CodeRepoBase
from server.core.vectors.code_tables import code_vector_table, mapping
from server.core.vectors.prefix import parse_prefix_label


def fill_sql(table: str, dim: int) -> str:
    """The one-statement fill of a namespace's twin from its served rows:
    live, embedded rows not yet in the twin, projected inside ClickHouse.
    The column list and the select list have the same arity; no select
    expression is aliased to a column name (a `... AS embedding_model` would
    shadow the column in WHERE and select nothing)."""
    cols = ", ".join(TWIN_COLUMNS)
    return f"""INSERT INTO {table} ({cols})
SELECT org, namespace, {{label:String}}, path, chunk_id, scope, kind, start_line, end_line,
       CAST(if(L2Norm(head) = 0, head, arrayMap(x -> x / L2Norm(head), head)) AS Array(BFloat16)),
       toUInt16({{dim:UInt16}}), indexed_commit, tombstoned_at, created_at, version
FROM (
    SELECT org, namespace, path, chunk_id, scope, kind, start_line, end_line,
           indexed_commit, tombstoned_at, created_at, version,
           arraySlice(CAST(embedding AS Array(Float32)), 1, {{dim:UInt16}}) AS head
    FROM loom.code_chunks FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND embedding_model = {{base:String}} AND embedding_dim > 0
      AND tombstoned_at IS NULL
      AND (path, chunk_id) NOT IN (
          SELECT path, chunk_id FROM {table} FINAL
          WHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND embedding_model = {{label:String}} AND tombstoned_at IS NULL
      )
)"""


_NAMESPACE = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {label:String}"


def weight_sql(table: str) -> str:
    """The rows of one namespace's twin and its live keys, which a purge compares: the
    count reads the key columns, the live keys `version` and `tombstoned_at` as well."""
    return f"""SELECT
    (SELECT count() FROM {table} WHERE {_NAMESPACE}) AS rows,
    (SELECT count() FROM {table} FINAL WHERE {_NAMESPACE} AND tombstoned_at IS NULL) AS live"""


def purge_sql(table: str) -> tuple[str, str]:
    """The two statements of a purge of one namespace's twin, in the order they run: a
    copy of each live key whose newest row is at or below the version `cutoff`, at
    version `cutoff + 1`, then the delete of every row at or below `cutoff`. What is
    left is one row per live key and the rows written since `cutoff`, which FINAL
    answers as it did.

    The delete's predicate is constant, so replicated engines accept it: they refuse a
    mutation whose predicate reads a table. The copy lands before the delete, so no live
    key loses its row. A dropped key goes with the delete, and until every part has
    taken it, an older live version in a part not yet masked may show in the
    shortlist, which the rerank drops as it re-reads each key on `loom.code_chunks`.
    `lightweight_deletes_sync = 0` returns once the delete is queued."""
    cols = ", ".join(TWIN_COLUMNS)
    select = ", ".join("{cutoff:UInt64} + 1" if c == "version" else c for c in TWIN_COLUMNS)
    copy = f"""INSERT INTO {table} ({cols})
SELECT {select}
FROM {table} FINAL
WHERE {_NAMESPACE} AND version <= {{cutoff:UInt64}} AND tombstoned_at IS NULL"""
    delete = f"""DELETE FROM {table}
WHERE {_NAMESPACE} AND version <= {{cutoff:UInt64}}
SETTINGS lightweight_deletes_sync = 0"""
    return copy, delete


class PrefixTwinMixin(CodeRepoBase):
    async def purge_twin(
        self, org: str, ns: str, label: str, cutoff: int, min_ratio: float
    ) -> bool:
        """Purge `label`'s twin rows of one namespace up to the version `cutoff`
        (`purge_sql`) when its rows reach `min_ratio` times its live keys. Returns
        whether it purged. Raises when the label is not a configured prefix twin."""
        if not is_prefix_twin(label):
            raise ValueError(f"{label!r} is not a configured prefix twin (LOOM_CODE_VECTOR_TABLES)")
        table = code_vector_table(label)
        params = {"org": org, "ns": ns, "label": label, "cutoff": cutoff}
        weight = await self._ch.query_one(weight_sql(table), params)
        if weight is None or int(weight["rows"]) < min_ratio * max(int(weight["live"]), 1):
            return False
        copy, delete = purge_sql(table)
        # No token: a retry selects again, and a token would drop its first blocks as
        # the cut attempt's, whatever rows they hold, and the delete would take theirs.
        await self._fenced_execute(copy, params, dedup=False)
        await self._fenced_execute(delete, params)
        return True


def is_prefix_twin(label: str) -> bool:
    """Whether `label` names a configured prefix twin (LOOM_CODE_VECTOR_TABLES)."""
    return parse_prefix_label(label) is not None and label in mapping()


async def fill_twin(ch: Any, org: str, ns: str, label: str) -> int:
    """Fill `label`'s twin for one namespace; returns the twin's live row
    count afterwards. Raises when the label is not a configured prefix twin."""
    parsed = parse_prefix_label(label)
    if parsed is None or label not in mapping():
        raise ValueError(f"{label!r} is not a configured prefix twin (LOOM_CODE_VECTOR_TABLES)")
    dim, base = parsed
    table = code_vector_table(label)
    params = {"org": org, "ns": ns, "label": label, "base": base, "dim": dim}
    await ch.execute(fill_sql(table, dim), params)
    row = await ch.query_one(
        f"""
        SELECT count() AS n FROM {table} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND embedding_model = {{label:String}} AND embedding_dim > 0
          AND tombstoned_at IS NULL
        """,
        params,
    )
    return int(row["n"]) if row else 0
