"""The reads that tell when a memory kept for one session or one branch has ended: the
namespace's session and branch rows, the runs of their sessions, the merged pull requests
of their branches, and the caller's own session and branch rows. Each reads one
(org, namespace) prefix of its table and is bounded by its `LIMIT`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.datetimes import parse_iso_dt
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.fact_scope import lineage_sql

# A live session or branch row of a namespace.
_LIVE_SCOPED = (
    "tombstoned_at IS NULL AND status NOT IN ('rejected', 'duplicate', 'superseded')"
    " AND hasAny(tags, ['scope:session', 'scope:branch'])"
)

_SCOPED_LINES_SQL = f"""
    SELECT DISTINCT {lineage_sql()} AS lineage, lower(session_id) AS sid,
           arrayFirst(t -> startsWith(t, 'repo:'), tags) AS repo_tag,
           arrayFirst(t -> startsWith(t, 'branch:'), tags) AS branch_tag,
           has(tags, 'scope:session') AS is_session
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_LIVE_SCOPED}
    LIMIT 1000
"""

# `session_id_bloom_idx` skips the granules that hold none of the sessions. The goal is cut
# here so a long one is not read whole; the caller cleans it for a label.
_SESSION_RUNS_SQL = """
    SELECT lower(session_id) AS sid, countIf(status = 'active') AS active,
           max(coalesce(completed_at, started_at)) AS last_at,
           argMax(substringUTF8(goal, 1, 120), started_at) AS goal,
           argMax(user_id, started_at) AS run_user,
           argMax(JSONExtractBool(metadata, 'off_record'), started_at) AS off_record
    FROM loom.agent_runs FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND session_id IN {sids:Array(String)}
    GROUP BY sid
    LIMIT 1000
"""

_MERGED_BRANCHES_SQL = """
    SELECT lower(head_ref) AS branch, max(merged_at) AS merged_at
    FROM loom.code_pr_history FINAL
    WHERE org = {org:String} AND namespace = {cns:String} AND tombstoned_at IS NULL
      AND head_ref != '' AND lower(head_ref) IN {branches:Array(String)}
    GROUP BY branch
    LIMIT 1000
"""

# `{repo_tag}` is 'repo:' when the request named no repository: every repository's rows.
_OWN_SCOPED_SQL = f"""
    SELECT memory_key, lower(session_id) AS sid, {lineage_sql()} AS lineage, tags, created_at
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND actor IN {{actors:Array(String)}}
      AND {_LIVE_SCOPED}
      AND ({{repo_tag:String}} = 'repo:' OR has(tags, {{repo_tag:String}}))
    ORDER BY created_at DESC
    LIMIT 200
"""


def _at(value: Any) -> datetime:
    """A DateTime column's value as naive UTC: the client answers a datetime, a JSON
    reader (clickhouse-local) a string."""
    at = parse_iso_dt(value)
    if at is None:
        raise ValueError(f"not a time: {value!r}")
    return at


@dataclass(frozen=True, slots=True)
class ScopedLine:
    """One lineage or branch a namespace's session or branch rows are kept for."""

    lineage: str
    sid: str
    repo_tag: str  # 'repo:<10 hex>', '' when the row has none
    branch_tag: str  # 'branch:<b>', '' when the row has none
    is_session: bool


@dataclass(frozen=True, slots=True)
class SessionRuns:
    """The runs of one session: how many are open, when the last one ended (or started,
    while open), and the newest one's goal, user and off-the-record mark."""

    active: int
    last_at: datetime
    goal: str
    run_user: str
    off_record: bool


@dataclass(frozen=True, slots=True)
class OwnScopedRow:
    memory_key: str
    sid: str
    lineage: str
    tags: list[str]
    created_at: datetime


async def scoped_lines(org: str, ns: str, *, ch: _CHClient | None = None) -> list[ScopedLine]:
    """The lineages and branches of the namespace's live session and branch rows."""
    rows = await (ch or _default_client()).query_all(
        _SCOPED_LINES_SQL, params={"org": org, "ns": ns}
    )
    return [
        ScopedLine(
            lineage=str(r["lineage"]),
            sid=str(r["sid"]),
            repo_tag=str(r["repo_tag"]),
            branch_tag=str(r["branch_tag"]),
            is_session=bool(r["is_session"]),
        )
        for r in rows
    ]


async def session_runs(
    org: str, ns: str, sids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, SessionRuns]:
    """The runs of each session in `sids` that has any, by its lowercased id."""
    if not sids:
        return {}
    rows = await (ch or _default_client()).query_all(
        _SESSION_RUNS_SQL, params={"org": org, "ns": ns, "sids": sorted(set(sids))}
    )
    return {
        str(r["sid"]): SessionRuns(
            active=int(r["active"]),
            last_at=_at(r["last_at"]),
            goal=str(r["goal"] or ""),
            run_user=str(r["run_user"] or ""),
            off_record=bool(r["off_record"]),
        )
        for r in rows
    }


async def merged_branches(
    org: str, cns: str, branches: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, datetime]:
    """When the newest pull request from each of `branches` merged in the code namespace
    `cns`, for the branches one did."""
    if not branches:
        return {}
    rows = await (ch or _default_client()).query_all(
        _MERGED_BRANCHES_SQL, params={"org": org, "cns": cns, "branches": sorted(set(branches))}
    )
    return {str(r["branch"]): _at(r["merged_at"]) for r in rows}


async def own_scoped_rows(
    org: str, ns: str, actors: Sequence[str], repo: str, *, ch: _CHClient | None = None
) -> list[OwnScopedRow]:
    """The newest 200 live session and branch rows `actors` wrote, of the repository
    `repo` (10 hex digits; '' = any)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": ns,
        "actors": list(actors),
        "repo_tag": f"repo:{repo}",
    }
    rows = await (ch or _default_client()).query_all(_OWN_SCOPED_SQL, params=params)
    return [
        OwnScopedRow(
            memory_key=str(r["memory_key"]),
            sid=str(r["sid"]),
            lineage=str(r["lineage"]),
            tags=[str(t) for t in r["tags"]],
            created_at=_at(r["created_at"]),
        )
        for r in rows
    ]
