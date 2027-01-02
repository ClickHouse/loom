"""The statements of a content namespace's move to another shard
(docs/architecture/content-shards.md#moving-a-namespace): on Postgres, the move's
`loom.content_moves` row; on the target shard's writer service, the copies of the
namespace's rows from the source shard by insert-time range, each range's check against the
source, its postings by range of their key, and the whole copies of its `term_df` sums,
closed metering hours and access bitmaps; on the source shard, the insert-time spans of each
table that hold rows, the keys its postings ranges end at, and after a split, the delete of
the moved buckets' rows.

A copy reads the source with `INSERT … SELECT` on the target's service: from the source's
database when both shards are on one service, else through `remoteSecure` (`Source`). A
shard statement goes through a `ch.ContentShardClient`, which sends it with the decision
settings and under sequential consistency. ClickHouse-only and Loom Lite never call this
module.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from clickhouse_connect.driver.binding import format_query_value, quote_identifier

from server.core import ch, governance_journal, pg
from server.core.ch_writes import mirrored_insert_settings
from server.core.content_directory import ShardRange, ShardRefused
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.listed_names import NAME_NOT_SHOWN, quoted_scope
from server.knowledge.domain.content_postings import TermCount
from server.knowledge.store.content_postings import DOC_KEY8

# A move's steps, each recorded once finished: its row written with the namespace set
# `moving`, the bulk copy up to its first watermark (`t0`), the copy again up to its second
# (`t1`), the flip, the run's claim of the source copy's drop (`claim_drop`), and the drop.
# A split's flip also records the source's clock under every lease of the namespace
# (`drop_before`): its drop deletes only originals inserted before it (`drop_blobs`).
# A move ends `dropped` (its drop done, or a namespace erasure gave its namespace a fresh id
# after the flip, and drops both copies of the old one: `end_renumbered`), `aborted` (a
# namespace erasure took it, or a run once a restore replaced its target before the flip),
# `reverted` (its target was lost after the flip, before the drop's claim, and the namespace
# serves from its source copy again) or `source_lost` (a whole restore of its source ran
# after the flip, before the drop's claim, and keeps no source copy, so the target holds the
# only live copy of what it copied, maybe in no backup of the target yet). An aborted move
# stays open until what it copied to its target is `dropping` there (`end_aborted`).
STEPS: Final = ("started", "copied", "caught_up", "flipped", "dropping", "dropped")
ENDS: Final = frozenset({"dropped", "aborted", "reverted", "source_lost"})
ABORTED: Final = "aborted"
_COLUMNS = (
    "org, move_id, namespace, ns_id, source, target, step, t0, t1, sending_until, "
    "started_at, flipped_at, ended_at, drop_before"
)


@dataclass(frozen=True)
class Move:
    """A move's row."""

    org: str
    move_id: uuid.UUID
    namespace: str
    ns_id: int
    source: tuple[ShardRange, ...]
    target: int
    step: str
    t0: datetime | None = None
    t1: datetime | None = None
    sending_until: datetime | None = None
    started_at: datetime | None = None
    flipped_at: datetime | None = None
    ended_at: datetime | None = None
    drop_before: datetime | None = None

    def quoted(self) -> str:
        """The move's namespace as a refusal names it: `<org>/<namespace>` as one quoted
        name (`quoted_scope`). A pair that cannot be listed is written `(name not shown)`
        with the move's id after it, which tells the move from every other."""
        scope = quoted_scope(self.org, self.namespace)
        if scope != NAME_NOT_SHOWN:
            return scope
        return f"{scope} with move id {self.move_id}"

    def past(self, step: str) -> bool:
        """Whether the move has finished `step`."""
        return self.step in STEPS and STEPS.index(self.step) >= STEPS.index(step)

    def source_shards(self) -> list[int]:
        return sorted({r.shard for r in self.source})

    @property
    def moved(self) -> ShardRange:
        """The writer buckets the move takes and the shard it takes them from: every bucket
        of a namespace on one shard, or a split's range."""
        [found] = self.source
        return found


def _ranges(value: Any) -> tuple[ShardRange, ...]:
    return tuple(ShardRange(int(r["first"]), int(r["last"]), int(r["shard"])) for r in value)


def _move(row: Mapping[str, Any]) -> Move:
    return Move(
        str(row["org"]),
        row["move_id"],
        str(row["namespace"]),
        int(row["ns_id"]),
        _ranges(row["source"]),
        int(row["target"]),
        str(row["step"]),
        row["t0"],
        row["t1"],
        row["sending_until"],
        row["started_at"],
        row["flipped_at"],
        row["ended_at"],
        row["drop_before"],
    )


async def open_move(org: str, namespace: str) -> Move | None:
    """The unfinished move of `namespace`, if any: an aborted one whose target copy is not
    `dropping` yet among them."""
    row = await pg.fetchrow(
        f"SELECT {_COLUMNS} FROM loom.content_moves "
        "WHERE org = $1 AND namespace = $2 AND ended_at IS NULL",
        org,
        namespace,
    )
    return None if row is None else _move(row)


async def insert(
    conn: Any, org: str, namespace: str, ns_id: int, source: Sequence[ShardRange], target: int
) -> Move:
    """A new move's row, at its first step, in the transaction of `conn` that sets its
    namespace `moving`: `source` holds the one entry of the buckets it takes."""
    row = await conn.fetchrow(
        "INSERT INTO loom.content_moves (org, move_id, namespace, ns_id, source, target, step) "
        f"VALUES ($1, $2, $3, $4, $5, $6, 'started') RETURNING {_COLUMNS}",
        org,
        uuid.uuid4(),
        namespace,
        ns_id,
        [{"first": r.first, "last": r.last, "shard": r.shard} for r in source],
        target,
    )
    return _move(row)


