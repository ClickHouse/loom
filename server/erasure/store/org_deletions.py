"""The org_delete job's records (docs/architecture/cells.md, "Deleting an org"): Postgres's
`loom.org_deletions` on a cell, ClickHouse's with no router (`org_admins.local`), each row
rewritten whole by the job alone, and the reads of the orgs it has to delete: a cell's
`loom.orgs`, never the router's directory, or with no router `loom.org_directory`. The
job's Postgres writes are fenced by the workers election's term (`LEADER_WRITES`), so a
pass of a deposed term cannot write an older step or cursor over a later term's: a
pooled one carries the fence, and one on the `conn` of a batch's transaction is fenced by
that transaction (`election_fence.transaction()`).

The job writes nothing to `erasure_requests` or `erasure_ledger`, which the build before
this one reads and could not judge an org's deletion by."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from typing import Any

from server.core import election_fence, org_admins, pg, pg_code_repos, pg_mirrors
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.listed_names import quoted_name

# A deletion's steps, in order; STUCK, DONE and CANCELLED end it. A cell runs the content
# key step before its Postgres batches and the content shard step after them.
WAIT = "wait"
CONTENT_KEYS = "content_keys"
PG_BATCHES = "pg"
CONTENT_SHARDS = "content_shards"
ERASE = "erase"
DELETE = "delete"
COUNT = "count"
CLOSE = "close"
STUCK = "stuck"
DONE = "done"
CANCELLED = "cancelled"  # the org was made active or suspended again before it closed
_RETIRED = ("deleting", "deleted")


@dataclasses.dataclass
class Deletion:
    """One org's deletion: where it is (`step`) and what it waits for."""

    org: str
    stop_from: datetime  # when the job first read the org in `deleting`
    d_s: float  # the largest pass deadline among the enabled workers then (D)
    step: str
    cursor: Any = None  # the batch walk's place, or a stuck deletion's tables
    quiet_at: datetime | None = None  # when the step may run
    rounds: int = 0
    final_sums: dict[str, Any] | None = None
    completed_at: datetime | None = None
    # The receipt the count step stores once it found nothing left: each store it counted,
    # at 0, and when.
    counts: dict[str, int] | None = None
    verified_at: datetime | None = None
    version: int = 1  # ClickHouse's row version
    # On a cell, the org's content ids and dedicated warehouses (`org_delete_content`), and
    # when its sealed content became unreadable, its shards' rows dropped and its backups
    # expire.
    content: dict[str, Any] | None = None
    unreadable_at: datetime | None = None
    dropped_at: datetime | None = None
    backups_expire_at: datetime | None = None


def _json(value: Any) -> Any:
    """A jsonb column as asyncpg answers it: text, or already decoded."""
    return json.loads(value) if isinstance(value, str) else value


def _pg_row(r: Any) -> Deletion:
    return Deletion(
        org=r["org"],
        stop_from=r["stop_from"],
        d_s=float(r["d_s"]),
        step=r["step"],
        cursor=_json(r["cursor"]),
        quiet_at=r["quiet_at"],
        rounds=int(r["rounds"]),
        final_sums=_json(r["final_sums"]),
        completed_at=r["completed_at"],
        counts=_json(r["counts"]),
        verified_at=r["verified_at"],
        content=_json(r["content"]),
        unreadable_at=r["unreadable_at"],
        dropped_at=r["dropped_at"],
        backups_expire_at=r["backups_expire_at"],
    )


def _ch_row(r: dict[str, Any]) -> Deletion:
    return Deletion(
        org=r["org"],
        stop_from=as_aware_utc(r["stop_from"]),
        d_s=float(r["d_s"]),
        step=r["step"],
        cursor=json.loads(r["cursor"]) if r["cursor"] else None,
        quiet_at=as_aware_utc(r["quiet_at"]),
        rounds=int(r["rounds"]),
        final_sums=json.loads(r["final_sums"]) if r["final_sums"] else None,
        completed_at=as_aware_utc(r["completed_at"]),
        counts=json.loads(r["counts"]) if r["counts"] else None,
        verified_at=as_aware_utc(r["verified_at"]),
        version=int(r["version"]),
    )


