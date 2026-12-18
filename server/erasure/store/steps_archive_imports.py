"""Erasure statements of `loom.knowledge_source_archive_imports`: a chat source's archive
import jobs (ids, counts, channel ids and names, part hashes) and the decisions people
made on them (the deciding principal). A namespace's rows go with it. A user's name is
blanked on the decisions they made; the decision itself stays, so a confirmed job still
reads confirmed. Job rows name no person."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ, label_actors
from server.erasure.store.steps_principals import NEW_VERSION, rewrite_live_rows

TABLE = "loom.knowledge_source_archive_imports"
# `decided_by` is stored case-folded, as `label_actors` spells the user's principals.
_NAMED = "row_kind != 'job' AND decided_by IN {actors:Array(String)}"
# The server's clock as a version: the writers version from it (`versions.next_version`).
_CLOCK = "SELECT toUInt64(toUnixTimestamp64Nano(now64(9))) AS v"


async def delete_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Delete every row of the namespace (or namespaces). The rows deleted."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


async def blank_by_user(org: str, spellings: Sequence[str], *, ch: _CHClient | None = None) -> int:
    """Rewrite the live decision rows naming the user with no name (`created_at` kept, so
    no job's state moves), then delete the older versions that still name them: one not
    merged away yet would otherwise keep the name. Only versions written before the
    rewrite go, so a decision the user makes meanwhile stays whole. The rows rewritten and
    deleted."""
    client = ch or _default_client()
    actors = label_actors(spellings)
    clock = await client.query_one(_CLOCK)
    cut = int((clock or {}).get("v") or 0)
    n = await rewrite_live_rows(
        TABLE,
        f"org = {{org:String}} AND {_NAMED}",
        f"'' AS decided_by, {NEW_VERSION} AS version",
        {"org": org, "actors": actors},
        client,
    )
    return n + await delete_scoped(
        TABLE,
        org=org,
        scope_where=f"{_NAMED} AND version < {{cut:UInt64}}",
        params={"actors": actors, "cut": cut},
        ch=client,
    )
