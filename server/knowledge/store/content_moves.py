"""The statements of a content namespace's move to another shard
(docs/architecture/content-shards.md#moving-a-namespace): on Postgres, the move's
`loom.content_moves` row; on the target shard's writer service, the copies of the
namespace's rows from the source shard by insert-time range, each range's check against the
source, its postings by range of their key, and the whole copies of its `term_df` sums,
closed metering hours and access bitmaps; on the source shard, the insert-time spans of each
table that hold rows, and the keys its postings ranges end at.

A copy reads the source with `INSERT … SELECT` on the target's service: from the source's
database when both shards are on one service, else through `remoteSecure` (`Source`). A
shard statement goes through a `ch.ContentShardClient`, which sends it with the decision
settings and under sequential consistency. ClickHouse-only and Loom Lite never call this
module.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from clickhouse_connect.driver.binding import format_query_value, quote_identifier

from server.core import ch, pg
from server.core.ch_writes import mirrored_insert_settings
from server.core.content_directory import ShardRange, ShardRefused
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.listed_names import NAME_NOT_SHOWN, quoted_scope

# A move's steps, each recorded once finished: its row written with the namespace set
# `moving`, the bulk copy up to its first watermark (`t0`), the copy again up to its second
# (`t1`), the flip, the run's claim of the source copy's drop (`claim_drop`), and the drop.
# A move ends `dropped`, `aborted` (a namespace erasure took it, or a run once a restore
# replaced its target before the flip), `reverted` (its target was lost after the flip,
# before the drop's claim, and the namespace serves from its source copy again) or
# `source_lost` (a whole restore of its source ran after the flip, before the drop's claim,
# and keeps no source copy, so the target holds the only live copy of what it copied, maybe
# in no backup of the target yet). An aborted move stays open until what it copied to its
# target is `dropping` there (`end_aborted`).
STEPS: Final = ("started", "copied", "caught_up", "flipped", "dropping", "dropped")
ENDS: Final = frozenset({"dropped", "aborted", "reverted", "source_lost"})
ABORTED: Final = "aborted"
_COLUMNS = (
    "org, move_id, namespace, ns_id, source, target, step, t0, t1, sending_until, "
    "started_at, flipped_at, ended_at"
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
    namespace `moving`."""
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
    "flipped_at = coalesce($6, flipped_at), "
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
    conn: Any = None,
) -> Move:
    """Record that `move` finished `step`, with its watermarks or the time of its flip on
    the target's clock; in the transaction of `conn` when given. MoveEnded when the move
    ended meanwhile: an erasure aborted it."""
    args = (move.org, move.move_id, step, t0, t1, flipped_at, sorted(ENDS))
    if conn is None:
        row = await pg.fetchrow_in_transaction(_FINISH, *args)
    else:
        row = await conn.fetchrow(_FINISH, *args)
    if row is None:
        raise _ended(move)
    return _move(row)


class MoveEnded(ShardRefused):
    """The move's row ended while the run went on: an erasure aborted it."""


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
    `replaced`: its restore left none of their source copies, and no erasure or drop can
    reach the lost one. A move whose drop was claimed ends `dropped`, as a backup of its
    target since the flip holds what it copied; one whose drop was not ends `source_lost`,
    as the target holds the only live copy of what it copied (`source_lost_onto`)."""
    await conn.execute(
        "UPDATE loom.content_moves "
        "SET step = CASE step WHEN 'dropping' THEN 'dropped' ELSE 'source_lost' END, "
        "ended_at = now() WHERE ended_at IS NULL AND step IN ('flipped', 'dropping') "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $1::bigint))",
        shard,
    )


async def set_back_flip(shard: int, org: str, ns_id: int, since: datetime) -> datetime | None:
    """The earliest flip of a move of `org`'s namespace `ns_id` off `shard` that is still
    `flipped`, or ended `reverted` after `since`; None for none. A backup of the shard that
    started after such a flip, and before the set-back that placed the namespace back there
    ended, holds the source copy as the flip left it, without what the namespace's writers
    wrote on the target since (`content_restore.set_back`). A restore reads this for a
    namespace the directory places on the shard: where its move is still `flipped`, a
    set-back placed it back and has not ended the move yet."""
    value = await pg.fetchval(
        "SELECT min(flipped_at) FROM loom.content_moves WHERE org = $1 AND ns_id = $2 "
        "AND source @> jsonb_build_array(jsonb_build_object('shard', $3::bigint)) "
        "AND (step = 'flipped' OR step = 'reverted' AND ended_at > $4)",
        org,
        ns_id,
        shard,
        as_aware_utc(since),
    )
    return None if value is None else as_aware_utc(value)


async def draining(org: str, namespace: str, ns_id: int) -> list[int]:
    """The source shards of `namespace`'s flipped move at `ns_id` whose copy is not dropped
    yet, its drop claimed or not: every erasure step of the namespace runs there too."""
    row = await pg.fetchrow(
        f"SELECT {_COLUMNS} FROM loom.content_moves WHERE org = $1 AND namespace = $2 "
        "AND ns_id = $3 AND ended_at IS NULL AND step IN ('flipped', 'dropping')",
        org,
        namespace,
        ns_id,
    )
    return [] if row is None else _move(row).source_shards()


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
    """Where a posting sorts in its table's key after (org_id, ns_id): a range of the
    namespace's postings ends at one."""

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


