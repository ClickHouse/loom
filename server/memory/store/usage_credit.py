"""Retracting usage credit: the net of each label a run or a principal posted, and
the compensating events that cancel it.

A label is a `used`, `evidence`, `harm`, `misled` or `likely_used` event that
`run.complete`, `memory.outcome` or `memory.outcome_run` wrote, stamped with its `run_id`
and `actor`. A retraction never deletes or rewrites one. It appends an event of the
opposite count under the same (run_id, memory_id, event_type, credited_at, actor, agent,
consumer), so `memory_usage_totals_mv` sums the pair to zero and the ledger keeps both rows.
`credited_at` is the time of the credit a row counts: a label's own `ts`, and for a
compensation the time of the label it cancels, so a window over `credited_at` holds a
credit and its cancellation together and a second retraction of it finds nothing. Under
retention_memory_usage_events_days a retraction finds only the labels credited inside
the usage window (`usage.USAGE_WINDOW`).

A label is recorded under the name its row is stored in: a labelled row's under its
namespace's derived shadow, and, by a build before every writer did so, under the
namespace's own name. A read of a namespace's labels reads both names
(`naming.key_names`), and a compensation goes under the name of the label it cancels.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any

from server.core.ch_names import split_table
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendUnavailableError
from server.core.naming import is_shadow, key_names, target_of
from server.core.repo_base import _CHClient, _default_client
from server.memory.store.usage import (
    EVIDENCE_EVENT,
    HARM_EVENT,
    LABEL_COLUMNS,
    LABEL_KEPT,
    LIKELY_USED_EVENT,
    MISLED_EVENT,
    USAGE_WINDOW,
    USED_EVENT,
    usage_window_params,
)

log = logging.getLogger(__name__)

TABLE = "loom.memory_usage_events"
# The agent labels a retraction cancels. `recall`, `used_cited` (memory.ask's own
# credit), `acted` (the fold's observation) and the quarantine's `rejection` count
# are the server's, not a label the caller posted.
RETRACTABLE_EVENT_TYPES: tuple[str, ...] = (
    USED_EVENT,
    EVIDENCE_EVENT,
    HARM_EVENT,
    MISLED_EVENT,
    LIKELY_USED_EVENT,
)
# The columns that tie a compensation to the label it cancels, kept as a label's are.
COMPENSATION_COLUMNS = LABEL_COLUMNS | {"credited_at"}


def net_credit_sql(*, by_run: bool, by_actor: bool) -> str:
    """The non-zero net of each label in scope and inside the usage window: a run's
    (`by_run`), else the labels credited in [since, until). `by_actor` keeps only the
    caller's own labels. `ts >= ts_from` prunes months: a label and its compensations are
    written at or after the credit, and the caller passes a bound no later than that. A
    group whose label the read left out (`LABEL_KEPT`) is dropped: its compensations
    alone would net below zero and put the credit back. A group is one name's: the
    namespace's or its derived shadow's (`nss`)."""
    where = [
        "org = {org:String}",
        "namespace IN {nss:Array(String)}",
        "event_type IN {kinds:Array(String)}",
        "ts >= {ts_from:DateTime}",
    ]
    if by_run:
        where.append("run_id = {run_id:String}")
    else:
        where += ["credited_at >= {since:DateTime}", "credited_at < {until:DateTime}"]
    if by_actor:
        where.append("actor IN {actors:Array(String)}")
    return f"""
        SELECT namespace, run_id, toString(memory_id) AS mid, event_type, credited_at,
               actor, agent, consumer, sum(event_count) AS net, count() AS n
        FROM {TABLE}
        WHERE {" AND ".join(where)} AND {USAGE_WINDOW}
        GROUP BY namespace, run_id, memory_id, event_type, credited_at, actor, agent, consumer
        HAVING net != 0 AND {LABEL_KEPT}
        ORDER BY credited_at, mid, namespace, event_type, run_id, actor, agent, consumer
        LIMIT {{lim:UInt32}}
    """


async def net_credit(
    org: str,
    namespace: str,
    *,
    ts_from: datetime,
    run_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    actors: list[str] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`net_credit_sql`'s groups, at most `limit`; read sequentially consistent so a
    retry sees the compensations an earlier call committed on another replica. A
    window's read is the caller's to shape (how far back `since` is), so it runs under
    the caller-shaped ceilings."""
    from server.core.ch import caller_shaped, sequential_reads

    params: dict[str, Any] = {
        "org": org,
        "nss": key_names(namespace),
        "kinds": list(RETRACTABLE_EVENT_TYPES),
        "ts_from": ts_from,
        "lim": int(limit),
        **usage_window_params(),
    }
    if run_id is not None:
        params["run_id"] = run_id
    else:
        params["since"], params["until"] = since, until
    if actors is not None:
        params["actors"] = actors
    sql = net_credit_sql(by_run=run_id is not None, by_actor=actors is not None)
    shaped = (
        nullcontext() if run_id is not None else caller_shaped("a later since or a shorter window")
    )
    with sequential_reads(), shaped:
        return await (ch or _default_client()).query_all(sql, params=params)