# A run's own steps: none once an erasure aborted the move.
_RUNNING = "org = $1 AND move_id = $2 AND ended_at IS NULL AND step <> 'aborted'"
_FINISH = (
    "UPDATE loom.content_moves SET step = $3, t0 = coalesce($4, t0), t1 = coalesce($5, t1), "
    "flipped_at = coalesce($6, flipped_at), drop_before = coalesce($8, drop_before), "
    "ended_at = CASE WHEN $3 = ANY($7::text[]) THEN now() END "
    f"WHERE {_RUNNING} RETURNING {_COLUMNS}"
)


async def finish(
    move: Move,
    step: str,
    *,
    t0: datetime | None = None,
    t1: datetime | None = None,
    flipped_at: datetime | None = None,
    drop_before: datetime | None = None,
    conn: Any = None,
) -> Move:
    """Record that `move` finished `step`, with its watermarks, or the time of its flip on
    the target's clock and a split's `drop_before` on the source's; in the transaction of
    `conn` when given. MoveEnded when the move ended meanwhile."""
    args = (move.org, move.move_id, step, t0, t1, flipped_at, sorted(ENDS), drop_before)
    if conn is None:
        row = await pg.fetchrow_in_transaction(_FINISH, *args)
    else:
        row = await conn.fetchrow(_FINISH, *args)
    if row is None:
        raise _ended(move)
    return _move(row)


class MoveEnded(ShardRefused):
    """The move's row ended while the run went on: an erasure aborted it, or gave its
    namespace a fresh id after the flip."""


def _ended(move: Move) -> MoveEnded:
    return MoveEnded(f"the move of {move.quoted()} ended meanwhile")


async def sending(move: Move, until: datetime) -> None:
    """Record, before a write to the target is sent, that it may run until `until`: an
    erasure that aborts the move waits for it before it marks the target dropping (`abort`,
    `sending_until`). MoveEnded once the move ended: nothing more is sent."""
    row = await pg.fetchrow_in_transaction(
        f"UPDATE loom.content_moves SET sending_until = $3 WHERE {_RUNNING} RETURNING move_id",
        move.org,
        move.move_id,
        until,
    )
    if row is None:
        raise _ended(move)


async def sent(move: Move) -> None:
    """Record that the write `sending` announced has answered, whether or not the move
    ended meanwhile."""
    await pg.execute_in_transaction(
        "UPDATE loom.content_moves SET sending_until = NULL WHERE org = $1 AND move_id = $2",
        move.org,
        move.move_id,
    )


async def sending_until(org: str, move_id: uuid.UUID) -> datetime | None:
    """Until when the write to the target a move announced may still run, None for none."""
    value = await pg.fetchval(
        "SELECT sending_until FROM loom.content_moves WHERE org = $1 AND move_id = $2",
        org,
        move_id,
    )
    return None if value is None else as_aware_utc(value)


async def check_open(move: Move) -> None:
    """MoveEnded when `move` ended: read once the run holds the namespace's writer leases,
    which an abort takes first, so none ends it before the run hands them back."""
    if (
        await pg.fetchval(
            f"SELECT count(*) = 1 FROM loom.content_moves WHERE {_RUNNING}",
            move.org,
            move.move_id,
        )
        is not True
    ):
        raise _ended(move)


async def abort(conn: Any, org: str, namespace: str, ns_id: int) -> None:
    """Set the unflipped move of `namespace` at `ns_id` `aborted`, if any, in the
    transaction of `conn`. A write the run announces after this commits is refused
    (`sending`). The move stays open until its target copy is `dropping` (`end_aborted`),
    so whoever finds it open next finishes that."""
    await conn.execute(
        "UPDATE loom.content_moves SET step = 'aborted' "
        "WHERE org = $1 AND namespace = $2 AND ns_id = $3 AND ended_at IS NULL "
        "AND step IN ('started', 'copied', 'caught_up')",
        org,
        namespace,
        ns_id,
    )


async def end_renumbered(conn: Any, org: str, namespace: str, ns_id: int) -> None:
    """End `namespace`'s flipped move at `ns_id` `dropped`, its drop claimed or not, if any,
    in the transaction of `conn` that gives the namespace a fresh id
    (`content_directory.renumber`): the erasure marked both copies of the old id `dropping`,
    and the masking passes drop them, so the move has nothing left to do. No other open move
    meets a renumber: the erasure aborted and ended an unflipped one before its key step,
    under which none starts."""
    await conn.execute(
        "UPDATE loom.content_moves SET step = 'dropped', ended_at = now() "
        "WHERE org = $1 AND namespace = $2 AND ns_id = $3 AND ended_at IS NULL "
        "AND step IN ('flipped', 'dropping')",
        org,
        namespace,
        ns_id,
    )


async def end_aborted(move: Move) -> None:
    """End the aborted `move` once its target's `placement` row of the namespace is
    `dropping`, or a restore replaced its target."""
    await pg.execute_in_transaction(
        "UPDATE loom.content_moves SET ended_at = now() "
        "WHERE org = $1 AND move_id = $2 AND step = 'aborted' AND ended_at IS NULL",
        move.org,
        move.move_id,
    )


