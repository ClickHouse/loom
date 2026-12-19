"""The record of the legal holds kept level with ClickHouse: the one-time step
`heads_copied:legal_holds` of the first boot under the Postgres authority
(`boot.MODE_STEPS`, `server/core/mode_steps.py`) and the legal holds step of
`loom reconcile`.

Under the Postgres authority every hold write records its row in Postgres loom.legal_holds
after its ClickHouse insert (`server/knowledge/store/pg_legal_holds.py`). The boot step
records the holds written before the record existed: it walks ClickHouse loom.legal_holds
in key order (`boot_copies.walk`) and records each hold's newest row. It leaves out the
rows of an org whose deletion has passed its Postgres batches (`past_batches`, read once):
the deletion would delete no row recorded now, and its count would find it. A row whose
org or namespace Postgres cannot store is left unrecorded, logged by its key and counted.
The step clears nothing.

`loom reconcile` writes one direction, into the store that was restored, before it runs
any erasure again. After a ClickHouse restore `write_back` inserts into ClickHouse each
recorded row ClickHouse lacks or holds at an older version, as recorded, version included.
After a Postgres restore `record_behind` walks ClickHouse as the boot step does and
records each row the record lacks or holds at an older version. Both compare versions in
the store they read, write only rows a hold write wrote, and never move a hold back to an
older version; the store that was not restored is not written.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import boot_copies, mode_steps
from server.core.ch import sequential_reads
from server.knowledge.domain.legal_holds import hold_label
from server.knowledge.store import legal_holds as store
from server.knowledge.store import pg_legal_holds

log = logging.getLogger("loom.knowledge.legal_holds_boot")

# Reads the orgs whose open deletion has passed its Postgres batches
# (`server.erasure.store.org_deletions.past_batches`).
PastBatches = Callable[[], Awaitable[frozenset[str]]]

LACKS = "ClickHouse lacks"
RELEASED = "released since"
CHANGED = "changed since"


class Behind(NamedTuple):
    """A hold the restored store lacked or held at an older version: its key, the state
    of the newer row and, after a ClickHouse restore, what ClickHouse held of it."""

    org: str
    namespace: str
    hold_no: int
    state: str
    why: str = ""


class Brought(NamedTuple):
    """What a direction found: the holds it compared, and those behind."""

    compared: int
    behind: list[Behind]


def _key(row: Mapping[str, Any]) -> tuple[str, str, int]:
    return str(row["org"]), str(row["namespace"]), int(row["hold_no"])


def _versions(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, int, int]]:
    return [(*_key(r), int(r["version"])) for r in rows]


def _recordable(
    rows: Sequence[dict[str, Any]], deleting: frozenset[str]
) -> tuple[list[dict[str, Any]], int]:
    """The rows to record, and how many Postgres cannot store, each logged by its key. The
    rows of an org in `deleting` are neither."""
    kept, unstorable = [], 0
    for row in rows:
        if row["org"] in deleting:
            continue
        if pg_legal_holds.storable(row):
            kept.append(row)
            continue
        unstorable += 1
        log.warning(
            "legal holds record: the hold %r holds text Postgres cannot store; left unrecorded",
            _key(row),
        )
    return kept, unstorable


def mode_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """The step's pages, leaving out the orgs `past_batches` names."""
    deleting: frozenset[str] | None = None
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal deleting, skipped
        if deleting is None:
            deleting = await past_batches()
        rows, last = await store.copy_page(after, ch=ch)
        kept, unstorable = _recordable(rows, deleting)
        skipped += unstorable
        # A boot that resumed the walk counts the pages it read; an earlier boot logged
        # the keys of its own.
        if last is None and skipped:
            log.warning(
                "legal holds record: %d hold(s) Postgres cannot store left unrecorded", skipped
            )

        async def insert(conn: Any) -> int:
            return await pg_legal_holds.record_on(conn, kept)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _why(state: str, have: tuple[int, str]) -> str:
    """What ClickHouse held of a hold recorded in `state`: `have` is its newest version
    there, 0 for none, and that version's state."""
    if not have[0]:
        return LACKS
    return RELEASED if state == "released" and have[1] == "active" else CHANGED


async def write_back(ch: Any, *, apply: bool) -> Brought:
    """After a ClickHouse restore: each recorded row ClickHouse lacks or holds at an older
    version, inserted into ClickHouse with `apply`. The record is not written."""
    compared, behind, after = 0, [], pg_legal_holds.FIRST
    while rows := await pg_legal_holds.page(after, boot_copies.PAGE):
        compared += len(rows)
        have = await store.behind_record(_versions(rows), ch=ch)
        late = [r for r in rows if _key(r) in have]
        if apply:
            await store.write_back(late, ch=ch)
        behind += [Behind(*_key(r), r["state"], _why(r["state"], have[_key(r)])) for r in late]
        after = _key(rows[-1])
    return Brought(compared, behind)


async def record_behind(ch: Any, past_batches: PastBatches, *, apply: bool) -> Brought:
    """After a Postgres restore: each hold's newest ClickHouse row the record lacks or
    holds at an older version, recorded with `apply`, leaving out the orgs `past_batches`
    names. ClickHouse is not written."""
    deleting = await past_batches()
    compared, behind, after = 0, [], None
    while True:
        with sequential_reads():
            rows, after = await store.copy_page(after, ch=ch)
        kept, _ = _recordable(rows, deleting)
        compared += len(kept)
        keys = await pg_legal_holds.behind(_versions(kept))
        late = [r for r in kept if _key(r) in keys]
        if apply:
            await pg_legal_holds.record(late)
        behind += [Behind(*_key(r), r["state"]) for r in late]
        if after is None:
            return Brought(compared, behind)


def lines(found: Brought, restored: str, *, apply: bool) -> list[str]:
    """What `loom reconcile` prints of `found` after a restore of the store `restored`: the
    count, then one line per hold behind."""
    n = len(found.behind)
    if restored == "clickhouse":
        by = [sum(1 for b in found.behind if b.why == why) for why in (LACKS, RELEASED, CHANGED)]
        verb = "written" if apply else "to write"
        head = (
            f"  legal holds: {n} of {found.compared} recorded {verb} to ClickHouse "
            f"({by[0]} {LACKS}, {by[1]} {RELEASED}, {by[2]} {CHANGED})"
        )
    else:
        verb = "recorded" if apply else "to record"
        head = f"  legal holds: {n} of {found.compared} in ClickHouse {verb} in Postgres"
    return [
        head,
        *(
            f"    legal hold {hold_label(b.hold_no)}: org {b.org}, namespace {b.namespace}, "
            f"{b.state}{', ' + b.why if b.why else ''}"
            for b in found.behind
        ),
    ]