_COLUMNS = (
    "org, stop_from, d_s, step, cursor, quiet_at, rounds, final_sums, completed_at, counts, "
    "verified_at"
)
_CH_COLUMNS = (*_COLUMNS.split(", "), "version")
_PG_COLUMNS = f"{_COLUMNS}, content, unreadable_at, dropped_at, backups_expire_at"


async def clock() -> datetime:
    """The store's clock, which every wait of the job is measured on."""
    if org_admins.local():
        row = await get_client().query_one("SELECT now64(3) AS now")
        stamp: datetime | None = as_aware_utc(row["now"]) if row else None
        if stamp is None:
            raise RuntimeError("ClickHouse answered no clock")
        return stamp
    value: datetime = await pg.fetchval("SELECT clock_timestamp()")
    return value


async def registry_required() -> bool:
    """On a cell, whether its org registry is required: a deleted org has no live row,
    which only a required registry refuses. Always with no router, whose directory keeps
    the tombstone."""
    if org_admins.local():
        return True
    return bool(await pg.fetchval("SELECT EXISTS (SELECT 1 FROM loom.org_registry_state)"))


async def open_deletions() -> tuple[list[str], list[Deletion], list[Deletion]]:
    """The orgs deleting or deleted with no record, or a cancelled one, to start; the open
    records of orgs still deleting or deleted; and those of orgs that are neither now
    (an earlier build can reactivate a deleting org), which the job cancels."""
    if org_admins.local():
        with sequential_reads():
            orgs = await get_client().query_all(
                "SELECT org FROM loom.org_directory FINAL WHERE state IN {retired:Array(String)} "
                "ORDER BY org",
                params={"retired": list(_RETIRED)},
            )
            rows = await get_client().query_all(
                f"SELECT {', '.join(_CH_COLUMNS)} FROM loom.org_deletions FINAL ORDER BY org"
            )
        records = {r["org"]: _ch_row(r) for r in rows}
        found = [(str(r["org"]), records.get(r["org"])) for r in orgs]
        new = [o for o, d in found if d is None or d.step == CANCELLED]
        open_ = [d for d in records.values() if d.completed_at is None]
    else:
        orgs = await pg.fetch(
            "SELECT o.org, d.step FROM loom.orgs o LEFT JOIN loom.org_deletions d USING (org) "
            "WHERE o.state = ANY($1::text[]) ORDER BY o.org",
            list(_RETIRED),
        )
        rows = await pg.fetch(
            f"SELECT {_PG_COLUMNS} FROM loom.org_deletions WHERE completed_at IS NULL ORDER BY org"
        )
        new = [str(r["org"]) for r in orgs if r["step"] in (None, CANCELLED)]
        open_ = [_pg_row(r) for r in rows]
    retired = {str(r["org"]) for r in orgs}
    return (
        new,
        [d for d in open_ if d.org in retired],
        [d for d in open_ if d.org not in retired],
    )


async def past_batches() -> frozenset[str]:
    """Under the Postgres authority, the orgs whose open deletion has passed its Postgres
    batches: a row copied into a Postgres table of theirs now would outlive the job, or send
    it round again from its count. Read by a one-time step of the first boot."""
    rows = await pg.fetch(
        "SELECT org FROM loom.org_deletions WHERE completed_at IS NULL AND step = ANY($1::text[])",
        [CONTENT_SHARDS, ERASE, DELETE, COUNT, CLOSE],
    )
    return frozenset(str(r["org"]) for r in rows)