async def claim_drop(conn: Any, move: Move) -> Move:
    """`move`, flipped, at its step `dropping`, in the transaction of `conn` that holds its
    namespace's directory row lock (`content_directory.lock_entry`): from its commit the
    run owns the source copy, and a restore of the target leaves the namespace to the
    backup (`content_restore.set_back`). MoveEnded when the move ended meanwhile."""
    row = await conn.fetchrow(
        "UPDATE loom.content_moves SET step = 'dropping' "
        "WHERE org = $1 AND move_id = $2 AND ended_at IS NULL "
        f"AND step IN ('flipped', 'dropping') RETURNING {_COLUMNS}",
        move.org,
        move.move_id,
    )
    if row is None:
        raise _ended(move)
    return _move(row)


async def unclaimed(conn: Any, move: Move) -> bool:
    """Whether `move` is still flipped with its drop unclaimed, read in the transaction of
    `conn` that holds its namespace's directory row lock: a restore's set-back of the
    namespace takes the source copy only then (`content_restore.set_back`)."""
    step: str | None = await conn.fetchval(
        "SELECT step FROM loom.content_moves WHERE org = $1 AND move_id = $2 AND ended_at IS NULL",
        move.org,
        move.move_id,
    )
    return step == "flipped"


async def end_from(conn: Any, shard: int) -> None:
    """End every flipped move off `shard` in the transaction of `conn` that sets the shard
    `replaced`: its restore left none of their source copies, a split's included
    (`content_restore._drop_unowned`), and no erasure or drop can reach the lost one. A move
    whose drop was claimed ends `dropped`, as a backup of its target since the flip holds
    what it copied; one whose drop was not ends `source_lost`, as the target holds the only
    live copy of what it copied (`source_lost_onto`)."""
    await conn.execute(
        "UPDATE loom.content_moves "
        "SET step = CASE step WHEN 'dropping' THEN 'dropped' ELSE 'source_lost' END, "
        "ended_at = now() WHERE ended_at IS NULL AND step IN ('flipped', 'dropping') "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $1::bigint))",
        shard,
    )


async def set_back_flip(
    shard: int, org: str, ns_id: int, since: datetime, placed: Sequence[int]
) -> datetime | None:
    """The earliest flip of a move of `org`'s namespace `ns_id` off `shard` that is still
    `flipped` onto a shard not among `placed`, the shards the directory places the namespace
    on, or that ended `reverted` after `since`; None for none. A backup of the shard that
    started after such a flip, and before the set-back that placed the namespace back there
    ended, holds the source copy as the flip left it, without what the namespace's writers
    wrote on the target since (`content_restore.set_back`). A restore reads this for a
    namespace the directory places on the shard: a `flipped` move whose target the directory
    no longer names is one a set-back placed back and has not ended yet. A split that has
    only flipped still names its target, and the backup holds the buckets it kept as their
    writers wrote them."""
    value = await pg.fetchval(
        "SELECT min(flipped_at) FROM loom.content_moves WHERE org = $1 AND ns_id = $2 "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $3::bigint)) "
        "AND (step = 'flipped' AND target <> ALL($5::bigint[]) "
        "OR step = 'reverted' AND ended_at > $4)",
        org,
        ns_id,
        shard,
        as_aware_utc(since),
        list(placed),
    )
    return None if value is None else as_aware_utc(value)


async def draining(org: str, namespace: str, ns_id: int) -> list[ShardRange]:
    """The buckets of `namespace`'s flipped move at `ns_id` and the source shard whose copy
    of them is not dropped yet, its drop claimed or not: every erasure step of those
    buckets runs there too."""
    row = await pg.fetchrow(
        f"SELECT {_COLUMNS} FROM loom.content_moves WHERE org = $1 AND namespace = $2 "
        "AND ns_id = $3 AND ended_at IS NULL AND step IN ('flipped', 'dropping')",
        org,
        namespace,
        ns_id,
    )
    return [] if row is None else list(_move(row).source)


async def undropped_from(shard: int) -> set[tuple[str, int]]:
    """The (org, ns_id) of each flipped move off `shard` whose source copy is not dropped
    yet."""
    rows = await pg.fetch(
        "SELECT org, ns_id FROM loom.content_moves "
        "WHERE ended_at IS NULL AND step IN ('flipped', 'dropping') "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $1::bigint))",
        shard,
    )
    return {(str(r["org"]), int(r["ns_id"])) for r in rows}


async def org_shards(org: str) -> set[int]:
    """Every source and target shard of `org`'s moves, ended ones among them: an aborted or
    reverted move's target and a flipped move's source may hold a copy of a namespace's
    rows the directory places on no shard, until the masking pass drops it."""
    rows = await pg.fetch("SELECT source, target FROM loom.content_moves WHERE org = $1", org)
    return {r.shard for row in rows for r in _ranges(row["source"])} | {
        int(row["target"]) for row in rows
    }


async def flipped_onto(shard: int) -> list[Move]:
    """The flipped moves onto `shard` whose drop no run has claimed (`claim_drop`): until
    the target's next backup holds what they copied, no backup or batch log does, and a
    run claims the drop only once one does."""
    rows = await pg.fetch(
        f"SELECT {_COLUMNS} FROM loom.content_moves "
        "WHERE target = $1 AND ended_at IS NULL AND step = 'flipped' ORDER BY org, namespace",
        shard,
    )
    return [_move(r) for r in rows]


# The namespace of move `m` still has the id the move started with. A namespace erasure
# gives it a fresh one, drops both copies of the old one and ends the move; an older
# build's erasure leaves the move open (docs/architecture/rolling-upgrades.md, rule 1434).
_SAME_ID = (
    "EXISTS (SELECT 1 FROM loom.content_namespaces n WHERE n.org = m.org "
    "AND n.namespace = m.namespace AND n.ns_id = m.ns_id)"
)


