"""Usage fold-back worker.

Folds the SummingMergeTree usage totals (`loom.memory_usage_totals`) onto
the denormalized columns that ranking/promotion read:
`loom.memory_reinforcement.reinforcement_count` / `last_reinforced_at`
(search boost; a keyed side table the fact leg reads after
its fetch, so the vector table takes no lightweight UPDATE and keeps its
codes-first lazy read) and `loom.memory.evidence_count` / `recall_count` /
`last_recalled_at` (list score + auto-promote gate), and under the Postgres
authority the same three in `loom.memory_usage_counters`, beside the heads.

Every target is an *absolute* value recomputed from the full totals,
never an increment — so re-running the same totals is a fixed point and
crashes/restarts/overlapping passes converge instead of double-counting:

  - reinforcement_count := max(base, base + recall_total + evidence_total
    + used_weight * used_total + used_cited_weight * used_cited_total
    - harm_weight * harm_total), base being
    memory.reinforcement_count, the write-time value (never written here),
    which is what makes the absolute target derivable with no bookkeeping
    table. Evidence (positive memory.outcome) is folded in too so outcome
    drives the search-side reinforcement boost, not just the promote gate.
    `used` (the agent relied on the row — run.complete / memory.outcome
    outcome="used") is weighted by LOOM_MEMORY_USED_REINFORCEMENT_WEIGHT: a
    returned row is not a used row, and the boost should follow use, not
    exposure. `used_cited` (memory.ask's own credit for a key
    its answer cited) is weighted by
    LOOM_MEMORY_USED_CITED_REINFORCEMENT_WEIGHT (None = the `used` weight) and
    is read from the events table beside the identity row, since the totals
    view maps only `used`. `harm` (relied on, and the run ended badly)
    is weighted by LOOM_MEMORY_HARM_REINFORCEMENT_WEIGHT and subtracts; the
    floor at base means harm can cancel earned reinforcement but never
    pushes a row below its cosine rank.
  - last_reinforced_at := the later of the last recall and the newest usage
    event; for a memory with a compensation, the later of the last recall, the
    newest credit that still counts, and the memory's own last write. An
    absolute value, so a retraction moves it back.
  - last_recalled_at := greatest(existing, live max).
  - recall_count := greatest(existing, recall_total).
  - evidence_count := greatest(existing, 1 + evidence_total) — the +1 is
    the schema DEFAULT write-time credit.

greatest() preserves bulk-import-seeded counts until live traffic passes
them.

Two shapes matter for correctness and cost:

  - A statement that filters on memory_id reads the string id `AS mid`,
    never `AS memory_id`: a same-named alias shadows the column in a WHERE
    at its level, so `memory_id IN {ids:Array(UUID)}` would compare a String
    alias to UUIDs and match nothing, with green tests.
    `tests/unit/test_sql_alias_shadow.py` fails the build on that pattern
    anywhere under server/.
  - Writes are batched: one UPDATE per chunk of memories for `loom.memory`
    (cut again by the keys' rendered size), carrying the per-row targets as
    parallel arrays through `transform()`, and one INSERT per chunk into
    `loom.memory_reinforcement` (not a lightweight UPDATE on
    `loom.memory_embeddings`, whose patch parts would switch the codec's lazy
    read off for every fact leg). A pass of 1,000 memories is a handful of
    statements instead of 2,000; on ClickHouse Cloud each lightweight UPDATE
    is a patch part and the cost is per statement, not per row.

The watermark retains the boundary second. Every pass compares totals with
the destination counters: a concurrent full-version insert can carry counts
read before a fold and must be repaired even when no usage timestamp changes.
This is eventual reconciliation, not an atomic update of future versions. A
cursor on bumped_at, fixed-width identity digests, and memory_id pages through
ties and is saved in worker_status when the time budget is spent; a complete
pass saves its watermark there as a cursor with empty digests. A cold start
begins at the earlier of the earliest discrepancy and that saved watermark,
so a new leader folds what the last one had not reached, a retraction
included, which lowers totals and so shows as no discrepancy. Digests keep
supported identity sizes within its cursor limit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from clickhouse_connect.driver.external import ExternalData

from server.core import ch_params, pg
from server.core.ch_names import split_table
from server.core.datetimes import UNIX_EPOCH
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# Rows per UPDATE statement; keeps the transform() arrays and the IN list bounded.
UPDATE_CHUNK_ROWS = 500
# ClickHouse error codes that mean "lightweight UPDATE is not available here"
# (syntax / support disabled / not implemented). Only these earn the ALTER
# UPDATE fallback; a read-only replica (242), a Keeper session (999) or an
# unfinished load (341) is a transient the next pass retries — turning it into
# a heavy mutation queued in Keeper makes a Keeper incident worse.
_LIGHTWEIGHT_UNSUPPORTED_CODES = (48, 62, 344)

_UINT32_MAX = 2**32 - 1

_Cursor = tuple[datetime, str, str, str]
# Empty cursors preserve the supervisor's last value; an epoch cursor resets it (an
# empty totals table).
_RESET_CURSOR = json.dumps((UNIX_EPOCH.isoformat(), "", "", ""))

_watermark: datetime = UNIX_EPOCH
_watermark_derived: bool = False


class _CHClient(Protocol):
    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None: ...

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...

    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
        external_data: ExternalData | None = None,
    ) -> None: ...

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        *,
        required_columns: AbstractSet[str] = ...,
    ) -> None: ...


@dataclass(frozen=True)
class UsageFoldConfig:
    max_memories_per_pass: int = field(
        default_factory=lambda: settings.memory_usage_fold_max_memories_per_pass
    )
    pass_time_budget_seconds: float = field(
        default_factory=lambda: settings.memory_usage_fold_pass_time_budget_s
    )
    update_chunk_rows: int = UPDATE_CHUNK_ROWS


@dataclass
class UsageFoldResult:
    candidates: int = 0
    folded: int = 0
    # Totals rows whose memory no longer exists (tombstoned/erased) —
    # nothing to fold onto; the watermark advances past them.
    skipped_no_memory: int = 0
    batches: int = 0
    statements: int = 0
    watermark: datetime = UNIX_EPOCH
    # Unfinished mutations seen on loom.memory when the pass was skipped for
    # backpressure (0 = the pass ran).
    skipped_pending_mutations: int = 0
    # The `acted` derivation of this pass — (run, key) pairs
    # the join found, events emitted, the statement's wall clock.
    acted_candidates: int = 0
    acted_emitted: int = 0
    acted_ms: int = 0


def reset_watermark() -> None:
    """Reset the process-local watermarks (boot state). Test hook."""
    global _watermark, _watermark_derived, _acted_watermark, _acted_watermark_derived
    global _credits_warned
    _watermark = UNIX_EPOCH
    _watermark_derived = False
    _acted_watermark = UNIX_EPOCH
    _acted_watermark_derived = False
    _acted_recent.clear()
    _credits_warned = False


def current_watermark() -> datetime:
    return _watermark


def _utc(dt: datetime | None) -> datetime:
    """Normalize a CH-returned datetime to tz-aware UTC."""
    if dt is None:
        return UNIX_EPOCH
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _u32(n: int) -> int:
    return max(0, min(int(n), _UINT32_MAX))


def _lightweight_unsupported(e: BaseException) -> bool:
    """True only when the server says lightweight UPDATE itself is
    unavailable. Anything else — read-only replica, Keeper session, load
    still in progress, a genuine SQL error in our statement — propagates so the
    pass fails closed and retries next time from the same watermark."""
    msg = str(e)
    return any(f"Code: {code}." in msg for code in _LIGHTWEIGHT_UNSUPPORTED_CODES)


async def _apply_update(
    ch: _CHClient, table: str, set_clause: str, where: str, params: dict[str, Any]
) -> None:
    """Lightweight UPDATE; ALTER UPDATE only where lightweight is unsupported."""
    try:
        await ch.execute(f"UPDATE {table} SET {set_clause} WHERE {where}", params=params)
    except Exception as e:
        if not _lightweight_unsupported(e):
            raise
        await ch.execute(
            f"ALTER TABLE {table} UPDATE {set_clause} WHERE {where} SETTINGS mutations_sync = 0",
            params=params,
        )


async def _pending_mutations(ch: _CHClient, table: str) -> int:
    """Unfinished mutations on `table` at the connected replica; 0 when the
    probe itself fails (never block folding on an observability read)."""
    db, name = split_table(table)
    try:
        row = await ch.query_one(
            "SELECT count() AS n FROM system.mutations "
            "WHERE database = {db:String} AND table = {t:String} AND NOT is_done",
            params={"db": db, "t": name},
        )
    except Exception:  # noqa: BLE001 — a failed probe must not stop the fold
        return 0
    return int((row or {}).get("n") or 0)


def _used_weight() -> int:
    """How many recall-equivalents one `used` event is worth (settings)."""
    return max(0, int(settings.memory_used_reinforcement_weight))


def _used_cited_weight() -> int:
    """How many recall-equivalents one `used_cited` event (memory.ask's own
    credit for a key its answer cited) is worth. None (the
    default) = the `used` weight, so the split changes nothing by default; an
    explicit 0 records the self-credit without letting it rank."""
    raw = settings.memory_used_cited_reinforcement_weight
    return _used_weight() if raw is None else max(0, int(raw))


def _harm_weight() -> int:
    """How many recall-equivalents one `harm` event takes away (settings).
    None (the default) = the `used` weight, so the loop is symmetric; an
    explicit 0 counts harm without charging it."""
    raw = settings.memory_harm_reinforcement_weight
    return _used_weight() if raw is None else max(0, int(raw))


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    size = max(1, int(size))
    return [items[i : i + size] for i in range(0, len(items), size)]


@dataclass
class _Target:
    """One memory's absolute fold targets, resolved against its identity row."""

    memory_id: str
    org: str
    namespace: str
    agent: str
    user_id: str
    memory_key: str
    evidence: int  # loom.memory.evidence_count floor (1 + evidence_total)
    recall: int  # loom.memory.recall_count floor
    last_recalled: datetime  # UNIX_EPOCH when never recalled
    reinforcement: int | None  # None: no reinforcing activity, embeddings untouched
    last_activity: datetime


