"""loom.instances under the Postgres authority: one row per process in a Postgres table
(`server.core.instances` branches on `pg.enabled()`), judged on Postgres's clock. The
upgrade's one-time step copies ClickHouse's KeeperMap table of the same name, which then
stays as it was.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import election_fence, pg

COLUMNS = (
    "instance_id",
    "deployment",
    "label",
    "host",
    "pid",
    "build_commit",
    "schema_version",
    "serving",
    "workers_lease",
    "settings_fp",
    "keys_fp",
    "config_fp",
    "started_at",
    "heartbeat_at",
    "stopped",
)
_TYPES = (
    "text",
    "smallint",
    "text",
    "text",
    "integer",
    "text",
    "integer",
    "boolean",
    "text",
    "text",
    "text",
    "text",
    "timestamptz",
    "timestamptz",
    "boolean",
)

# Every column but `heartbeat_at`, which is Postgres's clock at the beat.
_UPSERT = (
    f"INSERT INTO loom.instances ({', '.join(COLUMNS)}) VALUES "
    "($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, clock_timestamp(), $14) "
    "ON CONFLICT (instance_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in COLUMNS[1:])
)
_LIVE = (
    "SELECT instance_id, host, pid, label, build_commit, schema_version, serving, "
    "workers_lease, settings_fp, keys_fp, config_fp, stopped AS last_stopped, started_at, "
    "heartbeat_at AS last_beat FROM loom.instances "
    "WHERE ($1::boolean OR deployment = $2) "
    "AND heartbeat_at > clock_timestamp() - make_interval(secs => $3) AND NOT stopped"
)
# `$4` is a time read on Postgres's clock, or null for now.
_RECENT = (
    "SELECT instance_id, keys_fp, stopped, heartbeat_at AS last_beat, started_at AS started, "
    "heartbeat_at > clock_timestamp() - make_interval(secs => $1) AND NOT stopped AS live, "
    "started_at < clock_timestamp() - make_interval(secs => $2) AS booted "
    "FROM loom.instances WHERE heartbeat_at + make_interval(secs => $3) "
    "> coalesce($4::timestamptz, clock_timestamp())"
)
# With no such row the newest beat is the epoch, as ClickHouse's max over no row is.
_BELOW = (
    "SELECT (extract(epoch FROM clock_timestamp() - coalesce(max(heartbeat_at), 'epoch')) "
    "* 1000)::bigint AS newest_age_ms, count(*) FILTER (WHERE heartbeat_at > "
    "clock_timestamp() - make_interval(secs => $1) AND NOT stopped) AS live "
    "FROM loom.instances WHERE schema_version < $2"
)
_PRUNE = (
    "DELETE FROM loom.instances WHERE heartbeat_at < now() - make_interval(secs => $1) "
    "AND (schema_version, heartbeat_at) NOT IN "
    "(SELECT schema_version, max(heartbeat_at) FROM loom.instances GROUP BY schema_version) "
    f"AND {election_fence.fence(2, 3)}"
)
_COPY = (
    f"INSERT INTO loom.instances ({', '.join(COLUMNS)}) SELECT * FROM unnest("
    + ", ".join(f"${n}::{t}[]" for n, t in enumerate(_TYPES, start=1))
    + ") ON CONFLICT (instance_id) DO NOTHING"
)


def _utc(at: datetime) -> datetime:
    """A naive time as UTC: ClickHouse returns its times naive."""
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def upsert(conn: Any, row: Mapping[str, Any]) -> None:
    """Write this process's row (`instances.row`) on `conn`, inside the beat's transaction."""
    await conn.execute(
        _UPSERT,
        str(row["instance_id"]),
        int(row["deployment"]),
        str(row["label"]),
        str(row["host"]),
        int(row["pid"]),
        str(row["build_commit"]),
        int(row["schema_version"]),
        bool(row["serving"]),
        str(row["workers_lease"]),
        str(row["settings_fp"]),
        str(row["keys_fp"]),
        str(row["config_fp"]),
        _utc(row["started_at"]),
        bool(row["stopped"]),
    )


async def live(*, all_deployments: bool, deployment: int, window_s: float) -> list[dict[str, Any]]:
    """Each process's row beating inside `window_s` and not stopped, of `deployment` or of
    every deployment sharing this Postgres."""
    rows = await pg.fetch(_LIVE, all_deployments, deployment, window_s)
    return [dict(r) for r in rows]


async def recent(
    *, live_s: float, boot_s: float, window_s: float, since: datetime | None
) -> list[dict[str, Any]]:
    """Each process whose last beat plus `window_s` reaches past `since` (or now), stopped
    ones included: `live` inside `live_s` and not stopped, `booted` started more than
    `boot_s` ago."""
    rows = await pg.fetch(_RECENT, live_s, boot_s, window_s, since)
    return [dict(r) for r in rows]


async def below(migration: int, *, live_s: float) -> tuple[int, bool]:
    """The milliseconds since the newest beat of a process below `migration`, stopped ones
    included, and whether one of them beats inside `live_s` and is not stopped."""
    row = await pg.fetchrow(_BELOW, live_s, migration)
    return int(row["newest_age_ms"]), bool(row["live"])


async def prune(after_s: int) -> None:
    """Drop the rows that last beat more than `after_s` ago, but the newest of each schema
    version, in the current term of the workers election. Leader only."""
    await pg.execute(_PRUNE, after_s, *election_fence.fence_args())


async def copy_rows(conn: Any, found: Sequence[Mapping[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`instances.copy_step`), each process not stored
    yet; the rows it inserted."""
    if not found:
        return 0
    rows = [
        (
            str(r["instance_id"]),
            int(r["deployment"]),
            str(r["label"]),
            str(r["host"]),
            int(r["pid"]),
            str(r["build_commit"]),
            int(r["schema_version"]),
            bool(r["serving"]),
            str(r["workers_lease"]),
            str(r["settings_fp"]),
            str(r["keys_fp"]),
            str(r["config_fp"]),
            _utc(r["started_at"]),
            _utc(r["heartbeat_at"]),
            bool(r["stopped"]),
        )
        for r in found
    ]
    status = await conn.execute(_COPY, *(list(c) for c in zip(*rows, strict=True)))
    return int(status.split()[-1])