def bound_sql(after: bool, rows: int) -> str:
    """The key of the namespace's postings row `rows` rows on, past the key `lo` when
    `after`, read in the table's key order, which the shard reads its parts in."""
    return (
        "/* content:move_postings_bound */ SELECT term, level, doc_key8 FROM postings "
        f"WHERE {_NS}{f' AND {_AFTER}' if after else ''} "
        f"ORDER BY term, level, doc_key8 LIMIT 1 OFFSET {int(rows) - 1}"
    )


async def postings_bound(
    c: ch.ContentShardClient, org_id: int, ns_id: int, after: PostingKey | None, rows: int
) -> PostingKey | None:
    """The key of the namespace's postings row `rows` rows past `after` (from the first, for
    None) on the shard behind `c`, None when no more than `rows` are left: the postings past
    `after` up to it are `rows` rows, and those that share its key."""
    params = {"org_id": org_id, "ns_id": ns_id, **_keys("lo", after)}
    row = await c.query_one(bound_sql(after is not None, rows), params)
    if row is None:
        return None
    return PostingKey(int(row["term"]), int(row["level"]), int(row["doc_key8"]))


def _names(cols: Iterable[str]) -> str:
    return ", ".join(quote_identifier(c) for c in cols)


def _hash(table: Table) -> str:
    # Over one tuple: a Nullable column's NULL then hashes as a value, never to NULL.
    return f"cityHash64(tuple({_names(table.columns)}))"


def copy_sql(table: Table, source: Source, where: str = _TIMES) -> str:
    """The copy of the namespace's rows of `table` in a range that the target lacks: of
    insert time unless `where` names another; `vectors` in `content_version` order so the
    target's parts stay write-ordered. Only the target's rows of the same range are read:
    a row's `ins_time` and key move with it."""
    cols, row, name = _names(table.columns), _hash(table), quote_identifier(table.name)
    order = " ORDER BY content_version" if table.name == "vectors" else ""
    return (
        f"/* content:move_copy */ INSERT INTO {name} ({cols}) SELECT {cols} "
        f"FROM {source.table(table.name)} WHERE {where} AND {row} GLOBAL NOT IN "
        f"(SELECT {row} FROM {name} WHERE {where}){order}"
    )


def check_sql(table: Table, source: Source) -> str:
    """A range's check: how many of the namespace's distinct rows of `table` the source
    holds in it the target lacks. A source row a merge replaced since its copy is not read,
    so a target that holds it as well still passes."""
    row, name = _hash(table), quote_identifier(table.name)
    return (
        "/* content:move_check */ SELECT countIf(NOT held) AS missing FROM ("
        f"SELECT h, h IN (SELECT {row} FROM {name} WHERE {_TIMES}) AS held FROM ("
        f"SELECT DISTINCT {row} AS h FROM {source.table(table.name)} WHERE {_TIMES}))"
    )


def _range(source: Source, org_id: int, ns_id: int, lo: datetime, hi: datetime) -> dict[str, Any]:
    return {**source.params(), "org_id": org_id, "ns_id": ns_id, "lo": lo, "hi": hi}


async def copy(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    lo: datetime,
    hi: datetime,
) -> int:
    """Copy the namespace's rows of `table` inserted from `lo` and before `hi` that the
    target behind `c` lacks (`copy_sql`). The rows written."""
    params = _range(source, org_id, ns_id, lo, hi)
    return await c.execute(copy_sql(table, source), params, dedup=False)


def postings_sql(table: Table, source: Source, after: bool, upto: bool) -> str:
    """The copy of the namespace's `postings` past the key `lo` when `after` and up to the
    key `hi` when `upto` that the target lacks (`copy_sql`)."""
    where = _NS + (f" AND {_AFTER}" if after else "") + (f" AND {_UPTO}" if upto else "")
    return copy_sql(table, source, where)


async def copy_postings(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    after: PostingKey | None,
    upto: PostingKey | None,
) -> int:
    """Copy the namespace's `postings` past the key `after` (from the first, for None) up to
    the key `upto` (to the last, for None) that the target behind `c` lacks. The rows
    written."""
    params = {**source.params(), "org_id": org_id, "ns_id": ns_id}
    params |= _keys("lo", after) | _keys("hi", upto)
    sql = postings_sql(table, source, after is not None, upto is not None)
    return await c.execute(sql, params, dedup=False)


async def check(
    c: ch.ContentShardClient,
    table: Table,
    source: Source,
    org_id: int,
    ns_id: int,
    lo: datetime,
    hi: datetime,
) -> int:
    """How many of the source's rows of `table` in a range `copy` copies the target lacks
    (`check_sql`)."""
    row = await c.query_one(check_sql(table, source), _range(source, org_id, ns_id, lo, hi))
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


__all__ = [
    "ABORTED",
    "ENDS",
    "STEPS",
    "Move",
    "MoveEnded",
    "PostingKey",
    "Source",
    "Table",
    "abort",
    "check",
    "check_backup",
    "check_open",
    "claim_drop",
    "copy",
    "copy_postings",
    "copy_term_df",
    "copy_whole",
    "draining",
    "end_aborted",
    "end_from",
    "finish",
    "flipped_onto",
    "insert",
    "now",
    "open_move",
    "org_shards",
    "postings_bound",
    "sending",
    "sending_until",
    "sent",
    "source_lost_onto",
    "spans",
    "tables",
    "unclaimed",
]