async def start(org: str, d_s: float) -> Deletion:
    """A new record of `org`'s deletion, its stop wait counting from the store's clock now.
    It replaces a cancelled record; Postgres keeps any other record already there."""
    if org_admins.local():
        with sequential_reads():
            row = await get_client().query_one(
                "SELECT max(version) AS version FROM loom.org_deletions WHERE org = {org:String}",
                params={"org": org},
            )
        assert row is not None  # an aggregate with no GROUP BY answers one row
        version = int(row["version"])
        record = Deletion(org=org, stop_from=await clock(), d_s=d_s, step=WAIT, version=version)
        await save(record)
        return record
    await pg.execute(
        "INSERT INTO loom.org_deletions (org, stop_from, d_s, step) "
        f"SELECT $1, clock_timestamp(), $2, $3 WHERE {election_fence.fence(5, 6)} "
        "ON CONFLICT (org) DO UPDATE SET "
        "stop_from = excluded.stop_from, d_s = excluded.d_s, step = excluded.step, "
        "cursor = NULL, quiet_at = NULL, rounds = 0, final_sums = NULL, completed_at = NULL, "
        "counts = NULL, verified_at = NULL, content = NULL, unreadable_at = NULL, "
        "dropped_at = NULL, backups_expire_at = NULL WHERE loom.org_deletions.step = $4",
        org,
        d_s,
        WAIT,
        CANCELLED,
        *election_fence.fence_args(),
    )
    row = await pg.fetchrow(f"SELECT {_PG_COLUMNS} FROM loom.org_deletions WHERE org = $1", org)
    if row is None:  # the fence matched nothing
        raise election_fence.TermEnded(f"org {quoted_name(org)}: its deletion was not started")
    return _pg_row(row)


_PG_SAVE = (
    "UPDATE loom.org_deletions SET d_s = $2, step = $3, cursor = $4::jsonb, quiet_at = $5, "
    "rounds = $6, final_sums = coalesce(final_sums, $7::jsonb), completed_at = $8, "
    "counts = $9::jsonb, verified_at = $10, content = $11::jsonb, unreadable_at = $12, "
    "dropped_at = $13, backups_expire_at = $14 WHERE org = $1"
)
_PG_SAVE_FENCED = f"{_PG_SAVE} AND {election_fence.fence(15, 16)}"


async def save(record: Deletion, conn: Any = None) -> None:
    """Write `record` whole; on a cell on `conn` when given, inside its transaction, which
    `election_fence.transaction()` opened, else fenced by the workers election's term. On
    a cell the meter totals are kept from the first write that had them."""
    if org_admins.local():
        record.version += 1
        row = {c: getattr(record, c) for c in _CH_COLUMNS}
        for k in ("stop_from", "quiet_at", "completed_at", "verified_at"):
            row[k] = to_naive_utc(row[k]) if row[k] is not None else None
        row["cursor"] = json.dumps(row["cursor"]) if row["cursor"] is not None else ""
        row["final_sums"] = json.dumps(row["final_sums"]) if row["final_sums"] else ""
        row["counts"] = json.dumps(row["counts"]) if row["counts"] is not None else ""
        await get_client().insert("loom.org_deletions", [row])
        return
    args = (
        record.org,
        record.d_s,
        record.step,
        json.dumps(record.cursor) if record.cursor is not None else None,
        record.quiet_at,
        record.rounds,
        json.dumps(record.final_sums) if record.final_sums is not None else None,
        record.completed_at,
        json.dumps(record.counts) if record.counts is not None else None,
        record.verified_at,
        record.content,  # the pool's codec encodes it: the steps read into it as an object
        record.unreadable_at,
        record.dropped_at,
        record.backups_expire_at,
    )
    if conn is not None:
        await conn.execute(_PG_SAVE, *args)
    else:
        await pg.execute(_PG_SAVE_FENCED, *args, *election_fence.fence_args())


