"""Every statement over loom.knowledge_reports.

A ReplacingMergeTree(version) sorted by (org, namespace, report_id): submit writes
version 1 and each change the next version of the whole row, so a read takes the latest
with FINAL. Every read filters on the (org, namespace) prefix.
"""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.knowledge_reports"

COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "report_id",
    "version",
    "kind",
    "state",
    "target_kind",
    "target_key",
    "target_version",
    "target_sha256",
    "target_copy",
    "problem",
    "suggested_correction",
    "run_id",
    "evidence",
    "related",
    "reporter",
    "assignee",
    "reason",
    "reason_by",
    "resolution_revision",
    "actor",
    "written_by",
    "source_class",
    "created_at",
    "updated_at",
    "deleted",
)
_SELECT = ", ".join(f"`{c}`" for c in COLUMNS)
# A change reads the head another replica just wrote: a stale head would pass a version
# check and write a second version with the same number.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


async def insert_version(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One version of a report, every column, inserted synchronously so it is written
    before the change answers; a sequential read on any replica then sees it."""
    await (ch or _default_client()).insert(
        TABLE,
        [{c: row[c] for c in COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def latest(
    org: str, namespace: str, report_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of one report, or None when it does not exist or was deleted,
    read with sequential consistency."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND report_id = {id:String}"
        " AND NOT deleted LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "id": report_id},
    )
    return dict(row) if row else None


async def latest_many(
    org: str, namespace: str, report_ids: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The latest versions of the given reports that exist, read with sequential
    consistency."""
    if not report_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND report_id IN {ids:Array(String)} AND NOT deleted" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "ids": report_ids},
    )
    return [dict(r) for r in rows]


async def list_reports(
    org: str,
    namespace: str,
    *,
    states: list[str],
    kinds: list[str],
    target_kind: str,
    target_key: str,
    assignee: str,
    reporter: str,
    limit: int,
    copies: list[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's reports, newest change first, read with sequential consistency so
    a page shows every acknowledged change. An empty filter matches every report;
    `reporter` and `assignee` compare exactly. With `copies`, a document report is listed
    only when its copy is one of them, before the limit."""
    where = ["org = {org:String}", "namespace = {ns:String}", "NOT deleted"]
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    if states:
        where.append("state IN {states:Array(String)}")
        params["states"] = states
    if kinds:
        where.append("kind IN {kinds:Array(String)}")
        params["kinds"] = kinds
    if target_kind:
        where.append("target_kind = {tk:String}")
        params["tk"] = target_kind
    if target_key:
        where.append("target_key = {tkey:String}")
        params["tkey"] = target_key
    if assignee:
        where.append("assignee = {assignee:String}")
        params["assignee"] = assignee
    if reporter:
        where.append("reporter = {reporter:String}")
        params["reporter"] = reporter
    if copies is not None:
        where.append("(target_kind != 'document' OR has({copies:Array(String)}, target_copy))")
        params["copies"] = copies
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SELECT} FROM {TABLE} FINAL WHERE {' AND '.join(where)}"
        " ORDER BY updated_at DESC, report_id LIMIT {limit:UInt32}" + _SEQUENTIAL,
        params=params,
    )
    return [dict(r) for r in rows]


async def copies_at(
    org: str, namespace: str, target_key: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The copies the namespace's live document reports at `target_key` are about: the
    namespace's own ('') and one per mirrored source. Read with sequential consistency:
    the list keeps only these copies, so a copy this read missed drops its reports."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT target_copy FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND target_kind = 'document' AND target_key = {tkey:String} AND NOT deleted"
        + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "tkey": target_key},
    )
    return [str(r["target_copy"]) for r in rows]
