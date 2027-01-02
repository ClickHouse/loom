"""SQL for the run ledger: `loom.agent_runs` and the reads a run derives from
the planes that carry its `run_id` / `session_id` (`loom.memory`,
`loom.agent_turn_usage`, `loom.read_receipts`). The keys a run's searches served are the
memory plane's read (`server.memory.store.run_traces`).

`loom.agent_runs` is a ReplacingMergeTree on (org, namespace, run_id): every
write is a whole version row (`run_row` fills the columns a partial row
lacks), and a read is `FINAL`.
"""

from __future__ import annotations

import enum
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import (
    ch_errors,
    ch_params,
    governance_journal,
    label_scope,
    pg,
    request_work,
    session_sql,
)
from server.core.ch import (
    caller_shaped,
    caller_shaped_read_deadline_s,
    sequential_reads,
    statement_ceilings,
)
from server.core.datetimes import as_aware_utc
from server.core.errors import BackendTimeoutError
from server.core.leases import key_exists
from server.core.repo_base import query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.read_receipts import CODE_CATCH_UP, DOCUMENT, MEMORY, SKILL
from server.observability import degradations
from server.observability.store.event_reads import MASKED_EVENTS, hold_serving_none
from server.settings import settings
from server.tasks.domain.reliance import Reported, Served
from server.tasks.domain.revision_outcomes import RUNS_NARROW
from server.tasks.domain.session_runs import (
    PASS_VERSION_BASE,
    SESSION_RUN_ID_SQL,
    pass_run_id,
    request_run_id,
)
from server.tasks.store import pg_run_claims
from server.tasks.store.rows import RunLedgerRow

log = logging.getLogger(__name__)

# Cap on the keys a derived read returns.
DERIVED_LIMIT = 500
# The receipt kinds a run's read lists: an item an answer recalled and a kept catch-up
# position. A list read's entries, a source's copy and a live leg's rows are not.
RECALLED_KINDS = (MEMORY, DOCUMENT, SKILL, CODE_CATCH_UP)
# Of those, the kinds whose receipt names a stored row a later reader's labels may hide:
# a run's read lists one only once it is judged. A catch-up position names the scope its
# reader asked for, and code carries no label.
JUDGED_KINDS = (MEMORY, DOCUMENT, SKILL)
# The recorded (hash, version) pairs of one item an answer keeps.
RECEIPT_PAIRS = 32
# Bytes past which the receipt read of `receipted_items` spills its grouping to disk; one
# item's pairs are not split, so they can hold more. Not a setting: a bound on one statement.
_RECEIPTS_SPILL_BYTES = 268_435_456

RUN_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
    "goal",
    "user_request",
    "expected_outcome",
    "environment",
    "model",
    "consumer",
    "status",
    "started_at",
    "completed_at",
    "duration_ms",
    "final_response",
    "confidence",
    "memories_used",
    "memories_written",
    "metadata",
    # The run's graded outcome, set by run.grade after close. Every write of the row
    # carries them, or a later run.complete would clear a grade that already landed
    # (ReplacingMergeTree(version)).
    "grade",
    "grade_source",
    "grade_reason",
    "grade_ref",
    "graded_at",
    # The run's optional budget (0 = none), set by run.begin and carried by every
    # later write of the row like the grade columns.
    "budget_usd",
    "budget_seconds",
    # The version the client named beside each key of `memories_used`, in the keys'
    # order (0 = none named); empty when it named none. Every write of the row carries
    # the two lists together.
    "used_versions",
    # The change summary (JSON, '' = none) run.complete or a session brief sets, and the
    # requirements (a JSON list) run.begin sets. Every write of the row carries them as
    # it read them, or a grade or a close would clear them.
    "summary",
    "requirements",
    # The line `final_response` and `summary` were stored with (migration 466), carried
    # with them by every write of the row.
    "item_set_id",
    "kept_person",
)
_RUN_SELECT = ", ".join(RUN_COLUMNS)
# The columns a read that only answers selects (`run.list`, the session-run probe): all
# but the summary and requirements, which it never serves. A row read with them is never
# written back, as `run_row` would write the two columns' defaults over the stored ones.
_LISTED_SELECT = ", ".join(c for c in RUN_COLUMNS if c not in ("summary", "requirements"))
# A row read without a column (a replica behind the migration that adds it, a fake)
# still writes it: the columns' own defaults, never a KeyError on close.
_COLUMN_DEFAULTS: dict[str, Any] = {
    "grade": "",
    "grade_source": "",
    "grade_reason": "",
    "grade_ref": "",
    "graded_at": None,
    "budget_usd": 0.0,
    "budget_seconds": 0,
    "used_versions": [],
    "summary": "",
    "requirements": "[]",
    "item_set_id": 0,
    "kept_person": "",
}
_SYNC_INSERT = {"async_insert": 0, "wait_for_async_insert": 1}


def run_row(row: RunLedgerRow) -> dict[str, Any]:
    """Every agent_runs column of `row`, those of `_COLUMN_DEFAULTS` defaulted."""
    cols: dict[str, Any] = dict(row)
    out = {c: cols[c] if c in cols else _COLUMN_DEFAULTS[c] for c in RUN_COLUMNS}
    if "version" in cols:
        out["version"] = cols["version"]
    return out


async def fetch_run(
    ch: Any,
    org: str,
    ns: str,
    run_id: str,
    *,
    version: int | None = None,
    versioned: bool = False,
) -> RunLedgerRow | None:
    """The run's row; with `version`, only while that is still its newest version. With
    `versioned` the row carries its `version`, for a write that takes the one above it."""
    params: dict[str, Any] = {"org": org, "ns": ns, "rid": run_id}
    unchanged = ""
    if version is not None:
        unchanged = "AND version = {version:UInt64}"
        params["version"] = version
    columns = f"{_RUN_SELECT}, version" if versioned else _RUN_SELECT
    row: RunLedgerRow | None = await ch.query_one(
        f"""
        SELECT {columns}
        FROM loom.agent_runs FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND run_id = {{rid:String}}
          {unchanged}
        LIMIT 1
        """,
        params=params,
    )
    return row


async def insert_runs(ch: Any, rows: list[RunLedgerRow]) -> None:
    await ch.insert("loom.agent_runs", [run_row(r) for r in rows], settings=_SYNC_INSERT)