# A row's _fold_key in SQL.
_FOLD_KEY_SQL = "(org, namespace, toString(memory_id))"
# The rows of a set of fold keys: the pairs and ids prune (by the sort key, or by
# loom.memory's memory_id skip index); the keys pick each memory's own rows.
_FOLD_SCOPE = (
    "(org, namespace) IN {pairs:Array(Tuple(String, String))} "
    "AND memory_id IN {ids:Array(UUID)} "
    f"AND {_FOLD_KEY_SQL} IN {{keys:Array(Tuple(String, String, String))}}"
)


def _fold_key(org: Any, namespace: Any, memory_id: Any) -> tuple[str, str, str]:
    """A memory's identity in the fold: a namespace restored from another's snapshot
    holds the same memory ids."""
    return str(org), str(namespace), str(memory_id)


def _cursor_identity(org: Any, namespace: Any, memory_id: Any) -> tuple[str, str, str]:
    """Fixed-width sort components fit the supervisor's bounded cursor."""
    org, namespace, memory_id = _fold_key(org, namespace, memory_id)
    return (
        hashlib.sha256(org.encode()).hexdigest().upper(),
        hashlib.sha256(namespace.encode()).hexdigest().upper(),
        memory_id,
    )


def _scope_params(keys: list[tuple[str, str, str]]) -> dict[str, Any]:
    """`_FOLD_SCOPE`'s parameters. `keys` stays in the caller's order: the UPDATE's
    transform() pairs it with the targets by position."""
    return {
        "pairs": sorted({(org, ns) for org, ns, _ in keys}),
        "ids": sorted({mid for _, _, mid in keys}),
        "keys": keys,
    }


