"""The condition that judges an active record of `loom.memory_records` by its writer's
memory row at the key (`writer_hidden`), for the reads that serve, list or count active
records (docs/architecture/labels.md). Pure: the condition's text, its values bound in the
caller's parameters."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope

# Each identity, by namespace and key, whose row there the request's label condition
# leaves out: the newest version, of any type and deleted or not, judged after FINAL
# (`/*rows_label*/`) within the names the request reads (`/*rows_key*/`), at the keys a
# read binds (`_AT_KEYS`) and under the identity terms its records pass (both at
# `/*rows_at*/`). A read that binds no key reads every row under those names its terms
# admit: bounding it by the writers and keys of the records there builds a set as large
# as the records, which costs more than the rows it skips.
_HIDDEN_WRITERS = """
    SELECT namespace, memory_key, agent, user_id, session_id
    FROM loom.memory FINAL
    WHERE org = {org:String}
      AND /*rows_key*//*rows_at*/
      AND NOT /*rows_label*/"""
_AT_KEYS = "\n      AND memory_key IN {keys:Array(String)}"


def writer_hidden(
    scope: label_scope.LabelScope,
    params: dict[str, Any],
    *,
    alias: str = "",
    keyed: bool = True,
    row_terms: Sequence[str] = (),
) -> str:
    """The condition that leaves out an active record of `loom.memory_records` (columns
    under the table alias `alias`, '' for none) whose writer's memory row at the key
    `scope` leaves out, its values bound in `params` beside `{org}`, and `{keys}` when
    `keyed` (a read of keys; otherwise every row under the scope's names); '' when
    `scope` leaves out no row of its targets (`LabelScope.narrows`). `row_terms` are terms
    over a memory row's own columns that the writer's row of every record the statement
    keeps passes, its agent, user and session bounds: they prune the rows read by the sort
    key and leave the answer as it is. A record is a typed copy of that row and carries
    the removals the row had when it was written, and a later write of the row alone,
    such as a `memory.set` under the writer's identity, can add one, so the record is
    served only with the row: its newest version, of any type and deleted or not, as a
    Postgres head is judged (`pg_records._hidden`). A record whose writer has no row there
    is judged by its own label alone."""
    if not scope.narrows:
        return ""
    scope = label_scope.without_requested(scope)
    names = label_scope.key_sql(scope, params, prefix="lv", table="loom.memory")
    label = label_scope.namespaces_sql(scope, params, prefix="lh", table="loom.memory")
    at = (_AT_KEYS if keyed else "") + "".join(f"\n      AND {term}" for term in row_terms)
    writers = (
        _HIDDEN_WRITERS.replace("/*rows_at*/", at)
        .replace("/*rows_key*/", names)
        .replace("/*rows_label*/", label)
    )
    col = f"{alias}." if alias else ""
    return (
        f"NOT ({col}status = 'active'\n"
        f"       AND ({col}namespace, {col}memory_key, {col}identity_agent, {col}user_id, "
        f"{col}session_id)\n           IN ({writers}))"
    )
