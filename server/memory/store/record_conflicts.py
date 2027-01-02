"""The conflict rows that name a record no record table holds, and their delete: the
statements of the reconcile worker's step over `loom.memory_record_conflicts`
(`server/memory/workers/orphan_vector_reconcile.py`).

A conflict row holds the values its two records gave one field and names both by record
id. A record write stores the record's row in `loom.memory_records`, whose view fills
`loom.memory_record_versions`, before it stores a conflict row naming it, so a record
neither table holds at the row's org, namespace, schema and key was removed, and the row
holds a value of it: the step deletes the row, with the statement the decision purge
deletes its records' conflict rows with. An absorb's copy is the one write that lands an
org's conflict rows before its record rows, and a later pass of it replaces the units it
copied: the worker leaves the orgs of an absorb that has not landed out of the read.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params, governance_journal, org_registry
from server.core.cell_ch import WHOLE_SETTINGS
from server.core.ch import decision_reads, mutate_org
from server.core.ch_writes import read_acknowledged
from server.core.repo_base import _CHClient, _default_client
from server.memory.store.decision_purge import _RECORD_CONFLICTS, _SYNC

# The record ids one key's row of the read carries: a key that names more keeps the rest
# for the next pass, which reads them once these rows are gone.
IDS_A_KEY: Final = 1000  # not a setting: bounds one row of the read, and a pass repeats
# The tables either of which holds a record a conflict row names.
_RECORD_TABLES: Final = ("loom.memory_records", "loom.memory_record_versions")

_AT: Final = "(org, namespace, schema_name, memory_key, record_id)"
# `named`: each record a conflict row older than the cutoff names, at the row's key. The
# record tables are read only where their sort key holds one of those (`IN named`), so the
# read follows the conflict rows' size and never a record table's. No FINAL on either
# side: any stored row of a record holds it, and a replaced version of a conflict row is
# a stored row the delete reaches like its newest. No DISTINCT: the sets and
# `groupUniqArray` take each record once. The orgs take turns under the limit: every org's
# first key, in namespace and key order, sorts before any org's second, so one org's keys
# never hold another's back. Read whole (`cell_ch.WHOLE`): a profile that cuts a read
# short instead of failing it would leave records out of a record table's side, and each
# would count as one no table holds.
_DANGLING: Final = f"""
WITH named AS (
    SELECT org, namespace, schema_name, memory_key,
           arrayJoin([prior_record_id, incoming_record_id]) AS record_id
    FROM loom.memory_record_conflicts
    WHERE detected_at < {{before:DateTime}}/*refused*/
)
SELECT org, namespace, memory_key,
       groupUniqArray({IDS_A_KEY})(toString(record_id)) AS record_ids
FROM named
WHERE {_AT} NOT IN (
          SELECT org, namespace, schema_name, memory_key, record_id
          FROM loom.memory_records WHERE {_AT} IN named)
  AND {_AT} NOT IN (
          SELECT org, namespace, schema_name, memory_key, record_id
          FROM loom.memory_record_versions WHERE {_AT} IN named)
GROUP BY org, namespace, memory_key
ORDER BY row_number() OVER (PARTITION BY org ORDER BY namespace, memory_key), org
LIMIT {{limit:UInt32}}
SETTINGS {WHOLE_SETTINGS}"""
# The purge's predicate (`decision_purge._RECORD_CONFLICTS`): the rows of the keys that
# name one of the records as the prior or the incoming one.
_DELETE: Final = f"DELETE FROM loom.memory_record_conflicts WHERE {_RECORD_CONFLICTS[1]}{_SYNC}"


class Dangling(NamedTuple):
    """A key whose conflict rows name records no record table holds at it."""

    org: str
    namespace: str
    memory_key: str
    record_ids: tuple[str, ...]


async def dangling(
    *,
    before: datetime,
    limit: int,
    refused: Collection[str] = (),
    ch: _CHClient | None = None,
) -> list[Dangling]:
    """Up to `limit` keys, the orgs in turn and each org's in namespace and key order,
    that hold a conflict row detected before `before` (naive UTC, cut to the whole second
    `detected_at` stores) naming a record that neither `loom.memory_records` nor
    `loom.memory_record_versions` holds at the row's org, namespace, schema and key, each
    with up to `IDS_A_KEY` such record ids; the orgs in `refused` are left out in the
    statement. It decides what is deleted: a decision statement, read whole, that sees
    every record row acknowledged before it (`ch_writes.read_acknowledged`). On
    SharedMergeTree that is sequential consistency. On ReplicatedMergeTree a sequential
    read waits for no plain insert, and every Loom process is sent to one replica
    (docs/operations/deployment.md): that replica first fetches every part of both
    record tables, so one the processes were moved to holds what the replica before it
    acknowledged. A part another replica takes after that fetch is not waited for."""
    client = ch or _default_client()
    params: dict[str, Any] = {"before": before.replace(microsecond=0), "limit": limit}
    sql = _DANGLING.replace("/*refused*/", org_registry.ch_refused_sql("org", refused, params))
    with decision_reads():
        settings: dict[str, Any] = {}
        for table in _RECORD_TABLES:
            settings |= await read_acknowledged(client, table)
        rows = await client.query_all(sql, params, settings=settings or None)
    return [
        Dangling(
            str(r["org"]),
            str(r["namespace"]),
            str(r["memory_key"]),
            tuple(str(i) for i in r["record_ids"]),
        )
        for r in rows
    ]


async def delete_naming(
    org: str,
    namespace: str,
    ids_by_key: Mapping[str, Collection[str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the conflict rows of one namespace that name, at a key of `ids_by_key`, one
    of that key's record ids as the prior or the incoming record, whatever their age: a
    record no table holds at the key is gone for every row there that names it. A record
    id is minted by one write of one key, and a decision move copies a record under its
    id into the other store of its collection, another namespace
    (`records.copy_records`), so within the one namespace a statement binds, several keys
    beside their ids reach no row another key's id does not name. The keys and the ids
    are bound a form field's worth at a time, each key in a statement with each of its
    ids. A lightweight delete waited for on every replica, as the purge's is: a repeat
    finds the rows gone and deletes none."""
    client = ch or _default_client()
    pairs = sorted((key, rid) for key, ids in ids_by_key.items() for rid in ids)
    with governance_journal.not_journalled("record.conflict_reconcile"):
        for some in ch_params.chunks_multi(pairs, widths=ch_params.pair_widths):
            params = {
                "org": org,
                "ns": namespace,
                "keys": sorted({key for key, _ in some}),
                "record_ids": sorted({rid for _, rid in some}),
            }
            await mutate_org([org], _DELETE, params, client=client)


__all__ = ["IDS_A_KEY", "Dangling", "dangling", "delete_naming"]