def _counters(row: dict[str, Any]) -> tuple[int, int, datetime | None]:
    """A totals row's evidence_count, recall_count and last_recalled_at, None when never
    recalled. Both stores take their counters from here."""
    last_recalled = _utc(row.get("last_recalled"))
    return (
        _u32(1 + int(row.get("evidence_total") or 0)),
        _u32(int(row.get("recall_total") or 0)),
        None if last_recalled <= UNIX_EPOCH else last_recalled,
    )


def _targets(
    rows: list[dict[str, Any]], by_id: dict[tuple[str, str, str], list[dict[str, Any]]]
) -> list[_Target]:
    out: list[_Target] = []
    used_w = _used_weight()
    used_cited_w = _used_cited_weight()
    harm_w = _harm_weight()
    for row in rows:
        recall_total = int(row.get("recall_total") or 0)
        evidence_total = int(row.get("evidence_total") or 0)
        used_total = int(row.get("used_total") or 0)
        harm_total = int(row.get("harm_total") or 0)
        evidence, recall, recalled_at = _counters(row)
        # The UPDATE's DateTime array carries no NULL: the epoch stands for never recalled.
        last_recalled = recalled_at or UNIX_EPOCH
        # Every key holding the id in that namespace (one restored into itself under
        # another agent holds two): the totals cannot tell them apart.
        for ident in by_id.get(_fold_key(row["org"], row["namespace"], row["memory_id"]), []):
            # memory.ask's cited-key credit rides the identity row
            # (the totals view maps only `used` into used_count; `used_cited` is
            # summed from the events beside the identity read, one statement).
            used_cited_total = int(ident.get("used_cited_total") or 0)
            retracted = int(ident.get("retractions") or 0) > 0
            # Harm counts as activity so the floor below is applied, not skipped; a
            # retraction does too, so a memory whose every credit it cancelled gets
            # its base back instead of keeping the last folded boost.
            reinforcing = (
                recall_total > 0
                or evidence_total > 0
                or used_total > 0
                or used_cited_total > 0
                or harm_total > 0
                or retracted
            )
            # Neither a compensation nor the label it cancelled is activity: a retracted
            # memory's clock is the later of its newest credit that still counts and its
            # own last write (each memory.set restamps it), so a retraction never lifts
            # the boost it lowers.
            bumped = (
                max(_utc(ident.get("last_credited")), _utc(ident.get("written_at")))
                if retracted
                else _utc(row.get("bumped"))
            )
            base_rc = int(ident.get("reinforcement_count") or 1)
            out.append(
                _Target(
                    memory_id=str(row["memory_id"]),
                    org=str(ident["org"]),
                    namespace=str(ident["namespace"]),
                    agent=str(ident["agent"]),
                    user_id=str(ident["user_id"]),
                    memory_key=str(ident["memory_key"]),
                    evidence=evidence,
                    recall=recall,
                    last_recalled=last_recalled,
                    # Harm subtracts, floored at the write-time base: a memory the
                    # agent relied on in failed runs loses the reinforcement it
                    # earned, never its cosine rank, and is never deleted here.
                    reinforcement=(
                        _u32(
                            max(
                                base_rc,
                                base_rc
                                + recall_total
                                + evidence_total
                                + used_w * used_total
                                + used_cited_w * used_cited_total
                                - harm_w * harm_total,
                            )
                        )
                        if reinforcing
                        else None
                    ),
                    # Both recall AND positive-outcome (evidence) feed the
                    # search-side reinforcement signal; last_reinforced_at, which
                    # the rank's efficacy-decay term reads, is the later of the
                    # last recall and `bumped`: for a retracted memory, the
                    # later of the last recall, the newest credit that still
                    # counts, and the memory's own last write.
                    last_activity=max(last_recalled, bumped),
                )
            )
    return out


async def _fold_memory_rows(ch: _CHClient, targets: list[_Target], chunk: int) -> int:
    """loom.memory: one UPDATE per chunk of memories, across every (org, namespace)."""
    # A memory two keys hold is one entry: its counters come from its totals alone.
    memories = {_fold_key(t.org, t.namespace, t.memory_id): t for t in targets}
    statements = 0
    for batch in _chunks(list(memories), chunk):
        # Cut again by the keys' rendered size: org and namespace names have no fixed width.
        for keys in ch_params.chunks(batch):
            await _update_memory_counters(ch, [memories[k] for k in keys])
            statements += 1
    return statements


async def _fold_postgres_counters(rows: list[dict[str, Any]], chunk: int) -> None:
    """Raise the batch's counters in Postgres's counter rows straight from its totals
    rows, one statement per chunk. `pg_memory.fold_usage` keys them by (org, namespace,
    memory_id) and checks the live head itself, so no identity read is needed."""
    if not pg.enabled():
        return
    from server.memory.store import pg_memory

    for part in _chunks(rows, chunk):
        await pg_memory.fold_usage(
            [(str(r["org"]), str(r["namespace"]), str(r["memory_id"]), *_counters(r)) for r in part]
        )


