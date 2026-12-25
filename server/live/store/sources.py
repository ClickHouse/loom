"""Live source registrations (`loom.live_sources`): one row per version of each
registration, the newest one serving. The credential stays sealed on this boundary, the
namespace list leaves it out, and the read of several namespaces' registrations leaves
out the description of their tables too.

Every write of a registration reads its head first under the namespace's registration
claim, so the head read is a decision statement: sequentially consistent, with the
condition cache off, or a version could be written twice.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version as _next_version
from server.live.domain.model import SourceRow

TABLE: Final = "loom.live_sources"
# What a registration's `credential_enc` is sealed for, on every engine.
CREDENTIAL_PURPOSE: Final = "live_sources.credential"
SPECS: Final = "loom.live_specs"
# schemas/migrations/290_live_sources.sql: no registration is written until every live
# replica runs it, so every build that runs a namespace erasure knows both tables.
M_LV_SOURCES: Final = 290

COLUMNS: Final = tuple(SourceRow.__dataclass_fields__)
_SELECT = ", ".join(COLUMNS)
_LISTED = ", ".join(c for c in COLUMNS if c != "credential_enc")
# What `rows_of` leaves out: the credential, and the description of the tables, which
# holds every column of every allowed table.
ROWS_LEFT_OUT: Final = ("credential_enc", "objects_json")
_ROWS_SELECT = ", ".join(c for c in COLUMNS if c not in ROWS_LEFT_OUT)
# Every column of loom.live_specs: a spec row is written whole, so FINAL never serves a
# column's default over the value an earlier version held.
SPEC_COLUMNS: Final = (
    "org",
    "namespace",
    "source_name",
    "spec_digest",
    "operation",
    "version",
    "deleted",
    "state",
    "definition",
    "title",
    "description",
    "tags",
    "probe_state",
    "probed_at",
    "probe_reason",
    "consecutive_failures",
    "set_by",
    "approved_by",
    "approved_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "updated_at",
)
_KEY = "org = {org:String} AND namespace = {ns:String} AND source_name = {name:String}"
# The registrations their environment tier lets serve on a deployment of tier
# `{dep:String}`, the rule of `registration_tiers.held`: the deployment or the
# registration sets no tier, the two match, or its stored override is one
# `environment_tier.override_from_json` reads (a reason, an actor and a time) for their
# pair. A time ClickHouse parses but `datetime.fromisoformat` refuses still serves here
# and holds in Python; `override_json` never writes one. The check worker's queues and
# its other gauges leave a held one out, which `unsafe_counts` counts apart: nothing
# checks or probes it, so its check and probe times never move.
TIER_SERVES: Final = (
    "(tier = '' OR {dep:String} = '' OR tier = {dep:String} "
    "OR (JSONExtractString(tier_override, 'tier') = tier "
    "AND JSONExtractString(tier_override, 'deployment_tier') = {dep:String} "
    "AND JSONHas(tier_override, 'reason') AND JSONHas(tier_override, 'by') "
    "AND parseDateTime64BestEffortOrNull(JSONExtractString(tier_override, 'at'), 3) "
    "IS NOT NULL))"
)
# not a setting: a memory bound on the registrations one statement reads
_ROWS_MAX = 100_000


async def head(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The registration's newest row, a removed one included; None when none was written."""
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_SELECT} FROM {TABLE} FINAL WHERE {_KEY} LIMIT 1",
            params={"org": org, "ns": namespace, "name": name},
        )
    return rows[0] if rows else None


async def rows_of(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live registrations of `namespaces`, in key order, every column but those of
    ROWS_LEFT_OUT."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_ROWS_SELECT} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND deleted = 0 "
        "ORDER BY namespace, source_name LIMIT {lim:UInt32}",
        params={"org": org, "nss": list(namespaces), "lim": _ROWS_MAX},
    )


async def list_namespace(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's live registrations by name, without their credential."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_LISTED} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND deleted = 0 "
        "ORDER BY source_name LIMIT {lim:UInt32}",
        params={"org": org, "ns": namespace, "lim": limit},
    )


async def count_namespace(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many live registrations the namespace holds: the cap an add checks."""
    with sequential_reads(), decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND deleted = 0",
            params={"org": org, "ns": namespace},
        )
    return int(row["n"]) if row else 0


async def count_operations(
    org: str, namespace: str, name: str, digest: str, *, ch: _CHClient | None = None
) -> int:
    """The operations of the registration's spec of `digest`; 0 for no digest."""
    if not digest:
        return 0
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM {SPECS} FINAL WHERE {_KEY} "
        "AND spec_digest = {digest:String} AND operation != '' AND deleted = 0",
        params={"org": org, "ns": namespace, "name": name, "digest": digest},
    )
    return int(row["n"]) if row else 0