async def existing_run_ids(ch: Any, org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """The `(namespace, run_id)` pairs of `pairs` the ledger holds a row for. Any version
    of a run's row shows the run exists, so the read takes no FINAL."""
    if not pairs:
        return set()
    rows = await ch.query_all(
        "SELECT DISTINCT namespace, run_id FROM loom.agent_runs WHERE org = {org:String} "
        "AND (namespace, run_id) IN {pairs:Array(Tuple(String, String))}",
        params={"org": org, "pairs": pairs},
    )
    return {(str(r["namespace"]), str(r["run_id"])) for r in rows}


async def runs_by_id(
    ch: Any, org: str, namespaces: Sequence[str], run_ids: Sequence[str], *, key: str
) -> list[dict[str, Any]]:
    """The rows that hold `run_ids` in `namespaces`: each with its `namespace`, `run_id`,
    `status`, `grade`, `grade_source`, `graded_at`, `duration_ms` and `names_key`, whether
    its `memories_used` names `key`. An id two namespaces hold has two rows, and one none
    holds has none. The ids are bound a slice at a time, and each slice reads the granules
    that hold the run rows of `namespaces`, so a cap refuses the read and says what
    narrows it."""
    with caller_shaped(RUNS_NARROW):
        return await query_all_sliced(
            ch,
            """
            SELECT namespace, run_id, toString(status) AS status, grade, grade_source,
                   graded_at, duration_ms, has(memories_used, {key:String}) AS names_key
            FROM loom.agent_runs FINAL
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
              AND run_id IN {ids:Array(String)}
            """,
            {"org": org, "nss": list(namespaces), "key": key, "ids": list(run_ids)},
            "ids",
        )


# What `run_heads` reads of each run by default: its head, the goal cut to 200
# characters, the working directory its client recorded, and its summary and
# requirements as stored, with the summary's line. A caller that may serve no free text
# passes its own list.
RUN_HEAD_COLUMNS: tuple[str, ...] = (
    "namespace",
    "run_id",
    "agent",
    "toString(status) AS status",
    "substringUTF8(goal, 1, 200) AS goal_head",
    "started_at",
    "completed_at",
    "environment",
    "JSONExtractString(metadata, 'cwd') AS cwd",
    "requirements",
    "summary",
    "item_set_id",
    "kept_person",
    "version",
)
# What `run.active` reads of each run: its head, the goal cut to 200 characters and the
# working directory, without the summary and requirements a listed run never shows.
ACTIVE_HEAD_COLUMNS: tuple[str, ...] = (
    "namespace",
    "run_id",
    "toString(status) AS status",
    "substringUTF8(goal, 1, 200) AS goal_head",
    "started_at",
    "completed_at",
    "environment",
    "JSONExtractString(metadata, 'cwd') AS cwd",
)
# What `run.active` reads of the runs linked to a pull request: `ACTIVE_HEAD_COLUMNS` and
# the run's identity, which a run whose live state has expired takes from its run row.
LINKED_HEAD_COLUMNS: tuple[str, ...] = (*ACTIVE_HEAD_COLUMNS, "agent", "user_id", "session_id")

# What a run shown only as presence is read for: its head, with no free text (no goal,
# no working directory, no summary or requirements).
PRESENCE_HEAD_COLUMNS: tuple[str, ...] = (
    "namespace",
    "run_id",
    "toString(status) AS status",
    "started_at",
    "completed_at",
    "environment",
)
# What a run linked to a pull request and shown only as presence is read for:
# `PRESENCE_HEAD_COLUMNS` and the ids of its requirements, which their coverage is shown
# by. The requirements' text is left in ClickHouse.
LINKED_PRESENCE_HEAD_COLUMNS: tuple[str, ...] = (
    *PRESENCE_HEAD_COLUMNS,
    "arrayFilter(i -> i != '', arrayMap(r -> JSONExtractString(r, 'id'),"
    " JSONExtractArrayRaw(requirements))) AS requirement_ids",
)


async def run_heads(
    ch: Any,
    org: str,
    pairs: Sequence[tuple[str, str]],
    *,
    columns: Sequence[str] = RUN_HEAD_COLUMNS,
    concurrency: int = 1,
) -> list[dict[str, Any]]:
    """`columns` of the row of each run `pairs` names as `(namespace, run_id)`, for those
    the ledger holds, each pair in its own namespace of the org. The pairs are bound a
    slice at a time, `concurrency` slices at once; a slice of one bound field holds fewer
    pairs than the statement's LIMIT."""
    return await query_all_sliced(
        ch,
        f"""
        SELECT {", ".join(columns)}
        FROM loom.agent_runs FINAL
        PREWHERE org = {{org:String}}
          AND (namespace, run_id) IN {{pairs:Array(Tuple(String, String))}}
        LIMIT 10000
        """,
        {"org": org, "pairs": list(pairs)},
        "pairs",
        concurrency=concurrency,
    )


# ---------------------------------------------------------------- run id claims

# A Keeper error is logged once per kind of failure, then only noted.
_keeper_errors_logged: set[str] = set()


@dataclass(frozen=True)
class RunClaim:
    """Who holds the claim on a run id. `won`: this call's insert made it.
    `unreadable`: the key is held but its holder could not be read."""

    won: bool
    user_id: str
    session_id: str
    unreadable: bool = False


class NoClaim(enum.Enum):
    """Why claim_run holds no claim, in ClickHouse-only. UNAVAILABLE: Keeper failed, so
    nothing keeps two users' first begins apart. RELEASED: the key was taken and dropped
    again, so its holder's row is already written. A Postgres claim is never either: its
    one statement answers the holder, or its failure answers 503."""

    UNAVAILABLE = "unavailable"
    RELEASED = "released"


def _keeper_failed(e: BaseException, what: str = "Keeper claim failed") -> None:
    """The claim could not be made: run.begin falls back to the row check (a
    narrowed caller only re-opens its own run, else gets a fresh id)."""
    if what not in _keeper_errors_logged:
        _keeper_errors_logged.add(what)
        log.warning("run.begin: %s, checking the run row only: %s", what, e)
    degradations.partial("run_claims", "row_check_only", e)


async def claim_run(
    ch: Any, org: str, ns: str, run_id: str, user_id: str, session_id: str
) -> RunClaim | NoClaim:
    """Claim (org, ns, run_id) for this user and session, or read the claim that
    already holds it. NoClaim says why there is none."""
    if pg.enabled():
        won, holder, holder_session = await pg_run_claims.claim(
            org, ns, run_id, user_id, session_id
        )
        return RunClaim(won=won, user_id=holder, session_id=holder_session)
    key = json.dumps([org, ns, run_id])
    try:
        await ch.execute(
            "INSERT INTO loom.agent_run_claims "
            "(claim_key, org, namespace, run_id, user_id, session_id, claimed_at) "
            "SETTINGS keeper_map_strict_mode = 1 "
            "VALUES ({k:String}, {org:String}, {ns:String}, {rid:String}, "
            "{uid:String}, {sid:String}, now64(3))",
            params={
                "k": key,
                "org": org,
                "ns": ns,
                "rid": run_id,
                "uid": user_id,
                "sid": session_id,
            },
        )
        return RunClaim(won=True, user_id=user_id, session_id=session_id)
    except Exception as e:  # noqa: BLE001 — Keeper down falls back to the row check
        if not key_exists(e):
            _keeper_failed(e)
            return NoClaim.UNAVAILABLE
    return await _claim_holder(ch, key)


async def _claim_holder(ch: Any, key: str) -> RunClaim | NoClaim:
    """Who holds `key`, after our insert found it taken. RELEASED when the key is gone
    again (its holder wrote its row and released it): the row check then decides.
    A key that cannot be read is never the caller's."""
    try:
        row = await ch.query_one(
            "SELECT user_id, session_id FROM loom.agent_run_claims WHERE claim_key = {k:String}",
            params={"k": key},
        )
    except Exception as e:  # noqa: BLE001 — unreadable counts as another user's claim
        log.debug("run.begin: claim %s not readable: %s", key, e)
        degradations.partial("run_claims", "claim_unreadable", e)
        return RunClaim(won=False, user_id="", session_id="", unreadable=True)
    if row is None:
        return NoClaim.RELEASED
    return RunClaim(won=False, user_id=str(row["user_id"]), session_id=str(row["session_id"]))


async def delete_claim(ch: Any, org: str, ns: str, run_id: str) -> None:
    """Drop the run id's claim once its run row is written: from then on the row
    itself keeps other users off the id. A Keeper key drop, not a part mutation, or a
    Postgres row's delete. Best effort: a claim left behind only sends other users to a
    fresh id."""
    try:
        if pg.enabled():
            await pg_run_claims.release(org, ns, run_id)
            return
        with governance_journal.not_journalled("store.settled"):
            await ch.execute(
                "ALTER TABLE loom.agent_run_claims DELETE WHERE claim_key = {k:String}",
                params={"k": json.dumps([org, ns, run_id])},
            )
    except Exception as e:  # noqa: BLE001 — a claim left behind never fails the caller
        log.debug("run claim for %s not dropped: %s", run_id, e)


# The first boot under the Postgres authority copies the claims the KeeperMap holds into
# Postgres, then empties it (`server/tasks/app/run_claims_boot.py`).
_KEEPER_CLAIMS = (
    "SELECT claim_key, org, namespace, run_id, user_id, session_id, claimed_at "
    "FROM loom.agent_run_claims WHERE claim_key > {after:String} "
    "ORDER BY claim_key LIMIT {limit:UInt32}"
)


async def keeper_claims_exist(ch: Any) -> bool:
    """Whether the KeeperMap exists: migration 025 records itself applied on a server
    whose Keeper refused its CREATE."""
    row = await ch.query_one("EXISTS TABLE loom.agent_run_claims")
    return bool(row and int(row["result"]))


async def keeper_claims(ch: Any, after: str, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` of the KeeperMap's claims past the key `after`, in key order."""
    rows: list[dict[str, Any]] = await ch.query_all(
        _KEEPER_CLAIMS, params={"after": after, "limit": limit}
    )
    return rows


async def truncate_keeper_claims(ch: Any) -> None:
    """Every key of the KeeperMap dropped, in one statement; nothing when it does not
    exist. Not an `ALTER` mutation: Keeper deletes the keys."""
    with governance_journal.not_journalled("store.settled"):
        await ch.execute("TRUNCATE TABLE IF EXISTS loom.agent_run_claims")


async def runs_to_grade(
    ch: Any, org: str, ns: str, *, run_id: str, session_id: str, limit: int
) -> list[RunLedgerRow]:
    """The run `run_id` names, else the session's runs, newest first — read
    with sequential consistency (the grade writes from them)."""
    target = "run_id = {rid:String}" if run_id else "session_id = {sid:String}"
    with sequential_reads():
        rows: list[RunLedgerRow] = await ch.query_all(
            f"""
            SELECT {_RUN_SELECT}
            FROM loom.agent_runs FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {target}
            ORDER BY started_at DESC
            LIMIT {{lim:UInt32}}
            """,
            params={"org": org, "ns": ns, "rid": run_id, "sid": session_id, "lim": limit},
        )
    return rows


# run.list's search: `{q:String}` anywhere in the goal, run id or agent, in any case.
RUN_TEXT_MATCH = (
    "(positionCaseInsensitiveUTF8(goal, {q:String}) > 0"
    " OR positionCaseInsensitiveUTF8(run_id, {q:String}) > 0"
    " OR positionCaseInsensitiveUTF8(agent, {q:String}) > 0)"
)

# Leaves out the rows the curator's worker writes, a pass's and a request's, by the shape
# of the id (`is_curator_run_id`). Each is the server's own record: no agent's work, and
# owed no grade.
NOT_A_CURATOR_ROW = "NOT match(run_id, '^curq?-[0-9]{10}$')"
# Leaves out the row of a request for the curator's opinions (`is_request_run_id`),
# which no listing serves: `curator.status` reports the request.
NOT_A_REQUEST = "NOT match(run_id, '^curq-[0-9]{10}$')"
# A run a coding plugin marked off the record (`metadata.off_record`): its session kept
# everything else out of Loom, so the run relies on and writes nothing, and the memory
# fold below never hides it.
OFF_RECORD = "JSONExtractBool(metadata, 'off_record')"
# run.list's memory-activity fold: the runs that relied on or wrote a memory or went off
# the record (`with`), and the rest (`without`). A run's lists are written at its close, so
# an active run is listed with the first until then: reading its writes from `loom.memory`
# would read the namespace's rows, which hold no index on `run_id`.
MEMORY_ACTIVE = (
    f"(status = 'active' OR notEmpty(memories_used) OR notEmpty(memories_written) OR {OFF_RECORD})"
)
HOLLOW = (
    f"(status != 'active' AND empty(memories_used) AND empty(memories_written)"
    f" AND NOT {OFF_RECORD})"
)
# The same two folds for a caller served no key a run's row stores
# (`key_holders.names_served`: labels that may hide a row of the namespace, a live label set
# of its shadow they do not read, or a shadow row of a set no longer stored): every run's
# lists answer it empty, so they read none.
MEMORY_ACTIVE_UNSERVED = f"(status = 'active' OR {OFF_RECORD})"
HOLLOW_UNSERVED = f"(status != 'active' AND NOT {OFF_RECORD})"


async def sessions_with_runs(ch: Any, org: str, ns: str, session_ids: list[str]) -> set[str]:
    """Those of `session_ids` that hold a run in the namespace which is no row of the
    curator's worker. Any version of a run's row shows the run exists, so the read takes no
    FINAL. The caller binds a list that fits one parameter."""
    if not session_ids:
        return set()
    rows = await ch.query_all(
        "SELECT DISTINCT session_id FROM loom.agent_runs"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND session_id IN {{sids:Array(String)}} AND {NOT_A_CURATOR_ROW}"
        " LIMIT {n:UInt32}",
        params={"org": org, "ns": ns, "sids": session_ids, "n": len(session_ids)},
    )
    return {str(r["session_id"]) for r in rows}


async def pass_rows(
    ch: Any, org: str, namespaces: Sequence[str], lower: int, limit: int
) -> list[RunLedgerRow]:
    """The curator pass rows of `namespaces` that started at `lower` (epoch seconds) or
    later, newest first, at most `limit`: one range of the sort key a namespace. Every
    read of a pass goes through this statement, so each applies the version floor: a
    row a caller holds under a pass-shaped id is never read as a pass."""
    rows: list[RunLedgerRow] = await ch.query_all(
        f"""
        SELECT {_RUN_SELECT}
        FROM loom.agent_runs FINAL
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND run_id >= {{lower:String}} AND run_id < 'cur.'
          AND version >= {{floor:UInt64}}
        ORDER BY run_id DESC
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "nss": list(namespaces),
            "lower": pass_run_id(max(lower, 0)),
            "floor": PASS_VERSION_BASE,
            "lim": limit,
        },
    )
    return rows


async def request_rows(
    ch: Any, org: str, namespaces: Sequence[str], lower: int, each: int
) -> list[RunLedgerRow]:
    """The newest `each` rows of requests for the curator's opinions filed at `lower`
    (epoch seconds) or later in each of `namespaces`, newest first: one range of the
    sort key a namespace, apart from the range of passes. `LIMIT BY` cuts the answer
    and not the read: `lower` keeps a read from growing with the requests the ledger
    keeps. Every read of a request goes through this statement, so each applies the
    version floor: a row a caller holds under a request-shaped id is never read as a
    request."""
    rows: list[RunLedgerRow] = await ch.query_all(
        f"""
        SELECT {_RUN_SELECT}
        FROM loom.agent_runs FINAL
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND run_id >= {{lower:String}} AND run_id < 'curq.'
          AND version >= {{floor:UInt64}}
        ORDER BY run_id DESC
        LIMIT {{each:UInt32}} BY namespace
        """,
        params={
            "org": org,
            "nss": list(namespaces),
            "lower": request_run_id(max(lower, 0)),
            "floor": PASS_VERSION_BASE,
            "each": each,
        },
    )
    return rows


# run.list's orders. Each ends on started_at and run_id (unique in a namespace under
# FINAL), so an OFFSET page boundary never repeats or skips a run. `{duration}` is the
# duration a run sorts by (`list_runs`).
LIST_ORDERS: dict[str, str] = {
    "started_desc": "started_at DESC, run_id DESC",
    "started_asc": "started_at ASC, run_id ASC",
    "duration_desc": "{duration} DESC, started_at DESC, run_id DESC",
    "duration_asc": "{duration} ASC, started_at ASC, run_id ASC",
    "relied_on_desc": "length(memories_used) DESC, started_at DESC, run_id DESC",
    "relied_on_asc": "length(memories_used) ASC, started_at ASC, run_id ASC",
}
# The order each relied-on order takes for a caller served no key a run's row stores: it
# reads every run's `memories_used` as empty, so the order falls to its ties.
UNSERVED_ORDERS: dict[str, str] = {
    "relied_on_desc": "started_desc",
    "relied_on_asc": "started_asc",
}

# The duration a curator pass sorts by for a caller not served its figures: 0, the one its
# row serves (`run_privacy.withhold_pass_figures`), so where a pass falls in an order by
# duration tells nothing of how long it ran. The shape is `is_pass_run_id`'s; the prefix
# test first spares every other run the pattern.
_WITHHELD_DURATION = (
    "if(startsWith(run_id, 'cur-') AND match(run_id, '^cur-[0-9]{10}$'), 0, duration_ms)"
)


async def list_runs(
    ch: Any,
    org: str,
    ns: str,
    *,
    where: list[str],
    params: dict[str, Any],
    limit: int,
    offset: int,
    order_by: str,
    pass_figures: bool,
) -> list[RunLedgerRow]:
    """One page of the namespace's runs matching the extra `where` fragments, in
    `order_by` order (a key of LIST_ORDERS), `offset` runs in. `pass_figures`: the
    caller is served the figures of a curator pass, its duration included."""
    # The order is written into the statement: only a LIST_ORDERS key gets that far.
    duration = "duration_ms" if pass_figures else _WITHHELD_DURATION
    order = LIST_ORDERS[order_by].format(duration=duration)
    clauses = ["org = {org:String}", "namespace = {ns:String}", *where]
    rows: list[RunLedgerRow] = await ch.query_all(
        f"""
        SELECT {_LISTED_SELECT}
        FROM loom.agent_runs FINAL
        WHERE {" AND ".join(clauses)}
        ORDER BY {order}
        LIMIT {{lim:UInt32}} OFFSET {{off:UInt32}}
        """,
        params={**params, "org": org, "ns": ns, "lim": limit, "off": offset},
    )
    return rows


async def count_runs(
    ch: Any, org: str, ns: str, *, where: list[str], params: dict[str, Any]
) -> int:
    """How many of the namespace's runs match the extra `where` fragments: the
    rows `list_runs` pages through."""
    clauses = ["org = {org:String}", "namespace = {ns:String}", *where]
    row = await ch.query_one(
        f"""
        SELECT count() AS n
        FROM loom.agent_runs FINAL
        WHERE {" AND ".join(clauses)}
        """,
        params={**params, "org": org, "ns": ns},
    )
    return int(row["n"])


async def run_tally(
    ch: Any, org: str, ns: str, *, scope: ReadFilters
) -> tuple[int, datetime | None]:
    """The namespace's runs inside `scope`, the curator's own rows apart, and the newest
    start among them."""
    params: dict[str, Any] = {"org": org, "ns": ns}
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(started_at)) AS latest "
        "FROM loom.agent_runs FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND {NOT_A_CURATOR_ROW}" + scope_and(scope, params),
        params=params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def run_goals(ch: Any, org: str, ns: str, run_ids: list[str]) -> dict[str, str]:
    """The goal of each of `run_ids` the namespace's ledger holds; a run it does not hold
    has no entry. The caller binds a list that fits one parameter."""
    if not run_ids:
        return {}
    rows = await ch.query_all(
        "SELECT run_id, goal FROM loom.agent_runs FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND run_id IN {ids:Array(String)}"
        " LIMIT {n:UInt32}",
        params={"org": org, "ns": ns, "ids": run_ids, "n": len(run_ids)},
    )
    return {str(r["run_id"]): str(r["goal"] or "") for r in rows}


async def recent_run_heads(
    ch: Any, org: str, ns: str, *, where: list[str], params: dict[str, Any], limit: int
) -> list[dict[str, Any]]:
    """Goal, status and timing of the namespace's newest runs matching the extra
    `where` fragments, newest first, the curator's own rows apart."""
    clauses = ["org = {org:String}", "namespace = {ns:String}", NOT_A_CURATOR_ROW, *where]
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT run_id, session_id, goal, toString(status) AS status,
               started_at, duration_ms
        FROM loom.agent_runs FINAL
        WHERE {" AND ".join(clauses)}
        ORDER BY started_at DESC
        LIMIT {{lim:UInt32}}
        """,
        params={**params, "org": org, "ns": ns, "lim": limit},
    )
    return rows


# ---------------------------------------------------------------- derivations


async def written_keys(ch: Any, org: str, ns: str, run_id: str, *, scope: ReadFilters) -> list[str]:
    """memory_keys written under this run_id inside `scope`. Episodic observations
    are counted separately and the run's own reflection is reported as
    `reflection_key`: neither is a fact the run produced. Only rows the request's label
    condition admits. A run id is no part of the sort key, so the read scans the
    namespace by its names and holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "rid": run_id, "lim": DERIVED_LIMIT}
    in_scope = scope_and(scope, params)
    label = label_scope.without_requested(await label_scope.scope(org, [ns]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT memory_key
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND run_id = {{rid:String}}
          AND memory_type NOT IN ('episodic', 'reflection')
          AND tombstoned_at IS NULL{in_scope}
        ORDER BY memory_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [str(r["memory_key"]) for r in rows if r.get("memory_key")]


async def observation_count(ch: Any, org: str, ns: str, run_id: str, *, scope: ReadFilters) -> int:
    """The run's live observations inside `scope` that the request's label condition
    admits. The count scans the namespace by its names, so it holds the request's store
    figures back by its scope (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "rid": run_id}
    in_scope = scope_and(scope, params)
    label = label_scope.without_requested(await label_scope.scope(org, [ns]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    row = await ch.query_one(
        f"""
        SELECT count() AS n FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND run_id = {{rid:String}} AND memory_type = 'episodic'
          AND tombstoned_at IS NULL{in_scope}
        """,
        params=params,
    )
    return int((row or {}).get("n") or 0)


@dataclass(frozen=True, slots=True)
class RunSession:
    """A run's row as another plane reads it: the namespace it was begun in, its session
    ('-' for none), when it began and ended (None while it runs), and the rest of its
    identity tuple, its agent and user ('-' for none)."""

    namespace: str
    session_id: str
    started_at: datetime
    completed_at: datetime | None
    agent: str = ""
    user_id: str = "-"


async def run_sessions(ch: Any, org: str, run_id: str) -> list[RunSession]:
    """The rows of `run_id` in `org`, one per namespace it was begun in, in (namespace,
    session) order, at most 16: the run id's bloom index skips the granules of other
    runs."""
    rows = await ch.query_all(
        """
        SELECT namespace, session_id, started_at, completed_at, agent, user_id
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND run_id = {rid:String}
        ORDER BY namespace, session_id
        LIMIT 16
        """,
        params={"org": org, "rid": run_id},
    )
    return [
        RunSession(
            namespace=str(r["namespace"]),
            session_id=str(r["session_id"]),
            started_at=as_aware_utc(r["started_at"]),
            completed_at=as_aware_utc(r["completed_at"]),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or "-"),
        )
        for r in rows
    ]


# The runs of one session a read of it takes; past it the read says it is cut.
SESSION_RUNS = 256  # not a setting: a session begins a few
# The namespaces one page of `session_run_namespaces` lists; one past it says more follow.
SESSION_NAMESPACES = 512  # not a setting: what one parameter of names carries


async def session_run_namespaces(
    ch: Any,
    org: str,
    session_id: str,
    *,
    after: str = "",
    among: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """The namespaces the runs begun in the session lie in, those after `after` in name
    order, at most SESSION_NAMESPACES + 1: one past the bound says the next page starts
    after the last. Each with the earliest start of its runs (`began`); an MCP
    connection's implicit run is none of them. In every namespace of the org, or of
    `among` where it is given, since where a session worked is the question: the caller
    checks each."""
    bound, bound_params = session_sql.among_bound(among)
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT namespace, min(started_at) AS began
        FROM loom.agent_runs
        WHERE org = {{org:String}} AND session_id = {{sid:String}}
          AND namespace > {{after:String}}
          {bound}
          AND NOT match(run_id, {{session_form:String}})
        GROUP BY namespace
        ORDER BY namespace
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "sid": session_id,
            "after": after,
            "session_form": SESSION_RUN_ID_SQL,
            "lim": SESSION_NAMESPACES + 1,
            **bound_params,
        },
    )
    return rows


async def session_runs(
    ch: Any, org: str, session_id: str, namespaces: Sequence[str]
) -> list[RunLedgerRow]:
    """The runs begun in the session in `namespaces`, in `(namespace, run_id)` order, at
    most SESSION_RUNS + 1: one past the bound says more follow. Each with the newest row
    that names the session; an MCP connection's implicit run is none of them. A run a
    later `run.begin` moved to another session is still among them (`still_in_session`)."""
    listed, listed_params = ch_params.one_of("namespace", namespaces, "ns")
    rows: list[RunLedgerRow] = await ch.query_all(
        f"""
        SELECT namespace, run_id, started_at, completed_at, metadata
        FROM loom.agent_runs
        WHERE org = {{org:String}} AND session_id = {{sid:String}} AND ({listed})
          AND NOT match(run_id, {{session_form:String}})
        ORDER BY namespace, run_id, version DESC
        LIMIT 1 BY namespace, run_id
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "sid": session_id,
            "session_form": SESSION_RUN_ID_SQL,
            "lim": SESSION_RUNS + 1,
            **listed_params,
        },
    )
    return rows


async def still_in_session(
    ch: Any, org: str, session_id: str, runs: Sequence[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The `(namespace, run_id)` pairs among `runs` whose newest row names the session."""
    rows = await query_all_sliced(
        ch,
        """
        SELECT namespace, run_id FROM loom.agent_runs
        WHERE org = {org:String} AND (namespace, run_id) IN {pairs:Array(Tuple(String, String))}
        GROUP BY namespace, run_id
        HAVING argMax(session_id, version) = {sid:String}
        LIMIT {lim:UInt32}
        """,
        {"org": org, "sid": session_id, "pairs": list(runs), "lim": SESSION_RUNS + 1},
        "pairs",
    )
    return {(str(r["namespace"]), str(r["run_id"])) for r in rows}


async def active_runs_by_id(ch: Any, org: str, run_id: str) -> list[RunLedgerRow]:
    """The active MCP session runs under `run_id` in `org`, oldest first: one, or
    one per namespace when the subject's tokens default to different ones."""
    rows: list[RunLedgerRow] = await ch.query_all(
        f"""
        SELECT {_LISTED_SELECT}
        FROM loom.agent_runs FINAL
        WHERE org = {{org:String}} AND run_id = {{rid:String}} AND status = 'active'
          AND environment = 'mcp' AND match(run_id, '^mcp-[0-9a-f]{{40}}$')
        ORDER BY started_at, namespace
        """,
        params={"org": org, "rid": run_id},
    )
    return rows


async def idle_session_runs(ch: Any, *, idle_seconds: int, limit: int) -> list[RunLedgerRow]:
    """Up to `limit` active implicit MCP session runs, in every org, that
    no request of their token reached within `idle_seconds`, in random order so
    runs that fail to close cannot hold the front."""
    rows: list[RunLedgerRow] = await ch.query_all(
        (
            """
        WITH candidates AS (
            SELECT run_id FROM loom.agent_runs
            WHERE status = 'active' AND environment = 'mcp'
              -- Only the transport writes this shape (run.begin remaps it).
              AND match(run_id, '^mcp-[0-9a-f]{40}$')
        ),
        -- Calls by run and token; a run that records no subject (no auth) stays
        -- busy while any call reaches it. A worker's row for what it spent is no call.
        recent AS (
            SELECT org, run_id, subject FROM {masked_events}
            WHERE ts >= now64(3) - INTERVAL {idle:UInt32} SECOND AND run_id IN candidates
              AND kind != 'worker'
        )
        SELECT org, namespace, run_id FROM loom.agent_runs FINAL
        WHERE run_id IN candidates
          AND status = 'active' AND JSONExtractBool(metadata, 'implicit')
          -- Neither begun nor written since: a first begin's version is no time
          -- (begin_session_run), so its start says when it was begun.
          AND started_at < now64(3) - INTERVAL {idle:UInt32} SECOND
          AND version < toUInt64(toUnixTimestamp64Nano(now64(9) - INTERVAL {idle:UInt32} SECOND))
          AND (org, run_id, JSONExtractString(metadata, 'subject')) NOT IN recent
          AND (
              JSONExtractString(metadata, 'subject') != ''
              OR (org, run_id) NOT IN (SELECT org, run_id FROM recent)
          )
        ORDER BY rand()
        LIMIT {lim:UInt32}
        """
        ).replace("{masked_events}", MASKED_EVENTS),
        params={"idle": idle_seconds, "lim": limit, **hold_serving_none()},
    )
    return rows


async def busy_lately(
    ch: Any, org: str, ns: str, run_id: str, subject: str, idle_seconds: int
) -> bool:
    """Whether the run was begun or re-opened, or a request of the token
    `subject` ("" = anyone) labelled it, within `idle_seconds`."""
    row = await ch.query_one(
        (
            """
        SELECT
            (SELECT count() FROM {masked_events}
             WHERE org = {org:String} AND run_id = {rid:String} AND kind != 'worker'
               AND ts >= now64(3) - INTERVAL {idle:UInt32} SECOND
               AND ({subject:String} = '' OR subject = {subject:String})) > 0
            OR (SELECT max(version) FROM loom.agent_runs
                WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {rid:String})
               >= toUInt64(toUnixTimestamp64Nano(now64(9) - INTERVAL {idle:UInt32} SECOND))
            OR (SELECT max(started_at) FROM loom.agent_runs
                WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {rid:String})
               >= now64(3) - INTERVAL {idle:UInt32} SECOND
            AS busy
        """
        ).replace("{masked_events}", MASKED_EVENTS),
        params={
            "org": org,
            "ns": ns,
            "rid": run_id,
            "subject": subject,
            "idle": idle_seconds,
            **hold_serving_none(),
        },
    )
    return bool((row or {}).get("busy"))


async def idle_client_runs(ch: Any, *, idle_seconds: int, limit: int) -> list[RunLedgerRow]:
    """Up to `limit` active runs a client opened, in every org, begun and last written
    more than `idle_seconds` ago, each with its `version`, in random order so runs
    that fail to close cannot hold the front. A worker's own rows and the
    transport's session runs are left out. Whether a request named a run since is not
    read here: `last_request_at` answers it for one run."""
    # No event-ledger CTE: a `run_id IN` set of more than a few dozen ids stops the
    # ledger's bloom index from pruning, and the read would scan the month's partition.
    rows: list[RunLedgerRow] = await ch.query_all(
        """
        WITH candidates AS (
            SELECT org, namespace, run_id FROM loom.agent_runs
            WHERE status = 'active' AND environment != 'worker'
              AND NOT match(run_id, '^mcp-[0-9a-f]{40}$')
              AND started_at < now64(3) - INTERVAL {idle:UInt32} SECOND
        )
        SELECT org, namespace, run_id, version FROM loom.agent_runs FINAL
        WHERE (org, namespace, run_id) IN candidates
          AND status = 'active' AND environment != 'worker'
          AND NOT match(run_id, '^mcp-[0-9a-f]{40}$')
          AND started_at < now64(3) - INTERVAL {idle:UInt32} SECOND
          AND version < toUInt64(toUnixTimestamp64Nano(now64(9) - INTERVAL {idle:UInt32} SECOND))
        ORDER BY rand()
        LIMIT {lim:UInt32}
        """,
        params={"idle": idle_seconds, "lim": limit},
    )
    return rows


async def last_request_at(ch: Any, org: str, run_id: str, since: datetime) -> datetime | None:
    """When the newest request the event ledger holds under `run_id` in `org` was made,
    at `since` or later, whatever its token or namespace; None when it holds none. A request
    filed through a row some reader may not read counts for none (`hold_serving_none`): the close
    it would time is listed to every reader of the run."""
    row = await ch.query_one(
        (
            """
        SELECT maxOrNull(ts) AS last FROM {masked_events}
        WHERE org = {org:String} AND run_id = {rid:String} AND ts >= {since:DateTime64(3)}
          AND kind != 'worker'
        """
        ).replace("{masked_events}", MASKED_EVENTS),
        params={"org": org, "rid": run_id, "since": since, **hold_serving_none()},
    )
    last: datetime | None = (row or {}).get("last")
    return last


@dataclass(frozen=True)
class ReceiptLabel:
    """Which receipts a read of `loom.read_receipts` takes: those under a run's labels,
    or those of one request that its caller may list."""

    # The condition over the label columns, with `{window}` where it has one.
    where: str
    params: dict[str, Any]
    # How the caller narrows a read of a document's passages that the caller-shaped limits
    # refuse (`receipted_passages`).
    narrow: str
    # The run's start and its close; None for a request, which has no window.
    window: tuple[datetime, datetime] | None = None

    @property
    def sql(self) -> str:
        return self.where.replace("{window}", _IN_WINDOW)

    @property
    def bound(self) -> dict[str, Any]:
        """The label's parameters, with the window's when it has one."""
        if self.window is None:
            return dict(self.params)
        return {**self.params, "opened": self.window[0], "closed": self.window[1]}


# `ts` is a whole second: the window starts at the second the run opened in.
_IN_WINDOW = "ts >= toStartOfSecond({opened:DateTime64(3)}) AND ts <= {closed:DateTime64(3)}"


def run_label(run_id: str, window: tuple[datetime, datetime], session: str = "") -> ReceiptLabel:
    """The receipts of a run: those under its own id and, with `session` (the run of the
    session it was opened in), those under that label stamped inside `window`, the run's
    start and its close."""
    # A run id on a read is client input and a read grows with the receipts that carry it.
    # The read of the passages of the documents an answer lists is the caller's to shape:
    # a cap refuses it and says why. The read of the items is not (why: at its statement
    # in `receipted_items`).
    if not session:
        return ReceiptLabel(
            "run_id = {rid:String}", {"rid": run_id}, "one run id for each run", window
        )
    # A session's label is on every read of the session, so only those made while the
    # run was open are the run's. One statement reads both labels, and its `IN` is the
    # condition the bloom filter prunes by. Under `OR` with the unbounded own label the
    # window prunes no part and no granule: it bounds what is grouped, and the read
    # takes every granule that holds a receipt of the session's label. Such a run has an
    # id of its own, so its close and a new session are what narrow the read.
    return ReceiptLabel(
        "run_id IN ({rid:String}, {session:String}) AND (run_id = {rid:String} OR ({window}))",
        {"rid": run_id, "session": session},
        "close the run, and open the next one in a new MCP session",
        window,
    )


def request_label(
    request_id: str, *, admin: Sequence[str], own_subjects: Sequence[str]
) -> ReceiptLabel:
    """The receipts of one request, by the id its answer carried, that the caller may
    list: every reader's in a namespace of `admin`, those the caller administers, and
    elsewhere those whose `actor` is one of `own_subjects`, the caller's own subjects in
    lower case (`session_sql.seen`). A request id is its caller's to choose, so it finds
    receipts and opens none; every read that takes the label holds the term. Parts
    written before the request-id index was added are read whole."""
    return ReceiptLabel(
        f"request_id = {{req:String}} AND {session_sql.seen('actor')}",
        {"req": request_id, "admin": list(admin), "own_subjects": list(own_subjects)},
        "one request id for each request",
    )


async def receipted_items(
    ch: Any,
    org: str,
    ns: str,
    label: ReceiptLabel,
    reported: Sequence[Reported],
    *,
    memory_in: Sequence[str],
    kinds: Sequence[str] = RECALLED_KINDS,
    others: Sequence[str] = (),
    keys: Sequence[str] = (),
    limit: int = DERIVED_LIMIT,
) -> list[Served]:
    """The items of `kinds` the receipts under `label` name in `ns` and in `others`, a
    memory item only in a namespace of `memory_in`, the reported ones of `ns` first, then
    last served first, each with its recorded (hash, version, past time) triples, those of
    the version its report names and then the highest: at most `limit` items and
    `RECEIPT_PAIRS` triples of each, with one more of each where there are more, so
    `cut_receipts` tells a cut answer. `others` are the other namespaces the caller named
    and may read: a receipt of one counts only inside the label's window. `keys` keeps the
    items of those keys alone. An item of a kind `kinds` leaves out, and a memory item of
    a namespace `memory_in` leaves out, takes no place in the limit. No caller-shaped row
    or memory ceiling refuses the read; a read stopped at its time bound raises
    `BackendTimeoutError`, as one past the read deadline does."""
    # One row an item, so the cap never splits one, and a report holds no more keys than
    # the cap: a cut answer keeps every reported item's receipts. The triples are sorted
    # before they are cut, or which of them survive would differ between two calls. Of
    # one version, a current read sorts before a read about a past time whatever hash
    # either recorded (a search leg records none): a cut that kept the second alone
    # would list a version the run read as it stood as `past_time`.
    # A reported item's triples of the version its report names sort before the rest: a
    # cut by version alone would drop them for a key served at more versions than are
    # kept, and the report would read as naming a version the run was not served.
    # `transform` answers a key reported twice by its first entry, as `reliance` does.
    # No time bound on the run's own label in the run's own namespace: a read can carry
    # the run's id before its row is written and after it closes. A label is a client's
    # own value, so in a namespace that does not hold the run's row it takes only the
    # receipts stamped while the run was open.
    params: dict[str, Any] = {
        **label.bound,
        "org": org,
        "ns": ns,
        "nss": [ns, *others],
        "memory_in": list(memory_in),
        "reported": [entry.key for entry in reported],
        "named": [entry.version for entry in reported],
        "memory": MEMORY,
        "recalled": list(kinds),
        "pairs": RECEIPT_PAIRS + 1,
        "lim": limit + 1,
    }
    where = [
        "kind IN {recalled:Array(String)}",
        "(kind != {memory:String} OR namespace IN {memory_in:Array(String)})",
        label.sql,
    ]
    if label.window is not None:
        where.insert(0, f"(namespace = {{ns:String}} OR ({_IN_WINDOW}))")
    if keys:
        where.append("item_key IN {keys:Array(String)}")
        params["keys"] = list(keys)
    # The namespaces are one set on the key column: one range of the primary key for
    # each, whatever their number.
    statement = f"""
        SELECT namespace, kind, item_key, max(ts) AS last_served,
               arraySlice(
                   arrayReverseSort(
                       p -> (
                           p.2 != 0 AND kind = {{memory:String}} AND namespace = {{ns:String}}
                               AND p.2 = transform(item_key, {{reported:Array(String)}},
                                                   {{named:Array(UInt64)}}, toUInt64(0)),
                           p.2, NOT p.3, p.1
                       ),
                       groupUniqArray((content_sha256, version, as_of_ns != 0))
                   ),
                   1, {{pairs:UInt32}}
               ) AS seen
        FROM loom.read_receipts
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND {" AND ".join(where)}
        GROUP BY namespace, kind, item_key
        ORDER BY (kind = {{memory:String}} AND namespace = {{ns:String}}
                  AND has({{reported:Array(String)}}, item_key)) DESC,
                 last_served DESC, namespace, kind, item_key
        LIMIT {{lim:UInt32}}
        """
    # No caller-shaped row or memory ceiling: its 422 would follow the receipts of keys not
    # served. The lower of the two time bounds holds, and none when both are 0.
    # See docs/architecture/labels.md#reading-a-shadow.
    try:
        with statement_ceilings(
            max_execution_time=settings.ch_caller_shaped_max_execution_s,
            max_bytes_before_external_group_by=_RECEIPTS_SPILL_BYTES,
        ):
            rows = await ch.query_all(statement, params=params)
    except Exception as e:  # narrowed to the statement's time limit, re-raised otherwise
        if not ch_errors.timed_out(e):
            raise
        bound = caller_shaped_read_deadline_s()
        raise BackendTimeoutError(
            f"ClickHouse read statement exceeded {bound:g} s",
            statement_class="read",
            timeout_s=bound,
        ) from None
    return [
        Served(
            str(r["namespace"]),
            str(r["kind"]),
            str(r["item_key"]),
            [
                (str(sha256), int(version), bool(past_time))
                for sha256, version, past_time in r["seen"]
            ],
            r["last_served"],
        )
        for r in rows
    ]


def cut_receipts(items: Sequence[Served]) -> tuple[list[Served], bool]:
    """`items`, as `receipted_items` reads them, cut as an answer keeps them: the first
    `DERIVED_LIMIT` items, each with its first `RECEIPT_PAIRS` triples; and whether that
    cut any."""
    kept = items[:DERIVED_LIMIT]
    cut = len(items) > DERIVED_LIMIT or any(len(item.seen) > RECEIPT_PAIRS for item in kept)
    return [item._replace(seen=item.seen[:RECEIPT_PAIRS]) for item in kept], cut


async def receipts_kept_by(ch: Any, org: str, ns: str, start: datetime) -> bool:
    """Whether the namespace holds a receipt stamped at or before `start`: receipts were
    being kept when a run that started then made its reads. A run with no receipt in a
    namespace with none that old cannot be told from a run whose receipts were never
    kept. The table's order ends in `ts` after the item, so the stamp prunes nothing
    there: the minmax index `ts_minmax_idx` skips every granule whose receipts are all
    newer, and the read stops at the first row."""
    row = await ch.query_one(
        """
        SELECT 1 AS kept FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND ts <= {start:DateTime}
        LIMIT 1
        """,
        params={"org": org, "ns": ns, "start": start},
    )
    return row is not None


# The passages of one document an answer returns; one more means cut.
DOCUMENT_PASSAGES = 32


async def receipted_passages(
    ch: Any, org: str, ns: str, label: ReceiptLabel, uris: Sequence[str]
) -> tuple[dict[str, list[tuple[int, int, int]]], bool]:
    """The passages the receipts under `label` name of each document of `uris`: its
    (revision, ingestion, chunk) triples, the newest ingestion first and each in chunk
    order, a chunk of -1 for a read of the whole document; and whether any document's
    list is cut at DOCUMENT_PASSAGES. A cut keeps the passages of the newest ingestions
    the run read, as the cap on an item's revisions keeps the highest."""
    if not uris:
        return {}, False
    with caller_shaped(label.narrow):
        rows = await ch.query_all(
            f"""
            SELECT item_key, doc_version, chunk_idx, max(version) AS revision
            FROM loom.read_receipts
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {label.sql}
              AND kind = {{document:String}} AND item_key IN {{uris:Array(String)}}
            GROUP BY item_key, doc_version, chunk_idx
            ORDER BY item_key, doc_version DESC, chunk_idx
            LIMIT {{per:UInt32}} BY item_key
            """,
            params={
                **label.bound,
                "org": org,
                "ns": ns,
                "document": DOCUMENT,
                "uris": list(uris),
                "per": DOCUMENT_PASSAGES + 1,
            },
        )
    out: dict[str, list[tuple[int, int, int]]] = {}
    for r in rows:
        out.setdefault(str(r["item_key"]), []).append(
            (int(r["revision"]), int(r["doc_version"]), int(r["chunk_idx"]))
        )
    cut = any(len(passages) > DOCUMENT_PASSAGES for passages in out.values())
    return {uri: passages[:DOCUMENT_PASSAGES] for uri, passages in out.items()}, cut


# The runs one item's receipts name that a list by served item keeps; one more means cut.
SERVED_RUNS = 1000


async def runs_served(ch: Any, org: str, ns: str, kind: str, key: str) -> tuple[list[str], bool]:
    """The ids of the runs whose receipts name the item, last served first, and whether
    the list is cut at SERVED_RUNS. One range of the table's primary key. A read made
    inside an MCP session carries its session's run. A receipt's stamp is a whole
    second, so runs served in one second are ordered by id: a cut keeps the same runs on
    every read."""
    with caller_shaped("an item that fewer runs were served"):
        rows = await ch.query_all(
            """
            SELECT run_id, max(ts) AS last_served
            FROM loom.read_receipts
            WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
              AND item_key = {key:String} AND run_id != '-'
            GROUP BY run_id
            ORDER BY last_served DESC, run_id
            LIMIT {lim:UInt32}
            """,
            params={"org": org, "ns": ns, "kind": kind, "key": key, "lim": SERVED_RUNS + 1},
        )
    return [str(r["run_id"]) for r in rows[:SERVED_RUNS]], len(rows) > SERVED_RUNS


async def run_cost(
    ch: Any, org: str, ns: str, session_id: str, since: datetime, until: datetime
) -> tuple[int, int, float]:
    """(turns, unpriced turns, cost in USD) of the session's turns with
    since <= turn_at <= until. An unpriced turn costs 0."""
    row = await ch.query_one(
        """
        SELECT count() AS turns, countIf(NOT priced) AS unpriced, sum(cost_usd) AS cost
        FROM loom.agent_turn_usage FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND session_id = {sid:String}
          AND turn_at >= {since:DateTime64(3)} AND turn_at <= {until:DateTime64(3)}
        """,
        params={"org": org, "ns": ns, "sid": session_id, "since": since, "until": until},
    )
    if not row:
        return 0, 0, 0.0
    turns, unpriced = int(row.get("turns") or 0), int(row.get("unpriced") or 0)
    return turns, unpriced, round(float(row.get("cost") or 0.0), 6)


__all__ = [
    "ACTIVE_HEAD_COLUMNS",
    "DERIVED_LIMIT",
    "HOLLOW",
    "HOLLOW_UNSERVED",
    "JUDGED_KINDS",
    "LINKED_HEAD_COLUMNS",
    "LIST_ORDERS",
    "MEMORY_ACTIVE",
    "MEMORY_ACTIVE_UNSERVED",
    "NOT_A_CURATOR_ROW",
    "NOT_A_REQUEST",
    "OFF_RECORD",
    "DOCUMENT_PASSAGES",
    "RECEIPT_PAIRS",
    "SERVED_RUNS",
    "RUN_COLUMNS",
    "RUN_HEAD_COLUMNS",
    "RUN_TEXT_MATCH",
    "UNSERVED_ORDERS",
    "count_runs",
    "cut_receipts",
    "fetch_run",
    "idle_client_runs",
    "insert_runs",
    "last_request_at",
    "list_runs",
    "observation_count",
    "receipted_items",
    "receipted_passages",
    "receipts_kept_by",
    "request_label",
    "run_label",
    "run_cost",
    "run_heads",
    "run_row",
    "runs_by_id",
    "runs_served",
    "runs_to_grade",
    "written_keys",
]