async def raise_quiet(conn: Any, org: str, left_s: float | None) -> datetime:
    """In a batch's transaction (`election_fence.transaction()`): the record's quiet time
    moves to at least when the publisher of a delivery the batch removed can land nothing
    more (its lease left plus the insert bound). The new quiet time."""
    value: datetime = await conn.fetchval(
        "UPDATE loom.org_deletions SET quiet_at = GREATEST(quiet_at, now() + "
        "make_interval(secs => greatest($2::float8, 0) + $3)) WHERE org = $1 "
        "RETURNING quiet_at",
        org,
        left_s or 0.0,
        pg.insert_bound_s(),
    )
    return value


async def reopen(org: str, step: str) -> str | None:
    """Run org `org`'s deletion again from `step`, the first step after its stop wait:
    completed or stuck, its rounds back to 0 and its receipt's count cleared until the
    count runs again. Its step afterwards: `step`, or WAIT for a deletion still in its stop
    wait, which is left to it, since the steps after the wait count on it. None when it has
    no record, or a cancelled one, which the job's next pass replaces with a new
    deletion."""
    found: str | None
    if org_admins.local():
        with sequential_reads():
            row = await get_client().query_one(
                f"SELECT {', '.join(_CH_COLUMNS)} FROM loom.org_deletions FINAL "
                "WHERE org = {org:String}",
                params={"org": org},
            )
        found = None if row is None else str(row["step"])
        if row is not None and found not in (CANCELLED, WAIT):
            record = _ch_row(row)
            record.step, record.cursor, record.rounds = step, None, 0
            record.quiet_at = record.completed_at = record.verified_at = record.counts = None
            await save(record)
    else:
        async with pg.transaction() as conn:
            found = await conn.fetchval(
                "SELECT step FROM loom.org_deletions WHERE org = $1 FOR UPDATE", org
            )
            if found not in (None, CANCELLED, WAIT):
                await conn.execute(
                    "UPDATE loom.org_deletions SET step = $2, cursor = NULL, quiet_at = NULL, "
                    "rounds = 0, completed_at = NULL, counts = NULL, verified_at = NULL "
                    "WHERE org = $1",
                    org,
                    step,
                )
    if found in (None, CANCELLED):
        return None
    return WAIT if found == WAIT else step


async def reopen_completed_since(point: datetime) -> list[str]:
    """On a cell whose ClickHouse was restored to `point`: every deletion completed after
    it runs its ClickHouse delete again. The orgs reopened."""
    rows = await pg.fetch(
        "UPDATE loom.org_deletions SET step = $2, cursor = NULL, quiet_at = NULL, rounds = 0, "
        "completed_at = NULL, counts = NULL, verified_at = NULL "
        "WHERE completed_at > $1 AND step <> $3 RETURNING org",
        point,
        ERASE,
        CANCELLED,
    )
    return sorted(str(r["org"]) for r in rows)


async def record(org: str) -> Deletion | None:
    """`org`'s deletion record in this deployment, as the job last saved it; None for
    none."""
    if org_admins.local():
        with sequential_reads():
            row = await get_client().query_one(
                f"SELECT {', '.join(_CH_COLUMNS)} FROM loom.org_deletions FINAL "
                "WHERE org = {org:String}",
                params={"org": org},
            )
        return None if row is None else _ch_row(row)
    found = await pg.fetchrow(f"SELECT {_PG_COLUMNS} FROM loom.org_deletions WHERE org = $1", org)
    return None if found is None else _pg_row(found)


async def held_repository(org: str) -> bool:
    """Whether `org` holds a repository registry row, active or removed: a removal keeps
    the row, and a code pass that read it before then still writes until its deadline. The
    Postgres head under the Postgres authority."""
    if pg.enabled():
        return await pg_code_repos.held_by(org)
    with sequential_reads(), decision_reads():
        row = await get_client().query_one(
            "SELECT 1 AS held FROM loom.code_repos WHERE org = {org:String} LIMIT 1",
            params={"org": org},
        )
    return row is not None


