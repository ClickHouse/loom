"""Statements of the retention recalculation worker: the ledger, the namespaces whose
lowering a table has not recalculated, and the TTL recalculation of a partition.

`loom.retention_restamps` holds one row per (org, namespace, table): the lowering the
table's last finished recalculation covered (`recalc_lowered_at`), and the one in flight
(`recalc_issued_lowered_at`, started at `recalc_issued_at`). Only the supervisor-lease
holder writes it. The table is named for the restamp the next release adds to it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch_names import split_table
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import EPOCH
from server.erasure.store.mutations import MutationFailed, latest_mutation

LEDGER = "loom.retention_restamps"


@dataclass(frozen=True)
class Entry:
    """A namespace whose retention was lowered, and where `table` stands on it."""

    org: str
    namespace: str
    lowered_at: datetime
    recalc_lowered_at: datetime = EPOCH
    recalc_issued_lowered_at: datetime = EPOCH
    recalc_issued_at: datetime = EPOCH

    @property
    def in_flight(self) -> bool:
        return self.recalc_issued_lowered_at > self.recalc_lowered_at


async def due(tables: list[str], *, ch: _CHClient | None = None) -> dict[str, list[Entry]]:
    """Per table of `tables`, the namespaces whose last lowering it has not recalculated
    yet. The directory is read once for all of them, and a namespace whose
    recalculation finished is not read."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT n.table_name AS table_name, n.org AS org, n.namespace AS namespace,
               n.lowered_at AS lowered_at,
               r.recalc_lowered_at AS recalc_lowered_at,
               r.recalc_issued_lowered_at AS recalc_issued_lowered_at,
               r.recalc_issued_at AS recalc_issued_at
        FROM (
            SELECT org, namespace, retention_lowered_at AS lowered_at,
                   arrayJoin({tables:Array(String)}) AS table_name
            FROM loom.namespaces FINAL
            WHERE retention_lowered_at > 0
        ) AS n
        LEFT JOIN (
            SELECT org, namespace, table_name, recalc_lowered_at, recalc_issued_lowered_at,
                   recalc_issued_at
            FROM loom.retention_restamps FINAL
            WHERE table_name IN {tables:Array(String)}
        ) AS r
            ON r.org = n.org AND r.namespace = n.namespace AND r.table_name = n.table_name
        WHERE n.lowered_at > r.recalc_lowered_at
        ORDER BY table_name, org, namespace
        SETTINGS select_sequential_consistency = 1, join_use_nulls = 0
        """,
        params={"tables": tables},
    )
    out: dict[str, list[Entry]] = {}
    for r in rows:
        out.setdefault(str(r["table_name"]), []).append(
            Entry(
                org=str(r["org"]),
                namespace=str(r["namespace"]),
                lowered_at=_naive(r["lowered_at"]),
                recalc_lowered_at=_naive(r["recalc_lowered_at"]),
                recalc_issued_lowered_at=_naive(r["recalc_issued_lowered_at"]),
                recalc_issued_at=_naive(r["recalc_issued_at"]),
            )
        )
    return out


def _naive(value: Any) -> datetime:
    if not isinstance(value, datetime):
        return EPOCH
    return value.replace(tzinfo=None)


async def record(table: str, rows: list[Entry], *, ch: _CHClient | None = None) -> None:
    """Write the ledger rows of `rows` for `table` as they now stand."""
    if not rows:
        return
    ch = ch or _default_client()
    now = naive_utc_now()
    await ch.insert(
        LEDGER,
        [
            {
                "org": e.org,
                "namespace": e.namespace,
                "table_name": table,
                "recalc_lowered_at": e.recalc_lowered_at,
                "recalc_issued_lowered_at": e.recalc_issued_lowered_at,
                "recalc_issued_at": e.recalc_issued_at,
                "updated_at": now,
            }
            for e in rows
        ],
        settings={"async_insert": 0},
    )


async def partitions(table: str, rows: list[Entry], *, ch: _CHClient | None = None) -> list[str]:
    """The partitions of `table` that hold rows of `rows`' namespaces."""
    ch = ch or _default_client()
    found: set[str] = set()
    for chunk in chunks([(e.org, e.namespace) for e in rows]):
        got = await ch.query_all(
            f"SELECT DISTINCT _partition_id AS p FROM {table}"
            " WHERE (org, namespace) IN {pairs:Array(Tuple(String, String))}",
            params={"pairs": chunk},
        )
        found.update(str(r["p"]) for r in got)
    return sorted(found)


async def server_now(*, ch: _CHClient | None = None) -> datetime:
    ch = ch or _default_client()
    row = await ch.query_one("SELECT now() AS now")
    return _naive((row or {}).get("now"))


def _materialize_tag(partition: str) -> str:
    return f"MATERIALIZE TTL IN PARTITION ID '{partition}'"


async def check_or_submit_recalculation(
    table: str, partition: str, *, since: datetime, ch: _CHClient | None = None
) -> bool:
    """Whether a recalculation of `partition` created at or after `since` has finished.
    When none was created since, this submits one and answers False: the next pass
    looks again. A failing one is killed and raises MutationFailed.
    `materialize_ttl_recalculate_only` makes it rewrite each part's recorded expiry
    under the clause the table has now and leave the rows to the next TTL merge."""
    ch = ch or _default_client()
    row = await latest_mutation(table, _materialize_tag(partition), since=since, ch=ch)
    if row is None:
        await ch.execute(
            f"ALTER TABLE {table} MATERIALIZE TTL IN PARTITION ID {{p:String}}"
            " SETTINGS mutations_sync = 0",
            params={"p": partition},
        )
        return False
    if int(row.get("is_done") or 0):
        return True
    reason = str(row.get("latest_fail_reason") or "")
    if reason:
        # A failing mutation holds back every later one on the table, erasure's included;
        # a recalculation is safe to drop, and the next pass submits it again.
        db, name = split_table(table)
        await ch.execute(
            "KILL MUTATION WHERE database = {db:String} AND table = {t:String}"
            " AND mutation_id = {id:String}",
            params={"db": db, "t": name, "id": str(row.get("mutation_id") or "")},
        )
        raise MutationFailed(f"mutation {row.get('mutation_id')} on {table} failed: {reason}")
    return False
