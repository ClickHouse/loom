"""The first boot's steps `heads_copied:records` and `heads_copied:record_fields` under
the Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`), `loom
reconcile`'s repair of the record heads after a restore (`reconcile_after_restore`), and
the pages of the one-time relabel of the heads the `record_relabel` worker runs
(`relabel_page`), which also stores the published label of a head that stores none.

The first step makes each head's newest active ClickHouse record the head (one a key, or
one a writer for `pg_records.PER_WRITER`) and closes the head's other active records in a
ready `record.publish` job; a record with no key gets no head. The second copies the field
rows of the records a head holds. Neither step clears ClickHouse, which stays the
projection, and a row holding text Postgres cannot store stays there, logged and counted.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Sequence
from datetime import datetime
from itertools import groupby
from operator import itemgetter
from typing import Any, Final, NamedTuple

from server.core import jobs, label_scope, mode_steps, org_registry, pg
from server.core.datetimes import as_aware_utc, naive_utc_now_seconds
from server.erasure.domain.scopes import Unfinished
from server.memory.store import next_version, pg_records, records_copy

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
        rows, last = await records_copy.copy_heads_page(
            None if after is None else json.loads(after), ch=ch
        )
        heads: list[dict[str, Any]] = []
        closed: list[dict[str, Any]] = []
        now = naive_utc_now_seconds()
        for key, group in groupby(rows, key=_head_of):
            newer, *older = group
            if not records_copy.storable_head(newer):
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
            return await records_copy.copy_heads(conn, heads, closed)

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
        rows, last = await records_copy.copy_fields_page(
            None if after is None else json.loads(after), ch=ch
        )
        kept = []
        for row in rows:
            if records_copy.storable_field(row):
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
            return await records_copy.copy_fields(conn, kept)

        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)


# The steps of this module, in the order they run (`boot.MODE_STEPS` holds them too).
STEPS = {"heads_copied:records": heads_step, "heads_copied:record_fields": fields_step}
# Keys per round of the reconcile: one Postgres read, two ClickHouse reads and one
# Postgres transaction.
_RECONCILE_KEYS = 1000  # not a setting: an operator command's page


async def reconcile_after_restore(after: datetime, *, apply: bool, ch: Any) -> tuple[int, int]:
    """`loom reconcile`, after the erasures ran again, over each key a head or a projection
    row was written for at or after `after`: a head the projection holds no active row of
    is sent again, one it holds at the head's version with other label columns than its
    writer's row carries, or than the head stores as published, is sent again at that
    version with its writer's row's label, which the head then stores, and an active
    record no head holds is closed (`records_copy.republish` checks each again under the
    keys' record locks). Nothing is deleted. Under `apply` the copy steps run first when a
    restore undid them; a dry run of such a restore counts nothing. Returns the heads sent
    and the records closed (to send and to close, in a dry run)."""
    if apply:
        for name, make in STEPS.items():
            await mode_steps.run_once(name, make(ch, Unfinished()))
    elif await mode_steps.open_steps(list(STEPS)):
        return 0, 0
    keys = set(await records_copy.head_keys_since(after))
    projected = await records_copy.projection_keys_since(after, ch=ch)
    keys |= {k for k in projected if not pg.unstorable(list(k))}
    by_namespace: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for org, namespace, schema_name, memory_key in keys:
        by_namespace.setdefault((org, namespace), []).append((schema_name, memory_key))
    sent = closed = 0
    for (org, namespace), pairs in sorted(by_namespace.items()):
        pairs.sort()
        for start in range(0, len(pairs), _RECONCILE_KEYS):
            part = pairs[start : start + _RECONCILE_KEYS]
            heads = await records_copy.heads_of_keys(org, namespace, part)
            active, newest = await records_copy.projection_of_keys(org, namespace, part, ch=ch)
            stale, closing, due = _repairs(heads, active, newest)
            if not apply:
                sent, closed = sent + len(stale) + len(due), closed + len(closing)
            elif stale or closing or due:
                raised, shut = await records_copy.republish(org, namespace, stale, closing, due)
                sent, closed = sent + raised, closed + shut
    return sent, closed


def _repairs(
    heads: dict[tuple[str, ...], pg_records.Prior],
    active: list[dict[str, Any]],
    newest: dict[str, int],
) -> tuple[
    list[tuple[pg_records.Prior, int]],
    list[tuple[dict[str, Any], str | None]],
    list[pg_records.Prior],
]:
    """The heads the projection holds no active row of, each with the newest version it
    holds of that record; the closed versions of its active rows no head holds, each with
    the record id of the head it would have (`pg_records.head_key`; None for none); and
    the heads `relabelled` names. The repair checks each again under the key's lock."""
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
            closing.append((pg_records.closed_now(row), None))
            continue
        shut = pg_records.close(
            row,
            status="superseded",
            close_at=head.record["valid_at"] or head.record["updated_at"],
            version=next_version(),
            now=now,
        )
        closing.append((shut, head.record["record_id"]))
    return stale, closing, relabelled(heads, active)


def relabelled(
    heads: dict[tuple[str, ...], pg_records.Prior], active: list[dict[str, Any]]
) -> list[pg_records.Prior]:
    """The heads the projection holds an active row of at their version whose label
    columns differ from their writer's row's (`Prior.label`), a version published before
    the build that labels record versions or before that row took or lost a removal, or
    from those its close would carry (`Prior.published`), which a restore of one store or
    an older build's repair leaves apart."""
    return [head for head, row in _shown_at_version(heads, active) if _label_drifted(row, head)]


def unstored_published(
    heads: dict[tuple[str, ...], pg_records.Prior],
    active: list[dict[str, Any]],
    unstored: set[str],
) -> list[tuple[pg_records.Prior, dict[str, Any]]]:
    """The heads of `unstored`, the record ids of those that store no published label
    (NULL), which a build before that column wrote, each with the projection's active row
    of it at its version when that row carries its writer's row's label columns, the ones
    that version was published with (`records_copy.store_published`). A head `relabelled`
    names is left out, since its send stores the label it sends, and one the projection
    holds at another version too: no row shows the label its own version was published
    with."""
    return [
        (head, row)
        for head, row in _shown_at_version(heads, active)
        if head.record["record_id"] in unstored and not _label_drifted(row, head)
    ]


def _shown_at_version(
    heads: dict[tuple[str, ...], pg_records.Prior], active: list[dict[str, Any]]
) -> list[tuple[pg_records.Prior, dict[str, Any]]]:
    """Each head the projection holds an active row of at the head's version, with that
    row."""
    shown = {str(r["record_id"]): r for r in active}
    return [
        (head, row)
        for head in heads.values()
        if (row := shown.get(head.record["record_id"])) is not None
        and int(row["version"]) == head.record["version"]
    ]


# The record of the one-time relabel of the heads in `loom.mode_step_passes`, apart from
# `records_relabelled`, that of a build whose walk stores a published label only on the
# heads it sends: this walk reads every head, those that walk read included
# (docs/architecture/rolling-upgrades.md, rule 984).
RELABEL_STEP: Final = "record_heads_labelled"
# The first migration whose every build publishes a record version's label beside its rows
# (the `label` entry of a `record.publish` job), which came with no migration of its own:
# schemas/migrations/477_kept_sides_gate.sql is the first file after it. A publisher below
# it sends a relabel's rows with the defaults at the same version, which `FINAL` keeps as
# the last insert, and a job it enqueued carries no label.
RECORD_LABELS_MIGRATION: Final = 477


class RelabelCursor(NamedTuple):
    """Where the relabel stands, as its record's cursor holds it (`_asdict`, and
    `RelabelCursor(**cursor)` back): the time on Postgres's clock of the pass that started
    the walk, before which an org's open `record.publish` jobs hold its heads back
    (`since`); the last head the round read, None once the round has read each of its
    heads (`after`); the orgs whose heads a round skipped, left to walk (`skipped`); and
    the one org the round walks, None for the first round, which walks every org (`org`)."""

    since: str
    after: list[str] | None
    skipped: list[str]
    org: str | None = None

    @property
    def started(self) -> datetime:
        """`since` as a time."""
        return datetime.fromisoformat(self.since)

    def past(self, page: RelabelPage) -> RelabelCursor:
        """The cursor after `page`, one of this round's pages."""
        return self._replace(after=page.last, skipped=sorted({*self.skipped, *page.left_out}))


class RelabelPage(NamedTuple):
    """What one page of the relabel did: the heads it read, those it sent again and those
    it skipped; the cursor to go on from, None once no head was left past the one it
    started at; whether a shut cell gate held it at that cursor before the page's end; the
    orgs whose heads it skipped, sorted; and the heads it stored a published label on."""

    read: int
    sent: int
    skipped: int
    last: list[str] | None
    held: bool = False
    left_out: tuple[str, ...] = ()
    stored: int = 0


async def relabel_page(
    after: Sequence[str],
    refused: Collection[str],
    *,
    since: datetime,
    ch: Any,
    only: str | None = None,
) -> RelabelPage:
    """One page of the relabel: the next heads past `after` (org, namespace, record id;
    `records_copy.heads_page`), of the org `only` alone when it is given, each of them
    `relabelled` names sent again at its version with its field rows and its writer's label
    (`records_copy.republish`, which checks it again under the key's record lock), and
    each `unstored_published` names given the label its version was published with
    (`records_copy.store_published`, which checks it again the same way). The heads of an
    org are skipped and the org named while it holds a `record.publish` job enqueued
    before `since` (`jobs.open_before`), which may carry no label and land after the page
    passed its head, or while it takes no work (`org_registry.takes_work`: suspended,
    deleting or deleted). A shut cell gate holds the page before the namespace
    it reached, and the page counts the heads of the namespaces before that one alone."""
    rows = await records_copy.heads_page(after, org=only)
    if not rows:
        return RelabelPage(0, 0, 0, None)
    waiting = await jobs.open_before(pg_records.KIND, since, {r["org"] for r in rows})
    last, read, sent, skipped, stored = list(after), 0, 0, 0, 0
    left_out: set[str] = set()
    for (org, namespace), group in groupby(rows, key=itemgetter("org", "namespace")):
        part = list(group)
        if org not in waiting and org_registry.takes_work(org, refused):
            raised, labelled = await _relabel(org, namespace, part, ch=ch)
            sent, stored = sent + raised, stored + labelled
        elif org not in waiting and org_registry.gate_shut():
            return RelabelPage(read, sent, skipped, last, True, tuple(sorted(left_out)), stored)
        else:
            skipped += len(part)
            left_out.add(org)
        read += len(part)
        last = [org, namespace, part[-1]["record_id"]]
    return RelabelPage(read, sent, skipped, last, False, tuple(sorted(left_out)), stored)


async def _relabel(
    org: str, namespace: str, part: list[dict[str, Any]], *, ch: Any
) -> tuple[int, int]:
    """Send again each head of `part`, one namespace's heads of a page, that `relabelled`
    names, and store the published label of each `unstored_published` names; the heads
    sent and those stored on. The heads of their keys outside the page (another writer's,
    for a schema of `pg_records.PER_WRITER`) are left to their own page."""
    keys = sorted({(r["schema_name"], r["memory_key"]) for r in part})
    ids = {r["record_id"] for r in part}
    unstored = {r["record_id"] for r in part if r["published_unstored"]}
    found = await records_copy.heads_of_keys(org, namespace, keys)
    heads = {k: h for k, h in found.items() if h.record["record_id"] in ids}
    active = await records_copy.active_of_keys(org, namespace, keys, ch=ch)
    stored = await records_copy.store_published(
        org, namespace, unstored_published(heads, active, unstored)
    )
    due = relabelled(heads, active)
    if not due:
        return 0, stored
    sent, _ = await records_copy.republish(org, namespace, (), (), due)
    return sent, stored


async def next_round(cursor: RelabelCursor, refused: Collection[str]) -> RelabelCursor | None:
    """The round after `cursor`'s, which has read each of its heads: None once no org is
    left to walk; else the heads of the first org left that takes work now and holds no
    `record.publish` job enqueued before the walk started (`jobs.open_before`), from its
    first, or while none does a round that reads nothing, its orgs still left. An org a
    round skipped is left to walk while it holds a head and is neither deleting nor deleted
    (`org_registry.retired_of`), so one whose job stays open stays left, as a suspended org
    does."""
    if not cursor.skipped:
        return None
    retired = await org_registry.retired_of(cursor.skipped)
    held = await records_copy.orgs_with_heads(cursor.skipped)
    left = [org for org in cursor.skipped if org in held and org not in retired]
    if not left:
        return None
    working = [org for org in left if org_registry.takes_work(org, refused)]
    waiting = await jobs.open_before(pg_records.KIND, cursor.started, working)
    ready = [org for org in working if org not in waiting]
    if not ready:
        return cursor._replace(after=None, skipped=left, org=None)
    org = ready[0]
    start = [org, *records_copy.HEADS_START[1:]]
    return cursor._replace(after=start, skipped=[o for o in left if o != org], org=org)


async def relabel_after_restore(after: datetime, *, apply: bool) -> bool:
    """After a ClickHouse restore, `after` its point less the write margin: whether the
    relabel's record goes (in a dry run, would go), as it does when it exists and its walk
    did not pass before `after`, since the restore took back what the walk sent after that
    and nothing else sends it again. Under `apply` the record is deleted, so the
    `record_relabel` worker walks every head again from the first; a restore runs with
    every process stopped, so none holds the walk passed in memory."""
    cursor, passed_at = await mode_steps.recorded(RELABEL_STEP)
    if cursor is None and passed_at is None:
        return False
    if passed_at is not None and as_aware_utc(passed_at) < as_aware_utc(after):
        return False
    if apply:
        await mode_steps.forget(RELABEL_STEP)
    return True


def _label_drifted(row: dict[str, Any], head: pg_records.Prior) -> bool:
    """Whether the projection's active row of `head` carries other label columns than its
    writer's row (`Prior.label`) or than its close would (`Prior.published`)."""
    shown = label_scope.carried(row)
    return any(shown != label_scope.carried(held or {}) for held in (head.label, head.published))