async def run_has_labels(
    org: str, namespace: str, run_id: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether a label of a kind a retraction cancels names `run_id` in the namespace or
    its derived shadow, credited inside the usage window, netted to zero or not."""
    from server.core.ch import sequential_reads

    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT 1 AS hit FROM {TABLE}
            WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
              AND run_id = {{run_id:String}} AND event_type IN {{kinds:Array(String)}}
              AND {USAGE_WINDOW}
            LIMIT 1
            """,
            params={
                "org": org,
                "nss": key_names(namespace),
                "run_id": run_id,
                "kinds": list(RETRACTABLE_EVENT_TYPES),
                **usage_window_params(),
            },
        )
    return bool(rows)


async def reported_kinds(
    org: str,
    run_id: str,
    rows: Iterable[tuple[str, str, bool]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], set[str]]:
    """The kinds of label that still count under the run for each of `rows`, given as
    (stored namespace, memory id, whether it is a kept version), by (namespace, memory id),
    whichever op wrote them, read sequentially consistent so a report sent twice counts
    once whichever replica answers. A row's labels are those of its id under its name. A
    kept version's are also those of its id under its target's name: it keeps the shared
    row's id, and a build that recorded every label under the namespace's name put a kept
    version's there, so a report that build labelled is not labelled again in the shadow."""
    from server.core.ch import sequential_reads

    listed = list(rows)
    if not listed:
        return {}
    owners = {(ns, mid): (ns, mid) for ns, mid, _kept in listed}
    for ns, mid, kept in listed:
        if kept and is_shadow(ns):
            owners.setdefault((target_of(ns), mid), (ns, mid))
    with sequential_reads():
        found = await (ch or _default_client()).query_all(
            f"""
            SELECT namespace, toString(memory_id) AS mid, event_type FROM {TABLE}
            WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
              AND memory_id IN {{ids:Array(UUID)}} AND run_id = {{run_id:String}}
              AND event_type IN {{kinds:Array(String)}} AND {USAGE_WINDOW}
            GROUP BY namespace, memory_id, event_type HAVING sum(event_count) > 0
            """,
            params={
                "org": org,
                "nss": sorted({ns for ns, _mid in owners}),
                "ids": sorted({mid for _ns, mid in owners}),
                "run_id": run_id,
                "kinds": list(RETRACTABLE_EVENT_TYPES),
                **usage_window_params(),
            },
        )
    # The two lists match every pairing of a name and an id; a pair `owners` lacks is
    # another row's.
    kinds: dict[tuple[str, str], set[str]] = {}
    for r in found:
        owner = owners.get((str(r["namespace"]), str(r["mid"])))
        if owner is not None:
            kinds.setdefault(owner, set()).add(str(r["event_type"]))
    return kinds


# not a setting: it bounds what `run.get` and `run.list` read of a page's runs, not a page
_RUN_LABELS_MAX = 500