async def _update_memory_counters(ch: _CHClient, part: list[_Target]) -> None:
    """One UPDATE of `part`'s counters."""
    keys = [_fold_key(t.org, t.namespace, t.memory_id) for t in part]
    pick = f"transform({_FOLD_KEY_SQL}, {{keys:Array(Tuple(String, String, String))}}, "
    # last_recalled_at is Nullable: never-recalled rows must stay NULL,
    # so the sentinel epoch means "leave the column alone".
    lra = f"{pick}{{lras:Array(DateTime)}}, toDateTime(0))"
    set_clause = (
        f"evidence_count = greatest(evidence_count, {pick}{{evs:Array(UInt32)}}, toUInt32(0))), "
        f"recall_count = greatest(recall_count, {pick}{{rcls:Array(UInt32)}}, toUInt32(0))), "
        f"last_recalled_at = multiIf({lra} = toDateTime(0), last_recalled_at, "
        f"last_recalled_at IS NULL, {lra}, greatest(last_recalled_at, {lra}))"
    )
    await _apply_update(
        ch,
        "loom.memory",
        set_clause,
        f"{_FOLD_SCOPE} AND tombstoned_at IS NULL",
        {
            **_scope_params(keys),
            "evs": [t.evidence for t in part],
            "rcls": [t.recall for t in part],
            "lras": [t.last_recalled for t in part],
        },
    )


async def _fold_reinforcement_rows(ch: _CHClient, targets: list[_Target], chunk: int) -> int:
    """loom.memory_reinforcement: one INSERT per chunk of the
    targets that carry reinforcing activity, one row per fold identity (org,
    namespace, agent, user_id, memory_key; every session's row of the key
    reads the same value). The row carries the ABSOLUTE target, so a re-fold collapses to
    itself under the table's ReplacingMergeTree(version). Nothing here
    touches loom.memory_embeddings: a lightweight UPDATE there leaves a
    patch part that switches the fact leg's codes-first read off."""
    from server.memory.app.reinforcement import build_reinforcement_row, insert_reinforcement_rows

    live = [t for t in targets if t.reinforcement is not None]
    if not live:
        return 0  # no reinforcing activity of any kind — nothing to fold
    statements = 0
    for part in _chunks(live, chunk):
        # One key may carry several memory_ids (versions); all targets for a
        # key are absolute so any is correct, and the newest version wins.
        rows = [
            build_reinforcement_row(
                org=t.org,
                namespace=t.namespace,
                agent=t.agent,
                user_id=t.user_id,
                memory_key=t.memory_key,
                reinforcement_count=int(t.reinforcement or 1),
                last_reinforced_at=t.last_activity.replace(tzinfo=None)
                if t.last_activity.tzinfo is not None
                else t.last_activity,
            )
            for t in part
        ]
        await insert_reinforcement_rows(rows, ch=ch)
        statements += 1
    return statements


async def _derive_watermark(ch: _CHClient, hwm: datetime) -> datetime:
    """Reconcile from the earliest totals row ahead of a live memory. Targets
    are absolute, so the join is exact for the two counters that live on
    `loom.memory`; `used`-only activity has no destination counter there
    and re-folds when its row is next bumped. With no discrepancy, retain the
    high water mark's second for usage that becomes visible after this read."""
    row = await ch.query_one(
        f"""
        SELECT min(t.bumped) AS first_unfolded
        FROM (
            SELECT org, namespace, memory_id,
                   sum(recall_count)   AS recall_total,
                   sum(evidence_count) AS evidence_total,
                   max(last_recalled_at) AS last_recalled,
                   max(bumped_at)      AS bumped
            FROM loom.memory_usage_totals
            GROUP BY org, namespace, memory_id
        ) AS t
        INNER JOIN (
            SELECT org, namespace, memory_id, recall_count, evidence_count, last_recalled_at
            FROM loom.memory FINAL
            WHERE tombstoned_at IS NULL
        ) AS m ON m.org = t.org AND m.namespace = t.namespace AND m.memory_id = t.memory_id
        WHERE least(t.recall_total, {_UINT32_MAX}) > m.recall_count
           OR (1 + least(t.evidence_total, {_UINT32_MAX - 1})) > m.evidence_count
           OR t.last_recalled > coalesce(m.last_recalled_at, toDateTime(0))
        """
    )
    first = _utc((row or {}).get("first_unfolded"))
    if first <= UNIX_EPOCH:
        return max(UNIX_EPOCH, hwm - timedelta(seconds=1))
    return first - timedelta(seconds=1)


# The identity read of a batch: each (org, namespace, memory_id)'s keys, fold identity
# and write-time base. The totals view maps only `used` into used_count, so memory.ask's
# `used_cited` credit is summed here, beside run.retract_credit's compensations: their
# count, and the newest `credited_at` of a credit that still counts, which stands for the
# totals' `bumped_at` (a compensation's own time) as the memory's last activity.
IDENTITY_STATEMENT = f"""
        SELECT toString(m.memory_id) AS mid, m.org AS org, m.namespace AS namespace,
               m.agent AS agent, m.user_id AS user_id, m.memory_key AS memory_key,
               m.reinforcement_count AS reinforcement_count,
               coalesce(c.used_cited_total, 0) AS used_cited_total,
               coalesce(c.retractions, 0) AS retractions,
               coalesce(c.last_credited, toDateTime(0)) AS last_credited,
               -- the memory's own write: the clock of a retracted memory nothing else counts for
               m.last_reinforced_at AS written_at
        FROM (
            SELECT memory_id, org, namespace, agent, user_id, memory_key, reinforcement_count,
                   last_reinforced_at
            FROM loom.memory FINAL
            WHERE {_FOLD_SCOPE} AND tombstoned_at IS NULL
        ) AS m
        LEFT JOIN (
            SELECT org, namespace, memory_id,
                   sumIf(net, event_type = 'used_cited') AS used_cited_total,
                   sum(cancels) AS retractions,
                   maxIf(newest, net > 0) AS last_credited
            FROM (
                SELECT org, namespace, memory_id, event_type,
                       max(credited_at) AS newest,
                       sum(event_count) AS net, countIf(event_count < 0) AS cancels
                FROM loom.memory_usage_events
                -- Recalls, most of the events, are neither a credit nor a compensation, and
                -- their newest time is the totals' last_recalled, which the clock already takes.
                PREWHERE event_type != 'recall'
                WHERE {_FOLD_SCOPE}
                -- A credit time a compensation names (among the batch's negative events')
                -- nets on its own, so a cancelled label adds no time; any other event is
                -- never cancelled and sums once per memory and kind. The match is on the
                -- kind and the credit time alone: a user erasure rewrites a label's run and
                -- principal one part at a time, so a label and its compensation can differ
                -- there for a while. It leaves out org and namespace too: another scope's
                -- event of a shared id is at most netted on its own, which gives the same
                -- answer.
                GROUP BY org, namespace, memory_id, event_type,
                         if((memory_id, event_type, credited_at)
                                IN (SELECT memory_id, event_type, credited_at
                                    FROM loom.memory_usage_events
                                    PREWHERE event_count < 0
                                    WHERE {_FOLD_SCOPE}),
                            credited_at,
                            toDateTime(0))
            )
            GROUP BY org, namespace, memory_id
        ) AS c ON c.org = m.org AND c.namespace = m.namespace AND c.memory_id = m.memory_id
"""


