"""The one-time steps `heads_copied:records` and `heads_copied:record_fields` of the first
boot under the Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a keyed record's active version is a head in Postgres
`loom.records` with its field rows in `loom.record_fields`
(`server/memory/store/pg_records.py`): one a key, or one a writer of the key for a
requirement, hypothesis or experiment (`pg_records.PER_WRITER`). The first step walks
`loom.memory_records` in its sort-key order and writes each head's newest active record.
A head ClickHouse holds more than one active record of keeps the newest; each other one is
closed as a later write would close it, superseded by the record after it, in a ready
`record.publish` job the publish loop sends once the process serves. A record with no key
gets no head and stays in the projection alone. The second step walks
`loom.memory_record_fields` in its own key order and copies the field rows of each record
a head holds.

Neither step clears anything: the record tables are the ClickHouse projection, and a
Postgres restore to before a step passed copies them again at the next boot or in `loom
reconcile`. A row holding text Postgres cannot store is left in ClickHouse, logged by its
key and counted when the walk ends.

After a restore of either store, `loom reconcile` makes the projection's active keyed
records the heads again (`reconcile_after_restore`).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from itertools import groupby
from typing import Any

from server.core import mode_steps, pg
from server.core.datetimes import naive_utc_now_seconds
from server.erasure.domain.scopes import Unfinished
from server.memory.store import next_version, pg_records
from server.memory.store.records import (
    copy_fields_page,
    copy_heads_page,
    keys_written_since,
    projection_of_keys,
)

log = logging.getLogger("loom.memory.records_boot")


def _head_of(row: dict[str, Any]) -> tuple[str, ...]:
    return (row["org"], row["namespace"], *pg_records.head_key(row))


def heads_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The heads' pages. Every row is copied, an unfinished erasure's scope included
    (`unfinished` is unused): the resumed saga's `pg_records.delete` and
    `records.tombstone` remove its heads and its ClickHouse rows, while a key left out would
    keep its active records in the projection with no head, and a later write of the key
    would leave two."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        rows, last = await copy_heads_page(None if after is None else json.loads(after), ch=ch)
        heads: list[dict[str, Any]] = []
        closed: list[dict[str, Any]] = []
        now = naive_utc_now_seconds()
        for key, group in groupby(rows, key=_head_of):
            newer, *older = group
            if not pg_records.storable_head(newer):
                skipped += 1
                log.warning(
                    "records copy: the head %r holds text Postgres cannot store; left in "
                    "ClickHouse",
                    key,
                )
                continue
            heads.append(newer)
            for row in older:
                # A job's index holds the record's user; the rest of its text is encoded.
                if pg.unstorable(row["user_id"]):
                    log.warning(
                        "records copy: record %s of the head %r is not closed: its user holds "
                        "text Postgres cannot store",
                        row["record_id"],
                        key,
                    )
                else:
                    closed.append(
                        pg_records.close(
                            row,
                            status="superseded",
                            close_at=newer["valid_at"] or newer["updated_at"],
                            version=next_version(),
                            now=now,
                        )
                    )
                newer = row
        if last is None and skipped:
            log.warning(
                "records copy: %d head(s) Postgres cannot store left in ClickHouse", skipped
            )

        async def insert(conn: Any) -> int:
            return await pg_records.copy_heads(conn, heads, closed)

        # JSON text inside the jsonb cursor, since jsonb refuses the escape of a NUL.
        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)


def fields_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The field rows' pages, after the heads': each field row of a record a head holds.
    `unfinished` is unused, as for the heads."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        rows, last = await copy_fields_page(None if after is None else json.loads(after), ch=ch)
        kept = []
        for row in rows:
            if pg_records.storable_field(row):
                kept.append(row)
                continue
            skipped += 1
            log.warning(
                "record fields copy: the field %r of record %s holds text Postgres cannot "
                "store; left in ClickHouse",
                row["field_name"],
                row["record_id"],
            )
        if last is None and skipped:
            log.warning(
                "record fields copy: %d field row(s) Postgres cannot store left in ClickHouse",
                skipped,
            )

        async def insert(conn: Any) -> int:
            return await pg_records.copy_fields(conn, kept)

        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)


# The steps of this module, in the order they run (`boot.MODE_STEPS` holds them too).
STEPS = {"heads_copied:records": heads_step, "heads_copied:record_fields": fields_step}
# Keys per round of the reconcile: one Postgres read, two ClickHouse reads and one
# Postgres transaction.
_RECONCILE_KEYS = 1000  # not a setting: an operator command's page


async def reconcile_after_restore(after: datetime, *, apply: bool, ch: Any) -> tuple[int, int]:
    """`loom reconcile`, after the erasures ran again: over each key a head or a
    projection row was written for at or after `after`, the projection's active records
    made the heads. A head the projection lacks, or holds only closed, is sent again above
    the projection's version; an active keyed record with no head is closed, superseded
    when its key has a head and retired otherwise, each checked again under the keys'
    record locks, so a write that commits beside the reads keeps its record
    (`pg_records.republish`). Nothing is deleted: the history and conflict rows ClickHouse
    holds stay. Under `apply`, a restore to before the copy steps passed runs them first,
    as the next boot would, so the heads come back from the projection; a dry run of such
    a restore counts nothing. Returns the heads sent again and the records closed (to send
    and to close, in a dry run)."""
    if apply:
        for name, make in STEPS.items():
            await mode_steps.run_once(name, make(ch, Unfinished()))
    elif await mode_steps.open_steps(list(STEPS)):
        return 0, 0
    keys = set(await pg_records.keys_written_since(after))
    keys |= {k for k in await keys_written_since(after, ch=ch) if not pg.unstorable(list(k))}
    by_namespace: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for org, namespace, schema_name, memory_key in keys:
        by_namespace.setdefault((org, namespace), []).append((schema_name, memory_key))
    sent = closed = 0
    for (org, namespace), pairs in sorted(by_namespace.items()):
        pairs.sort()
        for start in range(0, len(pairs), _RECONCILE_KEYS):
            part = pairs[start : start + _RECONCILE_KEYS]
            heads = await pg_records.heads_of_keys(org, namespace, part)
            active, newest = await projection_of_keys(org, namespace, part, ch=ch)
            stale, closing = _repairs(heads, active, newest)
            if not apply:
                sent, closed = sent + len(stale), closed + len(closing)
            elif stale or closing:
                raised, shut = await pg_records.republish(org, namespace, stale, closing)
                sent, closed = sent + raised, closed + shut
    return sent, closed


def _repairs(
    heads: dict[tuple[str, ...], pg_records.Prior],
    active: list[dict[str, Any]],
    newest: dict[str, int],
) -> tuple[list[tuple[pg_records.Prior, int]], list[tuple[dict[str, Any], str | None]]]:
    """The heads the projection holds no active row of, each with the newest version it
    holds of that record, and the closed versions of its active rows no head holds, each
    with the record id of the head it would have (`pg_records.head_key`; None for none),
    which the repair checks again under the key's lock."""
    shown = {str(r["record_id"]) for r in active}
    stale = [
        (head, newest.get(head.record["record_id"], 0))
        for head in heads.values()
        if head.record["record_id"] not in shown
    ]
    now = naive_utc_now_seconds()
    closing: list[tuple[dict[str, Any], str | None]] = []
    for row in active:
        head = heads.get(pg_records.head_key(row))
        if head is not None and str(row["record_id"]) == head.record["record_id"]:
            continue
        if head is None:
            closing.append((pg_records.retired(row), None))
            continue
        shut = pg_records.close(
            row,
            status="superseded",
            close_at=head.record["valid_at"] or head.record["updated_at"],
            version=next_version(),
            now=now,
        )
        closing.append((shut, head.record["record_id"]))
    return stale, closing
