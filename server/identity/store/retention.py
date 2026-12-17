"""Reads of the retention a namespace and its org set, keyed, for the row stamps.

Both tables lead their sort key with org, so each read selects by primary key. A key
list is bound in chunks that fit one form field (`server/core/ch_params.py`). Under the
Postgres authority both are Postgres tables (`server.core.pg_registry`,
`server.core.pg_org_retention`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from server.core import mode_steps, pg, pg_org_retention, pg_registry
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client

# A read just after a change on another replica still sees it (SharedMergeTree, one
# server); `ops.doctor`'s replica_consistency line names the clusters where it may not.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


async def namespace_days(
    keys: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[int, int]]:
    """(retention_days, warm_days) of each registered (org, namespace) among `keys`:
    the Postgres head's under the Postgres authority, which a stamp must not read behind."""
    out: dict[tuple[str, str], tuple[int, int]] = {}
    if pg.enabled():
        stored = [k for k in keys if not pg.unstorable(k)]  # the head holds no such name
        rows = await pg_registry.select(
            ("org", "namespace", "retention_days", "warm_days"),
            "(org, namespace) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
            [k[0] for k in stored],
            [k[1] for k in stored],
        )
        return {
            (str(r["org"]), str(r["namespace"])): (r["retention_days"], r["warm_days"])
            for r in rows
        }
    ch = ch or _default_client()
    for chunk in chunks(keys):
        rows = await ch.query_all(
            "SELECT org, namespace, retention_days, warm_days FROM loom.namespaces FINAL"
            " WHERE (org, namespace) IN {keys:Array(Tuple(String, String))}" + _SEQUENTIAL,
            params={"keys": chunk},
        )
        for r in rows:
            out[(str(r["org"]), str(r["namespace"]))] = (
                int(r["retention_days"] or 0),
                int(r["warm_days"] or 0),
            )
    return out


async def org_days(orgs: list[str], *, ch: _CHClient | None = None) -> dict[str, int]:
    """The default retention_days of each of `orgs` that set one."""
    if pg.enabled():
        return await pg_org_retention.days(orgs)
    ch = ch or _default_client()
    out: dict[str, int] = {}
    for chunk in chunks(orgs):
        rows = await ch.query_all(
            "SELECT org, retention_days FROM loom.org_retention FINAL"
            " WHERE org IN {orgs:Array(String)}" + _SEQUENTIAL,
            params={"orgs": chunk},
        )
        out.update({str(r["org"]): int(r["retention_days"] or 0) for r in rows})
    return out


async def org_row(org: str, *, ch: _CHClient | None = None) -> dict[str, Any] | None:
    """The org's default retention row; None when it was never set."""
    if pg.enabled():
        return await pg_org_retention.row(org)
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT retention_days, retention_changed_at, retention_lowered_at,"
        " retention_lengthened_at, updated_by, updated_at"
        " FROM loom.org_retention FINAL WHERE org = {org:String} LIMIT 1" + _SEQUENTIAL,
        params={"org": org},
    )
    return row


async def insert_org_row(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write the org's default, committed before it returns (the next read must see it)."""
    if pg.enabled():
        await pg_org_retention.write(row)
        return
    ch = ch or _default_client()
    await ch.insert(
        "loom.org_retention", [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
    )


_COPY_PAGE = 1000  # not a setting: orgs a page of the one-time copy reads and inserts


def copy_step(ch: Any, retired: Callable[[list[str]], Awaitable[list[str]]]) -> mode_steps.Step:
    """Under the Postgres authority, the upgrade's one-time step that copies each org's
    default into the Postgres table a page at a time in org order, leaving a row already
    copied as it is (`pg_org_retention.copy_rows`). It leaves out the orgs `retired` names
    among a page's, those deleting or deleted: their names are never used again, and their
    deletion takes the ClickHouse rows. No erasure saga reaches the table, which holds no
    memory content, so no saga's scope is left out. The ClickHouse table is left as it was,
    read by nothing under Postgres."""

    async def page(after: Any) -> mode_steps.Page:
        params: dict[str, Any] = {"n": _COPY_PAGE}
        where = ""
        if after is not None:
            params["after"] = after
            where = "WHERE org > {after:String} "
        found = await ch.query_all(
            "SELECT org, retention_days, retention_changed_at, retention_lowered_at,"
            " retention_lengthened_at, updated_by, updated_at, version"
            f" FROM loom.org_retention FINAL {where}ORDER BY org LIMIT {{n:UInt32}}",
            params=params,
        )
        if not found:
            return mode_steps.Page(None, None)
        gone = set(await retired(sorted({str(r["org"]) for r in found})))
        kept = [r for r in found if str(r["org"]) not in gone]

        async def insert(conn: Any) -> int:
            return await pg_org_retention.copy_rows(conn, kept)

        last = str(found[-1]["org"]) if len(found) == _COPY_PAGE else None
        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)