async def _fold_batch(
    ch: _CHClient,
    cfg: UsageFoldConfig,
    result: UsageFoldResult,
    after: _Cursor,
) -> _Cursor | None:
    """Fold one batch; return its tie-break cursor if more rows may remain."""
    global _watermark
    # Backpressure: while loom.memory already carries a queue of unfinished mutations,
    # folding more only lengthens it. Skip the pass, Postgres included; the watermark
    # stays, so the first pass after the backlog clears folds the same rows into both.
    pending = await _pending_mutations(ch, "loom.memory")
    if pending > settings.memory_usage_fold_max_pending_mutations:
        result.skipped_pending_mutations = pending
        log.warning(
            "usage_fold: %d unfinished mutations on loom.memory "
            "(cap %d); skipping this pass, watermark held at %s",
            pending,
            settings.memory_usage_fold_max_pending_mutations,
            _watermark.isoformat(),
        )
        return None
    # Absolute totals per memory. The HAVING filter must come AFTER
    # the GROUP BY (a row-level bumped_at predicate would drop the
    # older unmerged SummingMergeTree part-rows of a freshly-bumped
    # memory and undercount its total). A memory a retraction netted to
    # zero still has its row after the merge, which drops a row whose
    # summed columns are all zero only when it has no aggregate column:
    # `bumped_at` and `last_recalled_at` are SimpleAggregateFunction(max),
    # so the row stays (as plain DateTime columns they would not keep it).
    rows = await ch.query_all(
        """
        SELECT org, namespace, toString(memory_id) AS memory_id,
               sum(recall_count)     AS recall_total,
               sum(evidence_count)   AS evidence_total,
               sum(used_count)       AS used_total,
               sum(harm_count)       AS harm_total,
               max(last_recalled_at) AS last_recalled,
               max(bumped_at)        AS bumped
        FROM loom.memory_usage_totals
        GROUP BY org, namespace, memory_id
        HAVING bumped > {wm:DateTime}
           AND (bumped, hex(SHA256(org)), hex(SHA256(namespace)), memory_id)
               > {after:Tuple(DateTime, String, String, String)}
        ORDER BY bumped ASC, hex(SHA256(org)) ASC, hex(SHA256(namespace)) ASC, memory_id ASC
        LIMIT {lim:UInt32}
        """,
        params={"wm": _watermark, "after": after, "lim": int(cfg.max_memories_per_pass)},
    )
    result.candidates += len(rows)
    if not rows:
        return None
    result.batches += 1
    # Postgres first: a new leader finds unfolded rows by ClickHouse's counters alone
    # (`_derive_watermark`), so a Postgres failure must stop the batch before ClickHouse
    # takes it.
    await _fold_postgres_counters(rows, cfg.update_chunk_rows)

    # Resolve each (org, namespace, memory_id) to the keys holding it, with their
    # write-time reinforcement base, via loom.memory FINAL (loom.memory_reinforcement is
    # keyed by the identity tuple, not memory_id).
    by_id: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for keys in ch_params.chunks(
        [_fold_key(r["org"], r["namespace"], r["memory_id"]) for r in rows]
    ):
        for r in await ch.query_all(IDENTITY_STATEMENT, params=_scope_params(keys)):
            by_id.setdefault(_fold_key(r["org"], r["namespace"], r["mid"]), []).append(r)
    targets = _targets(rows, by_id)
    skipped = sum(_fold_key(r["org"], r["namespace"], r["memory_id"]) not in by_id for r in rows)
    result.skipped_no_memory += skipped

    if targets:
        result.statements += await _fold_memory_rows(ch, targets, cfg.update_chunk_rows)
        result.statements += await _fold_reinforcement_rows(ch, targets, cfg.update_chunk_rows)
        result.folded += len(rows) - skipped

    # Advance the watermark only after every fold in the batch landed — a
    # partial batch re-folds from the old watermark, which is safe because
    # targets are absolute.
    cursor = max(
        (_utc(r["bumped"]), *_cursor_identity(r["org"], r["namespace"], r["memory_id"]))
        for r in rows
    )
    # Every batch retains the boundary second for the next pass. The cursor
    # makes progress within this pass without dropping ties past the LIMIT.
    _watermark = max(UNIX_EPOCH, cursor[0] - timedelta(seconds=1))
    return cursor if len(rows) >= int(cfg.max_memories_per_pass) else None


def _resume_after(watermark: datetime) -> _Cursor:
    """Resume a partial scan unless reconciliation found an earlier second."""
    try:
        saved = json.loads(pass_context.resume_cursor() or "[]")
        if isinstance(saved, list) and len(saved) == 4 and all(isinstance(v, str) for v in saved):
            at, org_hash, namespace_hash, mid = saved
            bumped = _utc(datetime.fromisoformat(at))
            if bumped > UNIX_EPOCH and bumped - timedelta(seconds=1) <= watermark:
                return bumped, org_hash, namespace_hash, mid
    except ValueError:
        pass  # A truncated cursor restarts from destination reconciliation.
    return UNIX_EPOCH, "", "", ""


