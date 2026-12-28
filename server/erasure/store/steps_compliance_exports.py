"""Erasure statements of `loom.compliance_exports`: one row per evidence pack export (ids,
the window, sections, sizes and the manifest's digest) and the principal that exported
it. A user's name is blanked on the exports they made; the export itself stays, so the
org's record of what was exported and when stays whole. No row names a namespace: an org's
deletion takes them with the org's other rows."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.ch import own_write_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import label_actors
from server.erasure.store.steps_principals import NEW_VERSION, rewrite_live_rows

TABLE = "loom.compliance_exports"
# `actor` is stored case-folded, as `label_actors` spells the user's principals.
_NAMED = "actor IN {actors:Array(String)}"
# A version naming the user below its export's live version.
_REPLACED = (
    f"{_NAMED} AND arrayExists(k -> k.1 = export_id AND version < k.2, "
    "{live:Array(Tuple(String, UInt64))})"
)


async def blank_by_user(org: str, spellings: Sequence[str], *, ch: _CHClient | None = None) -> int:
    """Rewrite the live export rows naming the user with no name, then delete each version
    that still names them below its export's live version, read after the rewrite: one not
    merged away yet would otherwise keep the name. Each bound is read from its export's
    rows, so a re-run binds the same values and finds its own pending mutation. The rows
    rewritten and deleted."""
    client = ch or _default_client()
    params = {"org": org, "actors": label_actors(spellings)}
    n = await rewrite_live_rows(
        TABLE,
        f"org = {{org:String}} AND {_NAMED}",
        f"'' AS actor, {NEW_VERSION} AS version",
        params,
        client,
    )
    with own_write_reads():
        rows = await client.query_all(
            f"SELECT export_id, max(version) AS version FROM {TABLE} "
            "WHERE org = {org:String} "
            "GROUP BY export_id HAVING countIf(actor IN {actors:Array(String)}) > 0",
            params=params,
        )
    live = sorted((str(r["export_id"]), int(r["version"])) for r in rows)
    for part in chunks(live):
        n += await delete_scoped(
            TABLE,
            org=org,
            scope_where=_REPLACED,
            params={"actors": params["actors"], "live": part},
            ch=client,
        )
    return n
