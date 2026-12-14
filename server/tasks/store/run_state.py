"""SQL for `loom.run_state`: one row per run begun with run.begin, the run's live state.

ReplacingMergeTree(version) on (org, namespace, run_id). Every write is a whole row with
an explicit version (docs/architecture/run-coordination.md#the-version-rule): the DDL
default is ClickHouse's clock, and a second clock would let a late report undo a begin or
a close, so `insert_state` refuses a row without one. A read that a write is based on runs
under the caller's `own_write_reads()`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from server.core.ch_writes import batched_insert_settings
from server.core.repo_base import query_all_sliced
from server.tasks.store.rows import RunStateRow

# Every DDL column, in DDL order, version last.
RUN_STATE_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
    "actor",
    "source_class",
    "client",
    "repo_id",
    "repo_name",
    "branch",
    "head_sha",
    "base_commit",
    "task_id",
    "task_inbox",
    "status",
    "closed_at",
    "presence",
    "turn_open",
    "turn_changed_at",
    "waiting",
    "waiting_since",
    "signal_seq",
    "live_signal_at",
    "last_activity_at",
    "doing",
    "last_action",
    "started_at",
    "updated_at",
    "version",
)
_SELECT = ", ".join(RUN_STATE_COLUMNS)
# A `states_of` slice holds at most about 5,400 pairs (64 KiB of the shortest ids), so a
# slice is never cut short by its LIMIT.
STATES_LIMIT = 10_000  # not a setting: derived from FIELD_BYTES, one row a pair


async def fetch_state(ch: Any, org: str, ns: str, run_id: str) -> RunStateRow | None:
    """The run's newest live-state row; None when it has none. A caller that writes after
    it reads under `own_write_reads()`."""
    row = await ch.query_one(
        f"""
        SELECT {_SELECT} FROM loom.run_state FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}} AND run_id = {{rid:String}}
        LIMIT 1
        """,
        params={"org": org, "ns": ns, "rid": run_id},
    )
    return cast("RunStateRow | None", row)


async def states_of(
    ch: Any, org: str, pairs: Sequence[tuple[str, str]], *, live_within_s: int = 0
) -> list[RunStateRow]:
    """The live-state rows of the `(namespace, run_id)` pairs; with `live_within_s`, only
    those of active runs with activity in that many seconds. The pairs are bound a slice at
    a time, and each row depends on one pair."""
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT {_SELECT} FROM loom.run_state FINAL
        PREWHERE org = {{org:String}}
             AND (namespace, run_id) IN {{pairs:Array(Tuple(String, String))}}
        WHERE {{live:UInt32}} = 0
           OR (status = 'active'
               AND last_activity_at >= now64(3) - toIntervalSecond({{live:UInt32}}))
        LIMIT {STATES_LIMIT}
        """,
        {"org": org, "pairs": list(pairs), "live": int(live_within_s)},
        "pairs",
    )
    return cast("list[RunStateRow]", rows)


async def insert_state(ch: Any, row: Mapping[str, Any]) -> None:
    """Write one live-state version, answered once it is readable. ValueError for a row
    without `version`: the DDL default is a second clock."""
    if "version" not in row:
        raise ValueError("a run_state row carries its version (run-coordination.md)")
    await ch.insert("loom.run_state", [dict(row)], settings=batched_insert_settings())