# ---------------------------------------------------------------- acted
#
# `recall` says a row was returned; `used` says the agent
# relied on it, and only memory.ask's citations and run.complete write it.
# `acted` is the server's own observation of reliance: a key a run was shown
# that the same run then rewrote (a new version, or a tombstone), named as
# the canonical of a `duplicate` row it wrote (a restatement under a run
# inserts, so the pointer exists), or superseded through a write. One
# statement per pass joins memory_exposures.returned_keys (the read side,
# keyed by run) to memory_versions(run_id) (the write side); the keys resolve to
# ids through newest_key_ids, the key→id funnel, one call per org.
# event_type is LowCardinality(String), so no DDL; the totals view ignores this
# kind, so ranking is untouched.
#
# The watermark is on the write's created_at, process-local like the fold's;
# on a cold start it is the last `acted` event's time (else a day back). The
# statement re-reads a lag window each pass, so an insert that became visible
# late is still credited. The pairs credited are committed to
# loom.usage_acted_credits before their events, so a new leader re-reading the
# window credits none of them twice (the in-process set covers a schema
# without that table).

# How far back a run's exposures are read for the writes of one pass: a
# session can be shown a key hours before it acts on it.
ACTED_EXPOSURE_LOOKBACK_SECONDS = 24 * 3600
# Writes are re-read this far behind the pass clock (async inserts, the
# events-stream flush) before the watermark moves past them.
ACTED_WRITE_LAG_SECONDS = 120

_acted_watermark: datetime = UNIX_EPOCH
_acted_watermark_derived: bool = False
# (org, namespace, run_id, key) of an acted write.
_Pair = tuple[str, str, str, str]
# The pairs credited inside the current lag window.
_acted_recent: set[_Pair] = set()
_credits_warned = False

ACTED_CREDITS_TABLE = "loom.usage_acted_credits"
ACTED_CREDITS_SQL = """
SELECT toString(pair_sha256) AS pair_sha256
FROM loom.usage_acted_credits
WHERE first_write > {since:DateTime}
"""

ACTED_STATEMENT = """
WITH
expk AS (
    SELECT org, namespace, run_id, k AS memory_key, min(ts) AS first_seen
    FROM loom.memory_exposures
    ARRAY JOIN returned_keys AS k
    WHERE ts > {since_exp:DateTime} AND run_id NOT IN ('-', '')
    GROUP BY org, namespace, run_id, k
),
w AS (
    SELECT org, namespace, run_id, agent, memory_key, toString(memory_id) AS mid,
           duplicate_of, created_at, tombstoned_at IS NOT NULL AS deleted
    FROM loom.memory_versions
    WHERE created_at > {since:DateTime} AND run_id NOT IN ('-', '')
      AND (org, namespace, run_id) IN (SELECT org, namespace, run_id FROM expk)
),
canon AS (
    SELECT org, namespace, toString(memory_id) AS mid, superseded_by, memory_key
    FROM loom.memory_versions
    WHERE (org, namespace) IN (SELECT org, namespace FROM w)
      AND (toString(memory_id) IN (SELECT duplicate_of FROM w WHERE duplicate_of != '')
           OR superseded_by IN (SELECT mid FROM w))
),
hits AS (
    SELECT w.org AS org, w.namespace AS namespace, w.run_id AS run_id,
           w.memory_key AS acted_key, if(w.deleted, 'deleted', 'revised') AS how,
           w.agent AS agent, w.created_at AS at
    FROM w
    INNER JOIN expk ON expk.org = w.org AND expk.namespace = w.namespace
                   AND expk.run_id = w.run_id AND expk.memory_key = w.memory_key
    WHERE w.created_at > expk.first_seen
    UNION ALL
    SELECT w.org, w.namespace, w.run_id, c.memory_key, 'duplicate_of', w.agent, w.created_at
    FROM w
    INNER JOIN canon AS c ON c.org = w.org AND c.namespace = w.namespace
                         AND c.mid = w.duplicate_of
    INNER JOIN expk ON expk.org = w.org AND expk.namespace = w.namespace
                   AND expk.run_id = w.run_id AND expk.memory_key = c.memory_key
    WHERE w.duplicate_of != '' AND w.created_at > expk.first_seen
    UNION ALL
    SELECT w.org, w.namespace, w.run_id, c.memory_key, 'superseded', w.agent, w.created_at
    FROM w
    INNER JOIN canon AS c ON c.org = w.org AND c.namespace = w.namespace
                         AND c.superseded_by = w.mid
    INNER JOIN expk ON expk.org = w.org AND expk.namespace = w.namespace
                   AND expk.run_id = w.run_id AND expk.memory_key = c.memory_key
    WHERE c.memory_key != w.memory_key AND w.created_at > expk.first_seen
)
SELECT h.org AS org, h.namespace AS namespace, h.run_id AS run_id,
       h.acted_key AS acted_key, any(h.how) AS how, any(h.agent) AS agent,
       min(h.at) AS first_write
FROM hits AS h
GROUP BY org, namespace, run_id, acted_key
ORDER BY first_write ASC
LIMIT {lim:UInt32}
"""


def current_acted_watermark() -> datetime:
    return _acted_watermark


async def _derive_acted_watermark(ch: _CHClient, now: datetime) -> datetime:
    """Cold start: just behind the last `acted` event ever emitted; a day back
    when none exists (nothing before this record was threaded)."""
    row = await ch.query_one(
        "SELECT max(ts) AS last FROM loom.memory_usage_events WHERE event_type = 'acted'"
    )
    last = _utc((row or {}).get("last"))
    if last <= UNIX_EPOCH:
        return now - timedelta(days=1)
    return last - timedelta(seconds=ACTED_WRITE_LAG_SECONDS)


