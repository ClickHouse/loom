"""The conditions that judge a record of `loom.memory_records` by its writer's memory row
at the key: by that row's label (`writer_hidden`), for the reads that serve, list or count
active records (docs/architecture/labels.md), and by whether any version of the row is
`high` (`writer_high`), for memory.record.query, memory.record.history,
memory.record.conflicts and the search records leg (docs/architecture/security.md,
Sensitivity). Pure: the condition's text, its values bound in the caller's parameters."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope, naming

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


# Each writer (agent, user and session) and key whose memory row is labelled `high` in a
# version stored under the namespace or its derived shadow (`{high_names}`): live or
# deleted, earlier or later, under any memory id, so no FINAL. No skip index reads
# `sensitivity`, so the test comes first (`PREWHERE`) and the key columns are read for the
# versions that pass it. `/*high_at*/` names the writers and keys a statement asks of,
# which with those names complete the table's sort key up to the version: the read is
# then a keyed one, and the `sensitivity` test reads the granules the key leaves.
_HIGH_WRITERS = """
    SELECT agent, user_id, session_id, memory_key
    FROM loom.memory_versions
    PREWHERE sensitivity = 'high'
    WHERE org = {org:String}
      AND namespace IN {high_names:Array(String)}/*high_at*/"""


def high_writers_sql(terms: Sequence[str] = ()) -> str:
    """`_HIGH_WRITERS` with `terms` at its `/*high_at*/` place, each a condition over a
    version's own columns, added with `AND`: the one text of the test for a `high`
    version, which `writer_high` puts in a record read's statement and
    `reads.high_identity_keys` sends for the writers and keys it names. A caller binds
    `{org}`, `{high_names}` (`naming.key_names`) and what its terms name."""
    return _HIGH_WRITERS.replace("/*high_at*/", "".join(f"\n      AND {term}" for term in terms))


def writer_high(
    namespace: str,
    params: dict[str, Any],
    *,
    alias: str = "",
    writers: str = "",
    row_terms: Sequence[str] = (),
) -> str:
    """The condition that holds of a record of `namespace` (columns `identity_agent`,
    `user_id`, `session_id` and `memory_key` under the table alias `alias`, '' for none)
    whose writer's memory row at the key is `high` in any version, its names bound in
    `params` beside `{org}`. The reads that take it (memory.record.query,
    memory.record.history, memory.record.conflicts and the search records leg) serve no
    such record, whatever its status and whatever the request's label scope reads: a
    typed record holds the fields of the row it is written for, and the row's own reads
    leave a `high` row out or audit it. Every version counts that is stored under the
    namespace or its derived shadow, the two names a key is held under
    (`naming.key_names`). `writers` is a subquery of the (agent, user_id, session_id,
    memory_key) a statement asks of, the writers of the records at the key or of the ids
    it names: the versions are then read by the table's sort key. With none, every
    version under the two names is tested. `row_terms` are terms over a version's own
    columns that the writer's row of every record the statement keeps passes, as
    `writer_hidden` takes them. A record with no key, or whose writer has no row at the
    key, has no row to be `high`."""
    params["high_names"] = naming.key_names(namespace)
    asked = [f"(agent, user_id, session_id, memory_key) IN ({writers})"] if writers else []
    col = f"{alias}." if alias else ""
    return (
        f"({col}memory_key != '' AND ({col}identity_agent, {col}user_id, {col}session_id, "
        f"{col}memory_key)\n       IN ({high_writers_sql([*asked, *row_terms])}))"
    )