async def claimed_onto(shard: int) -> list[Move]:
    """The open moves onto `shard` whose drop a run claimed (`claim_drop`) and whose
    namespace keeps the id it moved with. A whole restore names those it points at the
    shard it restores into (`retarget`), read on the lost shard until then and on the new
    one after. No worker runs a move, so each one's source copy stays, and every erasure
    batch of its namespace writes it (`draining`), until `loom content move` runs it
    again."""
    rows = await pg.fetch(
        f"SELECT {_COLUMNS} FROM loom.content_moves m WHERE target = $1 "
        f"AND ended_at IS NULL AND step = 'dropping' AND {_SAME_ID} ORDER BY org, namespace",
        shard,
    )
    return [_move(r) for r in rows]


# The moves onto shard $1, of org $2 ('' for every org), that flipped after $3 and whose
# namespace still serves from the shard under the id it moved with.
_ONTO_SINCE = (
    f"SELECT {_COLUMNS} FROM loom.content_moves m WHERE target = $1 "
    "AND ($2 = '' OR org = $2) AND flipped_at > $3 AND EXISTS (SELECT 1 FROM "
    "loom.content_namespaces n WHERE n.org = m.org AND n.namespace = m.namespace "
    "AND n.ns_id = m.ns_id "
    "AND n.shard @> jsonb_build_array(jsonb_build_object('shard', $1::bigint)))"
)


async def check_backup(conn: Any, shard: int, org: str, backup: str, started: datetime) -> None:
    """ShardRefused when backup `backup` of `shard`, which started at `started`, is older
    than the flip of a move onto the shard (of `org`, '' for every org) that is `dropping`
    or ended `dropped`, and whose namespace still serves from the shard: its source copy is
    not kept, and a backup of the shard since the flip, which the drop's claim waited for,
    holds what it copied. Read in the transaction of `conn` that holds the shard's registry
    row lock (`content_directory.lock_shard`), which a move's claim of the drop reads under
    a share lock."""
    row = await conn.fetchrow(
        f"{_ONTO_SINCE} AND step IN ('dropping', 'dropped') ORDER BY flipped_at DESC LIMIT 1",
        shard,
        org,
        as_aware_utc(started),
    )
    if row is not None:
        move = _move(row)
        raise ShardRefused(
            f"backup {backup} started before the move of {move.quoted()} flipped onto "
            f"shard {shard} ({iso_utc_ms(move.flipped_at)}), whose source copy is not kept: "
            "restore from a backup taken since"
        )


async def source_lost_onto(shard: int, org: str, started: datetime) -> list[Move]:
    """The moves onto `shard` (of `org`, '' for every org) that flipped after `started` and
    ended `source_lost`, whose namespace still serves from the shard: the shard holds the
    only live copy of what they copied, which a backup that started at `started` lacks. A
    move ends so once a whole restore replaced its source (`end_from`), or once a restore's
    set-back found one of its source unfinished. A restore of the target reads these once
    its set-back is done, which sets back or ends each move onto the shard still flipped, or
    fails (`content_restore.set_back`), so none ends so after the read."""
    rows = await pg.fetch(
        f"{_ONTO_SINCE} AND step = 'source_lost' ORDER BY org, namespace",
        shard,
        org,
        as_aware_utc(started),
    )
    return [_move(r) for r in rows]


async def retarget(conn: Any, lost: int, into: int) -> None:
    """Point every move onto `lost` whose drop a run claimed at `into`, in the transaction
    of `conn` that sets `lost` `replaced`: the whole restore of `lost` brought what such a
    move copied back on `into` from the backup the claim waited for, and its run goes on
    with the drop from there. One whose namespace an older build's erasure renumbered since
    the claim, and left open, ends `dropped` instead, as its next run would end it
    (`content_move.move`): the erasure drops both copies of the old id, and the restore
    deletes the rows its backup holds of that id."""
    await conn.execute(
        "UPDATE loom.content_moves m SET step = 'dropped', ended_at = now() "
        f"WHERE ended_at IS NULL AND step = 'dropping' AND target = $1 AND NOT {_SAME_ID}",
        lost,
    )
    await conn.execute(
        "UPDATE loom.content_moves SET target = $2 "
        "WHERE ended_at IS NULL AND step = 'dropping' AND target = $1",
        lost,
        into,
    )


async def check_no_split(conn: Any, shard: int, org: str) -> None:
    """ShardRefused while a split of a namespace of `org` off `shard` that still serves its
    other buckets from there has flipped, and no run has claimed its drop (`claim_drop`): a
    restore of the org on `shard` would bring back the backup's copy of the moved buckets
    in place of the one a restore of the target sets the buckets back on
    (`content_restore.set_back`). Read in the transaction of `conn` that holds the shard's
    lock (`content_directory.lock_shard`), which a split's flip reads its shards under, so
    none flips meanwhile."""
    row = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM loom.content_moves m "
        "WHERE org = $2 AND ended_at IS NULL AND step = 'flipped' "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $1::bigint)) "
        "AND EXISTS (SELECT 1 FROM loom.content_namespaces n WHERE n.org = m.org "
        "AND n.namespace = m.namespace AND n.ns_id = m.ns_id "
        "AND n.shard @> jsonb_build_array(jsonb_build_object('shard', $1::bigint))) "
        "ORDER BY namespace LIMIT 1",
        shard,
        org,
    )
    if row is not None:
        raise ShardRefused(
            f"namespace {_move(row).quoted()} moved buckets off shard {shard} and its "
            "drop has not begun: run its move until it does, which waits for a backup of the "
            "target, or restore the whole shard"
        )


# -- the shard statements ------------------------------------------------------------------