def _warn_credits_once(what: str, e: BaseException) -> None:
    global _credits_warned
    if not _credits_warned:
        _credits_warned = True
        log.warning(
            "usage fold: %s %s failed (%s); `acted` dedup is process-local until it works",
            what,
            ACTED_CREDITS_TABLE,
            e,
        )


def _pair_sha256(pair: _Pair) -> str:
    """A credit mark names its (org, namespace, run, key) by hash only, so the
    table holds no memory content for the erasure saga to chase."""
    return hashlib.sha256("\x00".join(pair).encode()).hexdigest()


async def _lookup_org_ids(
    ch: _CHClient, pairs: Iterable[_Pair], pass_budget_s: float
) -> dict[str, list[dict[str, Any]]]:
    """The ids each org's keys resolve to, one lookup per org, within a quarter of the pass's
    time budget. The orgs whose lookup failed are tried once more after the others; an org
    missing from the answer failed twice or was skipped when the budget ran out."""
    from server.memory.store.usage import newest_key_ids

    keys_by_org: dict[str, dict[str, set[str]]] = {}
    for org, ns, _run, key in pairs:
        keys_by_org.setdefault(org, {}).setdefault(ns, set()).add(key)
    deadline = time.monotonic() + pass_budget_s / 4
    ids: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, Exception] = {}

    async def look_up(orgs: Iterable[str]) -> list[str]:
        """Look each org up while the budget lasts; the orgs whose lookup failed."""
        failed = []
        for org in orgs:
            if time.monotonic() >= deadline:
                break
            pass_context.check_stop()
            try:
                ids[org] = await newest_key_ids(org, keys_by_org[org], ch=ch)
            except Exception as e:  # noqa: BLE001 — the fold goes on without this org's credits
                if not errors:  # an outage fails every org: one line, the counts below
                    log.warning("usage fold: acted id lookup failed for org %s: %s", org, e)
                errors[org] = e
                failed.append(org)
        return failed

    failed_twice = await look_up(await look_up(keys_by_org))
    for org in failed_twice:
        pass_context.note_failure(errors[org], "acted lookup")
    skipped = len(keys_by_org) - len(ids) - len(failed_twice)
    if skipped:
        spent = TimeoutError("acted lookups spent their share of the pass budget")
        pass_context.note_failure(spent, "acted lookup budget")
    if failed_twice or skipped:
        log.warning(
            "usage fold: acted pairs of %d of %d orgs left uncredited: %d failed twice, "
            "%d skipped when the budget ran out",
            len(failed_twice) + skipped,
            len(keys_by_org),
            len(failed_twice),
            skipped,
        )
    return ids


async def _credited_pairs(ch: _CHClient, since: datetime) -> set[str]:
    """The pair hashes some leader already credited for writes past `since`. Read
    sequentially consistent: a new leader may reach a replica that has not seen
    the marks its predecessor committed."""
    from server.core.ch import sequential_reads

    try:
        with sequential_reads():
            rows = await ch.query_all(ACTED_CREDITS_SQL, params={"since": since})
    except Exception as e:  # noqa: BLE001 — a schema without the table falls back to memory
        _warn_credits_once("read of", e)
        return set()
    return {str(r["pair_sha256"]) for r in rows}