async def ready_after(
    after: tuple[str, str, str] | None, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every org's ready registrations with an approved spec, in key order, after the key
    `after`."""
    org, ns, name = after or ("", "", "")
    return await (ch or _default_client()).query_all(
        f"SELECT {_SELECT} FROM {TABLE} FINAL "
        "WHERE deleted = 0 AND check_state = 'ready' AND active_spec != '' "
        "AND (org, namespace, source_name) > ({org:String}, {ns:String}, {name:String}) "
        "ORDER BY org, namespace, source_name LIMIT {lim:UInt32}",
        params={"org": org, "ns": ns, "name": name, "lim": limit},
    )


async def ready_namespaces(org: str, *, limit: int, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` that hold a ready registration with an approved spec, by
    name: where a caller's suggestions may come from, once its reach admits them."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND deleted = 0 AND check_state = 'ready' "
        "AND active_spec != '' ORDER BY namespace LIMIT {lim:UInt32}",
        params={"org": org, "lim": limit},
    )
    return [str(r["namespace"]) for r in rows]


async def ready_heads(
    org: str,
    namespaces: Sequence[str],
    *,
    limit: int,
    skip_modes: Sequence[str] = (),
    keep_engines: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The ready registrations with an approved spec in `namespaces`, but those whose
    credential mode is one of `skip_modes` and whose engine is not one of `keep_engines`,
    the first `limit` by namespace and name (`namespace`, `source_name`, `active_spec`),
    and how many there are in all."""
    if not namespaces:
        return [], 0
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, source_name, active_spec, count() OVER () AS total "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND deleted = 0 "
        "AND check_state = 'ready' AND active_spec != '' "
        "AND (credential_mode NOT IN {skip:Array(String)} OR engine IN {keep:Array(String)}) "
        "ORDER BY namespace, source_name LIMIT {lim:UInt32}",
        params={
            "org": org,
            "nss": list(namespaces),
            "skip": list(skip_modes),
            "keep": list(keep_engines),
            "lim": limit,
        },
    )
    return rows, int(rows[0]["total"]) if rows else 0


async def due_for_check(
    recheck_s: int,
    *,
    deployment_tier: str,
    refused: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The registrations whose last check ran `recheck_s` or more ago, the longest
    unchecked first, of every org but those `refused`; one held for its tier on a
    deployment of `deployment_tier` (TIER_SERVES) is never due."""
    return await (ch or _default_client()).query_all(
        f"SELECT org, namespace, source_name, source_id, engine FROM {TABLE} FINAL "
        "WHERE deleted = 0 AND org NOT IN {refused:Array(String)} "
        f"AND checked_at < now64(3) - toIntervalSecond({{recheck:UInt32}}) AND {TIER_SERVES} "
        "ORDER BY checked_at LIMIT {lim:UInt32}",
        params={
            "refused": list(refused),
            "recheck": recheck_s,
            "dep": deployment_tier,
            "lim": limit,
        },
    )


async def unsafe_counts(
    max_age_s: int, *, deployment_tier: str, ch: _CHClient | None = None
) -> tuple[int, int, int]:
    """How many registrations their last check refused, how many ready ones no check
    passed within `max_age_s`, and how many are held for their tier on a deployment of
    `deployment_tier` (not TIER_SERVES): (refused, stale, held). A held one counts as held
    alone: a tier configuration, not a failing check, which no check renews."""
    row = await (ch or _default_client()).query_one(
        f"WITH {TIER_SERVES} AS serves "
        "SELECT countIf(serves AND check_state = 'refused') AS refused, "
        "countIf(serves AND check_state = 'ready' "
        "AND check_ok_at < now64(3) - toIntervalSecond({max_age:UInt32})) AS stale, "
        "countIf(NOT serves) AS held "
        f"FROM {TABLE} FINAL WHERE deleted = 0",
        params={"max_age": max_age_s, "dep": deployment_tier},
    )
    return (int(row["refused"]), int(row["stale"]), int(row["held"])) if row else (0, 0, 0)


async def approved_hosts(*, ch: _CHClient | None = None) -> dict[str, frozenset[str]]:
    """Per org, the hosts of its registrations whose approved spec passed its golden
    check on the target they name now: a re-add to another target drops that check, so its
    hosts count only once the spec is approved there. A decision statement: the outbound
    host check lists these hosts for the org's live calls."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT org, groupUniqArray(h) AS hosts "
            "FROM (SELECT org, arrayJoin(arrayConcat([host], replica_hosts)) AS h "
            f"FROM {TABLE} FINAL "
            "WHERE deleted = 0 AND active_spec != '' AND host != '' "
            "AND arrayExists(i -> JSONExtractString(i, 'code') = 'golden' "
            "AND JSONExtractBool(i, 'ok'), JSONExtractArrayRaw(check_items))) "
            "GROUP BY org LIMIT 100000"
        )
    return {str(r["org"]): frozenset(map(str, r["hosts"])) for r in rows}


async def sealed_keys(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The key and sealed credential of every registration that holds one, for `loom
    secrets reseal`; a removed one holds none."""
    return await (ch or _default_client()).query_all(
        f"SELECT org, namespace, source_name, credential_enc FROM {TABLE} FINAL "
        "WHERE credential_enc != '' ORDER BY org, namespace, source_name"
    )


async def next_version(org: str, namespace: str, name: str, *, ch: _CHClient | None = None) -> int:
    return await _next_version(
        ch or _default_client(), TABLE, {"org": org, "namespace": namespace, "source_name": name}
    )


async def insert(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE,
        [{c: row[c] for c in COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def insert_specs(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        SPECS,
        [{c: r[c] for c in SPEC_COLUMNS} for r in rows],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
