"""The rows an older build's erasure stamped where an erasure now deletes them.

An older build erased a scope that did not ask for `purge`, and every single namespace,
by stamping its rows: `tombstoned_at`, or `superseded_at` on a document and
`doc_superseded_at` on its chunks, so their content stayed in the tables.
`loom erasure-re-verify --purge` counts and deletes the rows of a completed saga's scope
stamped at or before its census: what that saga hid. A row written since, served or
stamped later, is not the saga's and stays. A namespace's rows are found by the census's
predicates. A user's are deleted by the user steps themselves, each limited to the rows
tombstoned at or before the census, and so reach what the census does not count in a
user's scope but the saga stamped: the shared copies promoted from the user's memories or
from a summary of them, and the search rows of those copies and of the summaries. Postgres
needs nothing: its steps always deleted.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.erasure.store import census, steps_graph, steps_ledgers, steps_memory
from server.erasure.store.mutations import (
    TOMBSTONED_BY,
    delete_scoped,
    namespaces_of,
    ns_list_predicate,
)
from server.erasure.store.predicates import (
    NS_EQ,
    UID,
    USER_PROMOTED,
    USER_SHARED_COPY_ROWS,
    USER_SUMMARIES,
)

# A row stamped by `{cut}`, per table an older build's erasure stamped, `loom.memory` last.
STAMPED: dict[str, str] = {
    **dict.fromkeys(
        (
            "loom.shared",
            "loom.memory_embeddings",
            "loom.working_memory",
            "loom.memory_chunks",
            "loom.memory_belief_sources",
            "loom.memory_chunk_sources",
            "loom.session_summaries",
            "loom.entity_summaries",
            "loom.memory_record_fields",
            "loom.memory_record_conflicts",
            "loom.memory_records",
            "loom.conversations",
            "loom.conversation_threads",
            "loom.conversation_embeddings",
            "loom.context_blobs",
            "loom.operator_edges",
            "loom.conflict_allowlist",
            "loom.memory_categories",
        ),
        TOMBSTONED_BY,
    ),
    "loom.chunks": "doc_superseded_at <= {cut:DateTime}",
    "loom.documents": "superseded_at <= {cut:DateTime}",
    "loom.memory": TOMBSTONED_BY,
}

# The user-scope count where a user saga stamped more than the census counts: the shared
# copies of the user, and the search rows of those copies and of the summaries built from
# the user's memories. The read forms of what the steps below bind.
_USER_PREDICATES = {
    "loom.shared": USER_PROMOTED,
    "loom.memory_embeddings": f"({UID} OR {USER_SUMMARIES} OR {USER_SHARED_COPY_ROWS})",
}

# The user steps that delete a table in `STAMPED`. What a step finds through another table's
# rows goes before those rows: the shared copies' search rows before the copies, and
# `loom.memory`, which the others read the user's keys and summaries from, last.
_USER_STEPS: tuple[Callable[..., Awaitable[int]], ...] = (
    steps_memory.delete_shared_embeddings_by_user,
    steps_memory.delete_shared_by_user,
    steps_memory.delete_embeddings_by_user,
    steps_graph.delete_summary_embeddings_by_user,
    steps_memory.delete_working_memory_by_user,
    steps_memory.delete_memory_chunks_by_user,
    steps_graph.delete_source_links_by_user,
    steps_graph.delete_summaries_by_user,
    steps_graph.delete_records_by_user,
    steps_ledgers.delete_conversations_by_user,
    steps_ledgers.delete_context_blobs_by_user,
)
# A user's knowledge, by the user as its steps find it, each stamped in its own column.
_USER_DOCUMENT_TABLES = ("loom.chunks", "loom.documents")


def _predicate(table: str, scope_type: str) -> str | None:
    """The rows of `table` a scope (namespace|user_id) counts; None when it counts none."""
    if scope_type == "namespace":
        pred = census.scope_predicate(table, "namespace")
        return ns_list_predicate(pred) if pred else None
    return _USER_PREDICATES.get(table) or census.scope_predicate(table, "user_id")


async def count_stamped(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    before: datetime,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Per table in `STAMPED` the scope reaches, its rows stamped at or before `before`."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "cut": before}
    if scope_type == "namespace":
        params["ns"] = namespaces_of(scope_value)
    else:
        params["uid"] = str(scope_value)
    out: dict[str, int] = {}
    for table, stamped in STAMPED.items():
        pred = _predicate(table, scope_type)
        if pred is None:
            continue
        row = await ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {pred} AND {stamped}",
            params=params,
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


async def delete_stamped(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    before: datetime,
    ch: _CHClient | None = None,
) -> int:
    """Delete what `count_stamped` counts. Returns the rows deleted."""
    ch = ch or _default_client()
    if scope_type != "namespace":
        return await _delete_user_stamped(org, str(scope_value), before=before, ch=ch)
    total = 0
    for table, stamped in STAMPED.items():
        total += await delete_scoped(
            table,
            org=org,
            scope_where=f"{NS_EQ} AND {stamped}",
            params={"ns": namespaces_of(scope_value), "cut": before},
            ch=ch,
        )
    return total


async def _delete_user_stamped(org: str, user_id: str, *, before: datetime, ch: _CHClient) -> int:
    """A user's rows tombstoned by `before`, deleted by the steps that bind them (a
    mutation takes no subquery), then the documents and chunks the user stamped by then."""
    total = 0
    for step in _USER_STEPS:
        total += await step(org, user_id, tombstoned_by=before, ch=ch)
    await steps_memory.supersede_replaced_by_user(org, user_id, stamped_before=before, ch=ch)
    for table in _USER_DOCUMENT_TABLES:
        total += await delete_scoped(
            table,
            org=org,
            scope_where=f"{UID} AND {STAMPED[table]}",
            params={"uid": user_id, "cut": before},
            ch=ch,
        )
    return total + await steps_graph.delete_memory_by_user(
        org, user_id, tombstoned_by=before, ch=ch
    )


def may_have_tombstoned(row: Mapping[str, Any], *, completed: bool) -> bool:
    """Whether an older build may have tombstoned, rather than deleted, the rows of the
    saga a ledger row records. Every saga this build runs deletes and records `purge`
    true. An older build recorded false where it tombstoned, except before the ledger
    kept a census: a single namespace's saga then recorded the `purge` asked for,
    tombstoned anyway and completed with no census."""
    if not row.get("purge"):
        return True
    return completed and row.get("scope_type") == "namespace" and not row.get("census")


def owner_steps(scope_type: str) -> set[str]:
    """The saga steps that own a table in `STAMPED` in a scope (namespace|user_id): the
    steps an older build's saga ran as a stamp."""
    owned = census.step_owners(scope_type)
    return {step for step, tables in owned.items() if STAMPED.keys() & set(tables)}