async def _record_credits(ch: _CHClient, marks: list[dict[str, Any]]) -> None:
    """Commit the credit marks before the (buffered) events: a leader that
    dies in between loses a credit rather than giving it twice."""
    try:
        await ch.insert(
            ACTED_CREDITS_TABLE,
            marks,
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
    except Exception as e:  # noqa: BLE001 — the credit still goes out, deduped in-process
        _warn_credits_once("insert into", e)


async def acted_pass(
    ch: _CHClient,
    result: UsageFoldResult | None = None,
    *,
    pass_budget_s: float,
    now: datetime | None = None,
) -> UsageFoldResult:
    """Derive and emit this pass's `acted` events. One join statement, one key→id
    lookup per org (two for a failed one) within a quarter of `pass_budget_s`, buffered
    inserts."""
    global _acted_watermark, _acted_watermark_derived, _acted_recent
    result = result or UsageFoldResult()
    now = now or datetime.now(UTC)
    started = time.monotonic()
    if not _acted_watermark_derived and _acted_watermark <= UNIX_EPOCH:
        _acted_watermark = await _derive_acted_watermark(ch, now)
        _acted_watermark_derived = True
        log.info("usage fold: acted watermark derived as %s", _acted_watermark.isoformat())
    since = _acted_watermark
    rows = await ch.query_all(
        ACTED_STATEMENT,
        params={
            "since": since,
            "since_exp": since - timedelta(seconds=ACTED_EXPOSURE_LOOKBACK_SECONDS),
            "lim": settings.memory_usage_fold_acted_max_rows_per_pass,
        },
    )
    result.acted_candidates += len(rows)
    credited = await _credited_pairs(ch, since) if rows else set()
    seen_now: set[_Pair] = set()
    # Per (org, agent): its new pairs, each with its credit mark.
    pending: dict[tuple[str, str], list[tuple[_Pair, dict[str, Any]]]] = {}
    for r in rows:
        pair = (str(r["org"]), str(r["namespace"]), str(r["run_id"]), str(r["acted_key"]))
        seen_now.add(pair)
        digest = _pair_sha256(pair)
        if pair in _acted_recent or digest in credited:
            continue
        credited.add(digest)
        mark = {
            "pair_sha256": digest,
            "first_write": _utc(r.get("first_write")).replace(tzinfo=None),
        }
        org_agent = (pair[0], str(r.get("agent") or ""))
        pending.setdefault(org_agent, []).append((pair, mark))
    new_pairs = [pair for bucket in pending.values() for pair, _mark in bucket]
    ids_by_org = await _lookup_org_ids(ch, new_pairs, pass_budget_s)
    # An org's pairs without ids stay unmarked for the next pass, which re-reads only
    # ACTED_WRITE_LAG_SECONDS back: its pairs older than that are lost.
    seen_now -= {pair for pair in new_pairs if pair[0] not in ids_by_org}
    # A leader overlapping this one may have marked some of these pairs while the lookups
    # ran: those credits are its own.
    taken = await _credited_pairs(ch, since) if ids_by_org else set()
    marks: list[dict[str, Any]] = []
    emits: list[tuple[str, str, list[dict[str, Any]]]] = []
    for (org, agent), bucket in pending.items():
        if org not in ids_by_org:
            continue
        ours = [(pair, mark) for pair, mark in bucket if mark["pair_sha256"] not in taken]
        keys = {(pair[1], pair[3]) for pair, _mark in ours}
        marks.extend(mark for _pair, mark in ours)
        ids = [r for r in ids_by_org[org] if (str(r["namespace"]), str(r["memory_key"])) in keys]
        emits.append((org, agent, ids))
    if marks:
        await _record_credits(ch, marks)
    from server.memory.store.usage import record_usage_for_rows

    # A pass that stops between the marks and the events loses those credits.
    for org, agent, ids in emits:
        result.acted_emitted += await record_usage_for_rows(
            org, ids, event_type="acted", agent=agent, ch=ch
        )
    full = len(rows) >= settings.memory_usage_fold_acted_max_rows_per_pass
    if full:
        # A full page: hold the watermark at the last write credited so the
        # next pass continues from there (the remembered pairs stop the
        # overlap from double-crediting).
        last_write = max((_utc(r.get("first_write")) for r in rows), default=since)
        new_wm = last_write - timedelta(seconds=ACTED_WRITE_LAG_SECONDS)
        _acted_watermark = new_wm if new_wm > since else since
    else:
        _acted_watermark = max(since, now - timedelta(seconds=ACTED_WRITE_LAG_SECONDS))
    _acted_recent = seen_now
    result.acted_ms = int((time.monotonic() - started) * 1000)
    return result


async def run_pass(
    cfg: UsageFoldConfig | None = None,
    ch: _CHClient | None = None,
) -> UsageFoldResult:
    """Reconcile destination counters, then fold batches within the time budget."""
    global _watermark, _watermark_derived
    cfg = cfg or UsageFoldConfig()
    result = UsageFoldResult(watermark=_watermark)
    started = time.monotonic()

    with record_pass("usage_fold") as rec:

        def _done(outcome: dict[str, Any]) -> UsageFoldResult:
            result.watermark = _watermark
            rec.outcome = {
                **outcome,
                "acted_candidates": result.acted_candidates,
                "acted_emitted": result.acted_emitted,
                "acted_ms": result.acted_ms,
            }
            return result

        if ch is None:
            from server.core.ch import get_client

            ch = get_client()

        # The `acted` derivation rides the same pass. It reads
        # its own tables and fails open — a broken join must not stop the
        # fold, and vice versa; a failed one makes the pass partial.
        try:
            await acted_pass(ch, result, pass_budget_s=cfg.pass_time_budget_seconds)
        except Exception as e:  # noqa: BLE001 — telemetry never stops the fold
            log.warning("usage fold: acted pass failed (non-fatal): %s", e)
            pass_context.note_failure(e, "acted")

        # Only an empty totals table can skip destination reconciliation: a
        # stale version may have replaced folded counts without another event.
        probe = await ch.query_one("SELECT max(bumped_at) AS hwm FROM loom.memory_usage_totals")
        hwm = _utc((probe or {}).get("hwm"))
        if hwm <= UNIX_EPOCH:
            pass_context.set_cursor(_RESET_CURSOR)
            return _done({"candidates": 0, "folded": 0, "skipped_no_memory": 0})

        resume = await _derive_watermark(ch, hwm)
        _watermark = min(_watermark, resume) if _watermark_derived else resume
        _watermark_derived = True

        after = _resume_after(_watermark)
        if after[0] > UNIX_EPOCH:
            _watermark = min(_watermark, after[0] - timedelta(seconds=1))
        pass_context.set_cursor(json.dumps((after[0].isoformat(), *after[1:])))
        while True:
            pass_context.check_stop()
            cursor = await _fold_batch(ch, cfg, result, after)
            if cursor is None:
                if not result.skipped_pending_mutations:
                    # Rows from the watermark's next second on: what a new leader's cold
                    # start resumes from, the same rows this process folds next.
                    resume_at = _watermark + timedelta(seconds=1)
                    pass_context.set_cursor(json.dumps((resume_at.isoformat(), "", "", "")))
                break
            after = cursor
            pass_context.set_cursor(json.dumps((after[0].isoformat(), *after[1:])))
            if time.monotonic() - started >= float(cfg.pass_time_budget_seconds):
                log.info("usage fold: time budget spent, resuming next pass")
                break

        log.info(
            "usage fold pass: candidates=%d folded=%d skipped_no_memory=%d "
            "batches=%d statements=%d watermark=%s",
            result.candidates,
            result.folded,
            result.skipped_no_memory,
            result.batches,
            result.statements,
            _watermark.isoformat(),
        )
        return _done(
            {
                "candidates": result.candidates,
                "folded": result.folded,
                "skipped_no_memory": result.skipped_no_memory,
                "batches": result.batches,
                "statements": result.statements,
                "watermark": _watermark.isoformat(),
            }
        )


__all__ = [
    "ACTED_STATEMENT",
    "IDENTITY_STATEMENT",
    "UsageFoldConfig",
    "UsageFoldResult",
    "acted_pass",
    "current_acted_watermark",
    "current_watermark",
    "reset_watermark",
    "run_pass",
]