@dataclass(frozen=True)
class Table:
    """A shard table a move copies by insert-time range, with the columns both shards hold,
    in the target's order. A row is named by the hash of every one of them: a copy inserts
    the source rows whose hash the target lacks, so a copy sent again adds nothing."""

    name: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class Source:
    """Where a copy reads the source shard: its database on the target's own service, or
    through `remoteSecure` (`remote` without TLS) at its writer service's native
    `endpoint`, with the deployment's credentials passed as parameters, so no statement's
    text holds them."""

    database: str
    endpoint: str = ""
    user: str = ""
    password: str = ""
    secure: bool = False

    def table(self, name: str) -> str:
        if not self.endpoint:
            return f"{quote_identifier(self.database)}.{quote_identifier(name)}"
        reach = "remoteSecure" if self.secure else "remote"
        return (
            f"{reach}({{move_endpoint:String}}, {{move_database:String}}, "
            f"{format_query_value(name)}, {{move_user:String}}, {{move_password:String}})"
        )

    def params(self) -> dict[str, Any]:
        if not self.endpoint:
            return {}
        return {
            "move_endpoint": self.endpoint,
            "move_database": self.database,
            "move_user": self.user,
            "move_password": self.password,
        }


_COLUMNS_OF = (
    "/* content:move_columns */ SELECT table, name FROM system.columns "
    "WHERE database = currentDatabase() "
    "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL') ORDER BY table, position"
)


async def columns(c: ch.ContentShardClient) -> dict[str, list[str]]:
    """The stored columns of each table of the shard behind `c`, in order."""
    found: dict[str, list[str]] = {}
    for r in await c.query_all(_COLUMNS_OF):
        found.setdefault(str(r["table"]), []).append(str(r["name"]))
    return found


async def tables(
    target: ch.ContentShardClient, source: ch.ContentShardClient, names: Iterable[str]
) -> list[Table]:
    """Each of `names` with the columns both shards hold, in the target's order: a shard
    whose schema a rolling upgrade has not reached yet lacks a new column, which the
    target's default then fills."""
    held, own = await columns(source), await columns(target)
    out: list[Table] = []
    for name in names:
        kept = set(held.get(name, ()))
        out.append(Table(name, tuple(c for c in own.get(name, ()) if c in kept)))
    return out


_NOW = "/* content:move_now */ SELECT now64(3) AS now"


async def now(c: ch.ContentShardClient) -> datetime:
    """The clock of the shard's service, which sets every row's `ins_time`."""
    row = await c.query_one(_NOW)
    found: datetime | None = None if row is None else as_aware_utc(row["now"])
    if found is None:
        raise RuntimeError("a content shard did not answer its clock")
    return found


_NS = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
# A range of insert times.
_TIMES = f"{_NS} AND ins_time >= {{lo:DateTime64(3)}} AND ins_time < {{hi:DateTime64(3)}}"
# A document's first 8 key bytes, big-endian, which place it in its writer bucket
# (`content_directory.doc_bucket`).
_KEY8 = DOC_KEY8.format("doc_key")
# A row of a split's buckets, by the first 8 bytes of its document key.
_IN_RANGE = "{key8} BETWEEN {{key_lo:UInt64}} AND {{key_hi:UInt64}}"


@dataclass(frozen=True)
class Buckets:
    """The first 8 bytes of the document keys of a split's writer buckets, `lo` to `hi`
    (`content_directory.bucket_keys`): a copy, a check and the source's drop read only
    their rows."""

    lo: int
    hi: int

    def params(self) -> dict[str, int]:
        return {"key_lo": self.lo, "key_hi": self.hi}


def bucket_term(table: Table, buckets: Buckets | None) -> str:
    """The term that keeps a table's rows of a split's buckets by document key (its first 8
    bytes in `postings` and `pair_postings`); '' for a whole move, and for a table no
    document key places. `document_blobs` keeps the originals the buckets' heads name
    (`_copied_blobs`); a split copies the other tables whole: sync entries, group members,
    and the access groups and writer epochs, whose bucket numbers name other documents after
    a change of bucket count."""
    if buckets is None:
        return ""
    cols = set(table.columns)
    if "doc_key" in cols:
        return f" AND {_IN_RANGE.format(key8=_KEY8)}"
    if "doc_key8" in cols:
        return f" AND {_IN_RANGE.format(key8='doc_key8')}"
    return ""


_BLOBS: Final = "document_blobs"


def _named(heads: str, blobs: str, op: str = "IN") -> str:
    """The originals of `blobs`, a select of their `sha256`, that the heads in `heads` of
    the namespace's documents in a split's buckets name (`originals`). The heads read are
    those that name one of `blobs`."""
    return (
        f"SELECT toFixedString(sha, 64) FROM {heads} ARRAY JOIN originals AS sha "
        f"WHERE {_NS} AND {_IN_RANGE.format(key8=_KEY8)} AND sha {op} ({blobs})"
    )


def _copied_blobs(source: Source, where: str) -> str:
    """`document_blobs`' term in a split's copy or check from `source`: the originals of
    the rows `where` reads that the moved documents' heads name."""
    blobs = f"SELECT toString(sha256) FROM {source.table(_BLOBS)} WHERE {where}"
    moved = _named(source.table("heads"), blobs, "GLOBAL IN")
    return f" AND sha256 GLOBAL IN ({moved})"


def _kept(table: Table, source: Source, where: str, buckets: Buckets | None) -> str:
    """The term a copy or a check of `table` keeps a split's rows by."""
    if buckets is not None and table.name == _BLOBS:
        return _copied_blobs(source, where)
    return bucket_term(table, buckets)


