"""The rows an older build's erasure stamped where an erasure now deletes them.

An older build erased a scope that did not ask for `purge`, and every single namespace,
by stamping its rows: `tombstoned_at`, or `superseded_at` on a document and
`doc_superseded_at` on its chunks, so their content stayed in the tables.
`loom erasure-re-verify --purge` counts and deletes, in the tables the census counts,
the rows of a completed saga's scope stamped at or before its census: what that saga
hid. A row written since, served or stamped later, is not the saga's and stays.
Postgres needs nothing: its steps always deleted.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store import census, steps_memory
from server.erasure.store.mutations import delete_scoped, namespaces_of, ns_list_predicate
from server.erasure.store.predicates import (
    CHUNK_KEYS_IN,
    CONFLICT_RECORD_IDS_IN,
    CONSOLIDATED_IN,
    NS_EQ,
    PARENT_KEYS_IN,
    RECORD_IDS_IN,
    SUMMARY_CHUNKS_IN,
    UID,
    USER_RECORDS_SUBQ,
)
from server.erasure.store.scope_reads import (
    consolidated_slices,
    slices_or_one_empty,
    user_key_pairs,
    user_summary_rows,
)

_TOMBSTONED = "tombstoned_at <= {cut:DateTime}"
# A row stamped by `{cut}`, per table an older build's erasure stamped. A document whose
# original is not erased yet stays, as a read still serves it. In delete order: what the
# user scope finds through another table's rows goes before them, `loom.memory` last.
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
        _TOMBSTONED,
    ),
    "loom.chunks": "doc_superseded_at <= {cut:DateTime}",
    "loom.documents": (
        "superseded_at <= {cut:DateTime} AND (blob_path = '' OR blob_erased_at IS NOT NULL)"
    ),
    "loom.memory": _TOMBSTONED,
}

_Slices = list[tuple[str, dict[str, Any]]]


def _scope_params(scope_type: str, scope_value: str | Sequence[str]) -> dict[str, Any]:
    if scope_type == "namespace":
        return {"ns": namespaces_of(scope_value)}
    return {"uid": str(scope_value)}


async def count_stamped(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    before: datetime,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Per table in `STAMPED` the census counts in the scope, its rows stamped at or
    before `before`, found by the census predicate."""
    ch = ch or _default_client()
    params = {"org": org, "cut": before, **_scope_params(scope_type, scope_value)}
    out: dict[str, int] = {}
    for table, stamped in STAMPED.items():
        pred = census.scope_predicate(table, scope_type)
        if pred is None:
            continue
        if scope_type == "namespace":
            pred = ns_list_predicate(pred)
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
    """Delete what `count_stamped` counts. A user's rows are bound by the keys and record
    ids read first, as their step binds them: a mutation takes no subquery. Returns the
    rows deleted."""
    ch = ch or _default_client()
    if scope_type == "namespace":
        scopes = {t: [(NS_EQ, {"ns": namespaces_of(scope_value)})] for t in STAMPED}
    else:
        user_id = str(scope_value)
        scopes = await _user_scopes(org, user_id, ch=ch)
        await steps_memory.supersede_replaced_by_user(org, user_id, stamped_before=before, ch=ch)
    total = 0
    for table, slices in scopes.items():
        for where, params in slices:
            total += await delete_scoped(
                table,
                org=org,
                scope_where=f"{where} AND {STAMPED[table]}",
                params={**params, "cut": before},
                ch=ch,
            )
    return total


async def _user_scopes(org: str, user_id: str, *, ch: _CHClient) -> dict[str, _Slices]:
    """Per table in `STAMPED` the user scope counts, in `STAMPED`'s order, the bound
    form of its census predicate, a slice at a time."""
    uid = {"uid": user_id}
    pairs = await user_key_pairs(org, user_id, ch=ch)
    identities = (await user_summary_rows(org, user_id, ch=ch)).identities
    # a legacy '-' chunk at a summary's key is the summary's too, as the census counts it
    legacy = {(ns, agent, "-", key) for ns, agent, _, key in identities}
    records = await ch.query_all(
        f"SELECT DISTINCT toString(record_id) AS id FROM {USER_RECORDS_SUBQ}",
        params={"org": org, **uid},
    )
    ids = sorted(str(r["id"]) for r in records)
    by_keys: _Slices = [(PARENT_KEYS_IN, {"keys": part}) for part in chunks(pairs)]
    bound: dict[str, _Slices] = {
        "loom.memory": [(UID, uid)]
        + [(CONSOLIDATED_IN, p) for p in await consolidated_slices(org, user_id, ch=ch)],
        "loom.memory_chunks": [
            (CHUNK_KEYS_IN, {**uid, "keys": part}) for part in slices_or_one_empty(pairs)
        ]
        + [(SUMMARY_CHUNKS_IN, {"rows": p}) for p in chunks(sorted(set(identities) | legacy))],
        "loom.memory_belief_sources": by_keys,
        "loom.memory_chunk_sources": by_keys,
        "loom.memory_record_fields": [(RECORD_IDS_IN, {"ids": p}) for p in chunks(ids)],
        "loom.memory_record_conflicts": [(CONFLICT_RECORD_IDS_IN, {"ids": p}) for p in chunks(ids)],
    }
    return {
        t: bound.get(t, [(UID, uid)])
        for t in STAMPED
        if census.scope_predicate(t, "user_id") is not None
    }


def owner_steps(scope_type: str) -> set[str]:
    """The saga steps that own a table in `STAMPED` in a scope (namespace|user_id): the
    steps an older build's saga ran as a stamp."""
    owned = census.step_owners(scope_type)
    return {step for step, tables in owned.items() if STAMPED.keys() & set(tables)}
