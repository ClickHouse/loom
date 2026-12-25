"""The decision filter's own statement: which of a page's decision rows pass it, judged on
their stored rows (`server/memory/domain/decision_filters.py`)."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.decision_filters import DecisionFilter, filter_sql

# (agent, user_id, session_id, memory_key) of a row of one namespace.
RowKey = tuple[str, str, str, str]


async def passing(
    org: str,
    namespace: str,
    f: DecisionFilter,
    keys: Collection[RowKey],
    *,
    ch: _CHClient | None = None,
) -> set[RowKey]:
    """The rows among `keys`, each the writer's identity and key of a row of `namespace`,
    whose stored newest version passes `f`; one statement a slice of keys."""
    if not keys:
        return set()
    params: dict[str, Any] = {"org": org, "ns": namespace, "keys": sorted(set(keys))}
    where = filter_sql(f, params, names="namespace = {ns:String}")
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND (agent, user_id, session_id, memory_key)
                IN {{keys:Array(Tuple(String, String, String, String))}}
        WHERE {" AND ".join(where) or "1"}""",
        params,
        "keys",
    )
    return {
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
        for r in rows
    }