def spans_sql(table: str, since: bool, until: bool) -> str:
    return (
        "/* content:move_spans */ SELECT DISTINCT "
        "intDiv(toUnixTimestamp64Milli(ins_time), {span_ms:Int64}) AS span "
        f"FROM {quote_identifier(table)} WHERE {_NS}"
        + (" AND ins_time >= {lo:DateTime64(3)}" if since else "")
        + (" AND ins_time < {hi:DateTime64(3)}" if until else "")
        + " ORDER BY span"
    )


async def spans(
    c: ch.ContentShardClient,
    table: str,
    org_id: int,
    ns_id: int,
    span_s: int,
    lo: datetime | None,
    hi: datetime | None,
) -> list[datetime]:
    """The start of each `span_s` of insert time, counted from the epoch, in which the
    namespace has a row of `table` on the shard behind `c`, from `lo` and before `hi` when
    given, oldest first: a copy skips the spans that hold none."""
    params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, "span_ms": span_s * 1000}
    if lo is not None:
        params["lo"] = lo
    if hi is not None:
        params["hi"] = hi
    rows = await c.query_all(spans_sql(table, lo is not None, hi is not None), params)
    return [datetime.fromtimestamp(int(r["span"]) * span_s, UTC) for r in rows]


@dataclass(frozen=True)
class PostingKey:
    """Where a posting or a pair sorts in its table's key after (org_id, ns_id): a range of
    the namespace's rows of the table ends at one."""

    term: int
    level: int
    doc_key8: int


def _past(side: str, more: str, last: str) -> str:
    """A posting's key compared with the `PostingKey` passed as the `side` parameters, spelt
    out column by column, so the primary index reads the range."""
    t, lv, d = f"{{{side}_term:UInt64}}", f"{{{side}_level:UInt16}}", f"{{{side}_doc:UInt64}}"
    return (
        f"(term {more} {t} OR term = {t} AND "
        f"(level {more} {lv} OR level = {lv} AND doc_key8 {last} {d}))"
    )


# Postings past the key `lo`, and up to the key `hi`.
_AFTER = _past("lo", ">", ">")
_UPTO = _past("hi", "<", "<=")


def _keys(side: str, key: PostingKey | None) -> dict[str, int]:
    if key is None:
        return {}
    return {f"{side}_term": key.term, f"{side}_level": key.level, f"{side}_doc": key.doc_key8}


def bound_sql(table: str, after: bool, rows: int) -> str:
    """The key of the namespace's row of `table`, `postings` or `pair_postings`, `rows` rows
    on, past the key `lo` when `after`, read in the table's key order, which the shard reads
    its parts in."""
    return (
        "/* content:move_postings_bound */ SELECT term, level, doc_key8 "
        f"FROM {quote_identifier(table)} WHERE {_NS}{f' AND {_AFTER}' if after else ''} "
        f"ORDER BY term, level, doc_key8 LIMIT 1 OFFSET {int(rows) - 1}"
    )


async def postings_bound(
    c: ch.ContentShardClient,
    table: str,
    org_id: int,
    ns_id: int,
    after: PostingKey | None,
    rows: int,
) -> PostingKey | None:
    """The key of the namespace's row of `table` `rows` rows past `after` (from the first,
    for None) on the shard behind `c`, None when no more than `rows` are left: the rows past
    `after` up to it are `rows` rows, and those that share its key."""
    params = {"org_id": org_id, "ns_id": ns_id, **_keys("lo", after)}
    row = await c.query_one(bound_sql(table, after is not None, rows), params)
    if row is None:
        return None
    return PostingKey(int(row["term"]), int(row["level"]), int(row["doc_key8"]))


def _names(cols: Iterable[str]) -> str:
    return ", ".join(quote_identifier(c) for c in cols)


def _hash(table: Table) -> str:
    # Over one tuple: a Nullable column's NULL then hashes as a value, never to NULL.
    return f"cityHash64(tuple({_names(table.columns)}))"


def copy_sql(
    table: Table, source: Source, where: str = _TIMES, buckets: Buckets | None = None
) -> str:
    """The copy of the namespace's rows of `table` in a range that the target lacks, of a
    split's `buckets` alone when given: of insert time unless `where` names another;
    `vectors` in `content_version` order so the target's parts stay write-ordered. Only the
    target's rows of the same range are read: a row's `ins_time` and key move with it."""
    cols, row, name = _names(table.columns), _hash(table), quote_identifier(table.name)
    kept = _kept(table, source, where, buckets)
    order = " ORDER BY content_version" if table.name == "vectors" else ""
    return (
        f"/* content:move_copy */ INSERT INTO {name} ({cols}) SELECT {cols} "
        f"FROM {source.table(table.name)} WHERE {where}{kept} AND {row} GLOBAL NOT IN "
        f"(SELECT {row} FROM {name} WHERE {where}){order}"
    )


def check_sql(table: Table, source: Source, buckets: Buckets | None = None) -> str:
    """A range's check: how many of the namespace's distinct rows of `table` the source
    holds in it, of a split's `buckets` alone when given, the target lacks. A source row a
    merge replaced since its copy is not read, so a target that holds it as well still
    passes."""
    row, name = _hash(table), quote_identifier(table.name)
    kept = _kept(table, source, _TIMES, buckets)
    return (
        "/* content:move_check */ SELECT countIf(NOT held) AS missing FROM ("
        f"SELECT h, h IN (SELECT {row} FROM {name} WHERE {_TIMES}) AS held FROM ("
        f"SELECT DISTINCT {row} AS h FROM {source.table(table.name)} WHERE {_TIMES}{kept}))"
    )