async def run_labels(
    org: str, namespace: str, run_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The reports (`used`, `misled`, `likely_used`) on the memories of the namespace and
    its derived shadow that still count under each of `run_ids`, newest first, at most 500:
    `run_id`, `mid`, `event_type` and `at`, when it was credited."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT run_id, toString(memory_id) AS mid, event_type, max(credited_at) AS at
        FROM {TABLE}
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND run_id IN {{run_ids:Array(String)}}
          AND event_type IN {{kinds:Array(String)}} AND {USAGE_WINDOW}
        GROUP BY run_id, memory_id, event_type HAVING sum(event_count) > 0
        ORDER BY at DESC, mid, event_type
        LIMIT {_RUN_LABELS_MAX}
        """,
        params={
            "org": org,
            "nss": key_names(namespace),
            "run_ids": list(run_ids),
            "kinds": [USED_EVENT, MISLED_EVENT, LIKELY_USED_EVENT],
            **usage_window_params(),
        },
    )


def compensating_rows(
    org: str, groups: list[dict[str, Any]], *, now: datetime
) -> list[dict[str, Any]]:
    """One event of -net per group, under the group's own keys and name, at `ts` now. Its
    arrival moves the totals' `bumped_at`, so the usage fold re-folds the memory; the fold
    takes the memory's last activity from its credits' `credited_at`, never from a
    compensation, nor from the positive row that puts back an over-cancel. That put-back
    is stamped at least a second after its credit time, so only the label is a positive
    row at or before it (`LABEL_KEPT`), even from a replica whose clock runs behind."""
    rows = []
    for g in groups:
        credited_at = to_naive_utc(g["credited_at"])
        net = int(g["net"])
        rows.append(
            {
                "memory_id": str(g["mid"]),
                "org": org,
                "namespace": str(g["namespace"]),
                "event_type": str(g["event_type"]),
                "event_count": -net,
                "ts": now if net > 0 else max(now, credited_at + timedelta(seconds=1)),
                "agent": str(g["agent"]),
                "consumer": str(g["consumer"]),
                "run_id": str(g["run_id"]),
                "actor": str(g["actor"]),
                "credited_at": credited_at,
            }
        )
    return rows


def compensation_token(org: str, namespace: str, groups: list[dict[str, Any]]) -> str:
    """The insert's dedup token, from the namespace and the groups it cancels: their
    names, keys, net and row count. A retry of the same read lands once; a read taken after more
    rows landed in a group gets its own token, even when the net came back to the same
    value, and so does another namespace's (a restore keeps memory ids)."""
    keyed = sorted(json.dumps(g, default=str, sort_keys=True) for g in groups)
    body = "\n".join([json.dumps([org, namespace]), *keyed])
    return "usage.retract:" + hashlib.sha256(body.encode()).hexdigest()


# A mutation that rewrites or removes rows, as `system.mutations.command` spells it:
# `(UPDATE …)`, `(DELETE …)`, and a lightweight delete's `(UPDATE _row_exists = 0 …)`.
# An index or column rebuild (`MATERIALIZE INDEX`) changes no label.
_ROW_MUTATION = "match(command, '^[( ]*(UPDATE|DELETE) ')"


async def mutation_running(ch: _CHClient | None = None) -> bool:
    """Whether a mutation that rewrites or removes the usage events' rows is unfinished.
    BackendUnavailableError (Retry-After 5 s) when the queue cannot be read: a
    retraction that cannot tell refuses rather than read a half-rewritten label."""
    db, name = split_table(TABLE)
    try:
        row = await (ch or _default_client()).query_one(
            "SELECT count() AS n FROM system.mutations WHERE database = {db:String} "
            f"AND table = {{name:String}} AND NOT is_done AND {_ROW_MUTATION}",
            {"db": db, "name": name},
        )
    except Exception as e:  # any failure reading the queue refuses the retraction
        log.warning("usage credit: could not read the mutation queue of %s: %s", TABLE, e)
        raise BackendUnavailableError(
            "could not read the mutation queue; retry", retry_after_s=5
        ) from e
    return bool(row and int(row["n"]))


async def insert_compensation(
    rows: list[dict[str, Any]], *, token: str, ch: _CHClient | None = None
) -> None:
    """Committed before the answer (no async buffer), so a retry reads them back, with
    `COMPENSATION_COLUMNS` required and `token` (`compensation_token`) for dedup."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        TABLE,
        rows,
        settings={
            "async_insert": 0,
            "wait_for_async_insert": 1,
            "insert_deduplication_token": token,
        },
        required_columns=COMPENSATION_COLUMNS,
    )


__all__ = [
    "COMPENSATION_COLUMNS",
    "RETRACTABLE_EVENT_TYPES",
    "compensating_rows",
    "compensation_token",
    "insert_compensation",
    "mutation_running",
    "net_credit",
    "net_credit_sql",
    "reported_kinds",
    "run_has_labels",
    "run_labels",
]