async def org_state(org: str) -> str | None:
    """`org`'s state in this deployment's own record of it: a cell's `loom.orgs`, or with no
    router `loom.org_directory`; None for no row."""
    if org_admins.local():
        with sequential_reads():
            row = await get_client().query_one(
                "SELECT state FROM loom.org_directory FINAL WHERE org = {org:String}",
                params={"org": org},
            )
        return None if row is None else str(row["state"])
    value = await pg.fetchval("SELECT state FROM loom.orgs WHERE org = $1", org)
    return None if value is None else str(value)


async def retired_orgs(orgs: list[str]) -> list[str]:
    """Those of `orgs` deleting or deleted in this deployment's own record, in order."""
    if not orgs:
        return []
    if org_admins.local():
        with sequential_reads():
            rows = await get_client().query_all(
                "SELECT org FROM loom.org_directory FINAL WHERE org IN {orgs:Array(String)} "
                "AND state IN {retired:Array(String)} ORDER BY org",
                params={"orgs": orgs, "retired": list(_RETIRED)},
            )
        return [str(r["org"]) for r in rows]
    if not pg.enabled():
        return []
    rows = await pg.fetch(
        "SELECT org FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[]) "
        "ORDER BY org",
        orgs,
        list(_RETIRED),
    )
    return [str(r["org"]) for r in rows]


async def meter_totals(org: str) -> dict[str, dict[str, int]]:
    """`org`'s usage meter totals per month and meter, from this deployment's rows: the
    latest total each process wrote per day and meter, summed."""
    with sequential_reads():
        rows = await get_client().query_all(
            "SELECT toString(toStartOfMonth(day)) AS month, meter, sum(v) AS total FROM ("
            "SELECT day, meter, process, argMax(value, version) AS v FROM loom.usage_meter "
            "WHERE org = {org:String} GROUP BY day, meter, process) "
            "GROUP BY month, meter ORDER BY month, meter",
            params={"org": org},
        )
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(str(r["month"]), {})[str(r["meter"])] = int(r["total"])
    return out


async def org_namespaces(org: str) -> list[str]:
    """The namespaces `org` holds rows in: registered, or holding memory or documents."""
    with sequential_reads(), pg_mirrors.reading(pg_mirrors.orgs([org])):
        rows = await get_client().query_all(
            "SELECT DISTINCT namespace FROM ("
            "SELECT namespace FROM loom.namespaces WHERE org = {org:String} "
            "UNION ALL SELECT namespace FROM loom.memory WHERE org = {org:String} "
            "UNION ALL SELECT namespace FROM loom.documents WHERE org = {org:String}) "
            "ORDER BY namespace",
            params={"org": org},
        )
    return [str(r["namespace"]) for r in rows]


async def dropped_warehouses() -> list[tuple[str, datetime, list[dict[str, Any]]]]:
    """Each org deletion on this cell whose backups have expired, with the dedicated
    warehouses its content shard step dropped: (org, when its backups expired, each
    warehouse's name, services and ClickHouse Cloud service)."""
    rows = await pg.fetch(
        "SELECT org, backups_expire_at, content->'warehouses' AS warehouses "
        "FROM loom.org_deletions WHERE backups_expire_at <= clock_timestamp() "
        "AND jsonb_typeof(content->'warehouses') = 'array' ORDER BY org"
    )
    found = []
    for r in rows:
        named = r["warehouses"]
        named = json.loads(named) if isinstance(named, str) else named
        if named:
            found.append((str(r["org"]), r["backups_expire_at"], list(named)))
    return found


async def content_ids(orgs: list[str]) -> dict[int, str]:
    """Each of `orgs` whose deletion's content key step kept its content id, by that id:
    only they have rows on content shards or in the batch logs, and the id outlives the
    directory rows the shard step deletes. None outside the Postgres authority, which alone
    places a content namespace."""
    if not orgs or not pg.enabled():
        return {}
    rows = await pg.fetch(
        "SELECT org, (content->>'org_id')::bigint AS org_id FROM loom.org_deletions "
        "WHERE org = ANY($1::text[]) AND content ? 'org_id'",
        orgs,
    )
    return {int(r["org_id"]): str(r["org"]) for r in rows}