def _range(
    source: Source, org_id: int, ns_id: int, lo: datetime, hi: datetime, buckets: Buckets | None
) -> dict[str, Any]:
    keys = {} if buckets is None else buckets.params()
    return {**source.params(), **keys, "org_id": org_id, "ns_id": ns_id, "lo": lo, "hi": hi}


# A range's copy inserts every source row: by default a replacing table's insert keeps one
# row a key, so each copy of the range adds one more of a key's rows, and a range holding
# more than `content_move_check_attempts` + 1 rows of one key never passes its check.
_EVERY_ROW: Final = {"optimize_on_insert": 0}


async def copy(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    lo: datetime,
    hi: datetime,
    buckets: Buckets | None = None,
) -> int:
    """Copy the namespace's rows of `table` inserted from `lo` and before `hi`, of `buckets`
    alone when given, that the target behind `c` lacks (`copy_sql`). The rows written."""
    params = _range(source, org_id, ns_id, lo, hi, buckets)
    sql = copy_sql(table, source, buckets=buckets)
    return await c.execute(sql, params, dedup=False, settings=_EVERY_ROW)


def postings_sql(
    table: Table, source: Source, after: bool, upto: bool, buckets: Buckets | None = None
) -> str:
    """The copy of the namespace's rows of `table`, `postings` or `pair_postings`, past the
    key `lo` when `after` and up to the key `hi` when `upto`, of a split's `buckets` alone
    when given, that the target lacks (`copy_sql`)."""
    where = _NS + (f" AND {_AFTER}" if after else "") + (f" AND {_UPTO}" if upto else "")
    return copy_sql(table, source, where, buckets)


async def copy_postings(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    after: PostingKey | None,
    upto: PostingKey | None,
    buckets: Buckets | None = None,
) -> int:
    """Copy the namespace's rows of `table` past the key `after` (from the first, for None)
    up to the key `upto` (to the last, for None), of `buckets` alone when given, that the
    target behind `c` lacks. The rows written."""
    params = {**source.params(), "org_id": org_id, "ns_id": ns_id}
    params |= _keys("lo", after) | _keys("hi", upto)
    if buckets is not None:
        params |= buckets.params()
    sql = postings_sql(table, source, after is not None, upto is not None, buckets)
    return await c.execute(sql, params, dedup=False)


async def check(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    lo: datetime,
    hi: datetime,
    buckets: Buckets | None = None,
) -> int:
    """How many of the source's rows of `table` in a range `copy` copies, of `buckets`
    alone when given, the target lacks (`check_sql`)."""
    params = _range(source, org_id, ns_id, lo, hi, buckets)
    row = await c.query_one(check_sql(table, source, buckets), params)
    # An aggregate over no row may read NULL under the shard's settings.
    return 0 if row is None else int(row["missing"] or 0)


def whole_sql(table: str, cols: Sequence[str], source: Source, where: str = "") -> str:
    """The copy of every row of the namespace in `table`, filtered by `where` too."""
    names = _names(cols)
    return (
        f"/* content:move_whole */ INSERT INTO {quote_identifier(table)} ({names}) "
        f"SELECT {names} FROM {source.table(table)} WHERE {_NS}{where}"
    )


async def copy_whole(
    c: ch.ContentShardClient,
    table: str,
    cols: Sequence[str],
    source: Source,
    org_id: int,
    ns_id: int,
    *,
    before_hour: datetime | None = None,
) -> int:
    """Copy every row of the namespace in `table` from the source, those of a metering
    hour before `before_hour` alone when given, into a target that holds none of them.
    The rows written."""
    where = "" if before_hour is None else " AND hour < {before:DateTime('UTC')}"
    params: dict[str, Any] = {**source.params(), "org_id": org_id, "ns_id": ns_id}
    if before_hour is not None:
        params["before"] = before_hour
    return await c.execute(whole_sql(table, cols, source, where), params, dedup=False)


def term_df_sql(source: Source) -> str:
    """The namespace's `term_df` as one summed row per (term, level)."""
    return (
        "/* content:move_term_df */ INSERT INTO term_df "
        "(org_id, ns_id, term, level, chunks, postings) "
        "SELECT org_id, ns_id, term, level, sum(chunks) AS chunks, sum(postings) AS postings "
        f"FROM {source.table('term_df')} WHERE {_NS} GROUP BY org_id, ns_id, term, level "
        "HAVING chunks != 0 OR postings != 0"
    )


async def copy_term_df(c: ch.ContentShardClient, source: Source, org_id: int, ns_id: int) -> int:
    """Copy the namespace's `term_df` sums (`term_df_sql`), each block also reaching the
    `term_changes` view when a retry's copy of it is dropped (`shard_writes.insert`). The
    rows written."""
    params = {**source.params(), "org_id": org_id, "ns_id": ns_id}
    sql = term_df_sql(source)
    return await c.execute(sql, params, settings=mirrored_insert_settings(), dedup=False)


_TERM_DF_PAGE = (
    "/* content:move_term_df_page */ SELECT term, level, sum(chunks) AS chunks, "
    f"sum(postings) AS postings FROM term_df WHERE {_NS}{{past}} GROUP BY term, level "
    "HAVING chunks != 0 OR postings != 0 ORDER BY term, level LIMIT {limit:UInt32}"
)
_TERM_DF_PAST = (
    " AND (term > {a_term:UInt64} OR term = {a_term:UInt64} AND level > {a_level:UInt16})"
)


