"""The record of the legal holds kept level with ClickHouse: the one-time step
`heads_copied:legal_holds` of the first boot under the Postgres authority
(`boot.MODE_STEPS`, `server/core/mode_steps.py`), the legal holds step of
`loom reconcile`, and the levelling at the start of each pass of the release leg
(`server/knowledge/app/hold_release.py`).

Under the Postgres authority every hold write records its row in Postgres loom.legal_holds
after its ClickHouse insert (`server/knowledge/store/pg_legal_holds.py`). The boot step
records the holds written before the record existed: it walks ClickHouse loom.legal_holds
in key order (`boot_copies.walk`) and records each hold's newest row. It leaves out the
rows of an org whose deletion has passed its Postgres batches (`past_batches`, read once):
the deletion would delete no row recorded now, and its count would find it. A hold of an
org or namespace whose name Postgres cannot store is left out, named in an error line, as
the registry's copy leaves out such a namespace (`pg_registry.copy_step`): it has no
record, its reads stay on ClickHouse, and the walk goes on to the holds after it. The
step clears nothing.

`loom reconcile` writes one direction, into the store that was restored, before it runs
any erasure again. After a ClickHouse restore `write_back` inserts into ClickHouse each
recorded row ClickHouse lacks or holds at an older version, as recorded, version included.
After a Postgres restore `record_behind` walks ClickHouse as the boot step does and
records each row the record lacks or holds at an older version. Both compare versions in
the store they read, write only rows a hold write wrote, and never move a hold back to an
older version; the store that was not restored is not written.

The release leg runs `record_behind` once a pass, so a hold write whose record write
failed is recorded by the next pass, and names a hold whose name Postgres cannot store
once a process; the boot step and a reconcile name it on every run. It runs beside hold
writes, erasures and org deletions: the upsert writes nothing over a row of the same or a
newer version, so a row an erasure scrubbed meanwhile stays scrubbed, and nothing for an
org whose deletion has left its stop wait.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import boot_copies, mode_steps, pg
from server.core.ch import sequential_reads
from server.core.logging_config import log_value
from server.knowledge.domain.legal_holds import hold_label
from server.knowledge.store import legal_holds as store
from server.knowledge.store import pg_legal_holds

log = logging.getLogger(__name__)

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
    """What a direction found: the holds it compared, those behind and, after a ClickHouse
    restore, the recorded rows of those, as the write-back inserts them."""

    compared: int
    behind: list[Behind]
    rows: tuple[dict[str, Any], ...] = ()


def _key(row: Mapping[str, Any]) -> tuple[str, str, int]:
    return str(row["org"]), str(row["namespace"]), int(row["hold_no"])


def _versions(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, int, int]]:
    return [(*_key(r), int(r["version"])) for r in rows]


def _recordable(
    rows: Sequence[dict[str, Any]],
    deleting: frozenset[str],
    named: set[tuple[str, str, int]] | None = None,
) -> list[dict[str, Any]]:
    """The rows to record: all but those of an org in `deleting`, and those of an org or
    namespace whose name Postgres cannot store, each named in an error line. The walk goes
    on past such a hold, so the holds after it are recorded. A caller that runs again and
    again hands in `named`, the holds it has named: one in it is not named again."""
    kept = []
    for row in rows:
        if row["org"] in deleting:
            continue
        if not pg.unstorable((row["org"], row["namespace"])):
            kept.append(row)
        elif named is None or _key(row) not in named:
            log.error(
                "the legal holds record skips %s/%s %s: Postgres cannot store its name",
                log_value(row["org"]),
                log_value(row["namespace"]),
                hold_label(int(row["hold_no"])),
            )
            if named is not None:
                named.add(_key(row))
    return kept


def mode_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """The step's pages, leaving out the orgs `past_batches` names."""
    deleting: frozenset[str] | None = None

    async def page(after: Any) -> mode_steps.Page:
        nonlocal deleting
        if deleting is None:
            deleting = await past_batches()
        rows, last = await store.copy_page(after, ch=ch)
        kept = _recordable(rows, deleting)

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
    compared, behind, behind_rows, after = 0, [], [], pg_legal_holds.FIRST
    while rows := await pg_legal_holds.page(after, boot_copies.PAGE):
        compared += len(rows)
        have = await store.behind_record(_versions(rows), ch=ch)
        late = [r for r in rows if _key(r) in have]
        if apply:
            await store.write_back(late, ch=ch)
        behind += [Behind(*_key(r), r["state"], _why(r["state"], have[_key(r)])) for r in late]
        behind_rows += late
        after = _key(rows[-1])
    return Brought(compared, behind, tuple(behind_rows))


async def record_behind(
    ch: Any,
    past_batches: PastBatches,
    *,
    apply: bool,
    named: set[tuple[str, str, int]] | None = None,
) -> Brought:
    """Each hold's newest ClickHouse row the record lacks or holds at an older version,
    recorded with `apply`, leaving out the orgs `past_batches` names: the legal holds step
    of a reconcile after a Postgres restore, and the release leg's levelling. A hold of an
    org whose deletion has left its stop wait is compared and never behind, since the
    upsert records nothing for it. A hold whose name Postgres cannot store is named in an
    error line on every run, or with `named`, the holds the caller has named, once.
    ClickHouse is not written."""
    deleting = await past_batches()
    compared, behind, after = 0, [], None
    while True:
        with sequential_reads():
            rows, after = await store.copy_page(after, ch=ch)
        kept = _recordable(rows, deleting, named)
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