async def term_df_page(
    c: ch.ContentShardClient, org_id: int, ns_id: int, after: TermCount | None, limit: int
) -> list[TermCount]:
    """Up to `limit` of the namespace's `term_df` sums on the shard behind `c`, one row a
    (term, level) past `after`'s, in key order: what a split's source takes out of its own
    at the flip, by its target's figures."""
    params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, "limit": limit}
    past = ""
    if after is not None:
        past = _TERM_DF_PAST
        params |= {"a_term": after.term, "a_level": after.level}
    rows = await c.query_all(_TERM_DF_PAGE.replace("{past}", past), params)
    return [
        TermCount(
            org_id, ns_id, int(r["term"]), int(r["level"]), int(r["chunks"]), int(r["postings"])
        )
        for r in rows
    ]


# -- a split's drop -------------------------------------------------------------------------


def drop_sql(table: Table, buckets: Buckets, patched: bool) -> str:
    """The delete of the namespace's rows of `table` in a split's `buckets`, the source copy
    of the buckets it moved, by document key (`bucket_term`); its originals have their own
    (`drop_blobs_sql`). A `patched` table's delete writes a patch part
    (`content_passes.PATCHED`). ValueError for a table that does not keep the buckets' rows
    apart, which the delete would empty of the namespace."""
    kept = bucket_term(table, buckets)
    if not kept:
        raise ValueError(f"{table.name} does not keep a split's rows apart")
    options = " SETTINGS lightweight_delete_mode = 'lightweight_update_force'" if patched else ""
    return (
        f"/* content:move_drop */ DELETE FROM {quote_identifier(table.name)} "
        f"WHERE {_NS}{kept}{options}"
    )


def drop_blobs_sql() -> str:
    """The delete of the originals on a split's source inserted before the `before`
    parameter that the moved documents' heads name and no head of the namespace's other
    documents does, since one original's rows serve every document of the same bytes. The
    other documents' heads read are those that name one of them."""
    blobs = f"SELECT toString(sha256) FROM {_BLOBS} WHERE {_NS}"
    moved = _named("heads", blobs)
    rest = (
        f"SELECT toFixedString(sha, 64) FROM heads ARRAY JOIN originals AS sha WHERE {_NS} "
        f"AND NOT ({_IN_RANGE.format(key8=_KEY8)}) AND sha IN ({moved})"
    )
    return (
        f"/* content:move_drop */ DELETE FROM {_BLOBS} WHERE {_NS} "
        "AND ins_time < {before:DateTime64(3)} "
        f"AND sha256 IN ({moved}) AND sha256 NOT IN ({rest})"
    )


async def drop_blobs(
    c: ch.ContentShardClient, org_id: int, ns_id: int, buckets: Buckets, before: datetime
) -> None:
    """Delete the originals of the namespace's `buckets` on the shard behind `c` inserted
    before `before` that no head of its other documents names (`drop_blobs_sql`), returned
    once applied, before the heads that name them. `before` is the shard's clock read under
    every lease of the namespace, so every head that names an original inserted before it
    had landed by then: a split's flip's `drop_before`, or the clock a restore reads on the
    copy it holds them for. An original a kept bucket's writer inserts later, before the
    head that names it, stays."""
    params = {**buckets.params(), "org_id": org_id, "ns_id": ns_id, "before": before}
    with governance_journal.not_journalled("content.move"):
        # The delete reads the heads while it applies.
        await c.execute(drop_blobs_sql(), params, settings={"allow_nondeterministic_mutations": 1})


async def drop_buckets(
    c: ch.ContentShardClient,
    tables: Sequence[Table],
    org_id: int,
    ns_id: int,
    buckets: Buckets,
    patched: Collection[str],
) -> None:
    """Delete the namespace's rows of `buckets` from each of `tables` that keeps them apart by
    document key on the shard behind `c` (`drop_sql`), one lightweight delete a table, each
    returned once applied, those of `patched` writing a patch part. Its originals go first
    (`drop_blobs`)."""
    params = {**buckets.params(), "org_id": org_id, "ns_id": ns_id}
    with governance_journal.not_journalled("content.move"):
        for table in tables:
            if bucket_term(table, buckets):
                await c.execute(drop_sql(table, buckets, table.name in patched), params)


_VECTOR_ROWS = (
    "/* content:move_vector_rows */ SELECT model, count() AS n FROM vectors "
    f"WHERE {_NS} GROUP BY model"
)


async def vector_rows(c: ch.ContentShardClient, org_id: int, ns_id: int) -> dict[str, int]:
    """The namespace's vectors on the shard by model: what a split's new slice trains on."""
    rows = await c.query_all(_VECTOR_ROWS, {"org_id": org_id, "ns_id": ns_id})
    return {str(r["model"]): int(r["n"]) for r in rows}


__all__ = [
    "ABORTED",
    "ENDS",
    "STEPS",
    "Buckets",
    "Move",
    "MoveEnded",
    "PostingKey",
    "Source",
    "Table",
    "abort",
    "check",
    "check_backup",
    "check_no_split",
    "check_open",
    "claim_drop",
    "claimed_onto",
    "copy",
    "copy_postings",
    "copy_term_df",
    "copy_whole",
    "draining",
    "drop_blobs",
    "drop_buckets",
    "end_aborted",
    "end_from",
    "end_renumbered",
    "finish",
    "flipped_onto",
    "insert",
    "now",
    "open_move",
    "org_shards",
    "postings_bound",
    "retarget",
    "sending",
    "sending_until",
    "sent",
    "set_back_flip",
    "source_lost_onto",
    "spans",
    "tables",
    "term_df_page",
    "unclaimed",
    "undropped_from",
    "vector_rows",
]
