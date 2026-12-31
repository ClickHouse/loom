"""A derived shadow's coded copy: its fill, its re-stamp, and whether a search reads it.

Once every live process runs `vector_copy.SHADOW_COPY_MIGRATION`, every chunk write copies
a shadow's chunks into `loom.chunk_ivf` (`chunk_writes.shadow_copied`), each row in its
chunk's label set (`vi.copy_set_id`), so the label sets a reader holds there are key
ranges of the copy. An older build writes a shadow's chunks with no copy row, and reads a
shadow's copy rows beside its chunks, so no copy row of a shadow is written while one is
live, and a shadow's copy holds every chunk only once a fill has copied what it lacks.
Until then a search scans the shadow's chunks, which keep their vectors
(`vector_copy.drops_vector`).

- **Fill.** After the daily copy count (`vector_copy_state`), whose read lists every
  namespace that holds live chunk vectors of the serving model, each listed shadow of an
  org that takes work whose target's row of it (`methods.SHADOW_COPY_SLOT`) does not say
  `ready` has the copy rows its chunks lack copied (`copy_repo.fill_shadow`),
  `copy_fill.FILL_ROWS` chunk rows a statement along their key. Then its copy rows that
  no writer stamped move into their label set (the re-stamp, `copy_repo.restamp_shadow`):
  the copy back-fill of a build before derived shadows left them in set 0, which every
  read's ranges include, so such a row is served before the re-stamp and after it. Then
  that row says `ready`: no state row is written under a shadow's name
  (`methods.state_address`). Each statement that writes copy rows records its start on
  the row first, which an erasure waits out (`saga_steps.wait_out_copy_fill`), with the
  walk's place (`CURSOR`); a walk from the start records that start too
  (`vi.STARTED_AT`), with its first statement or, with none, its mark.
- **Bounded.** The pass checks its deadline and the worker's stop before each statement.
  A shadow it leaves keeps its place on its row, and the next pass goes on from it; the
  same shadows are filled again after `COUNT_RETRY_SECONDS` while one is left unfilled
  (`Filled.pending`), the deadline's or a failed fill's, and after a stopped pass.
- **Again.** A process below the migration writes a shadow's chunks with no copy row,
  and so does a writer whose fleet read is kept from while one was live, until the lag
  past its last beat (`lag_ms`). Nothing runs until that lag has passed
  (`Filled.waiting`). A shadow whose walk began less than the lag after such a beat, or
  before it, may lack such a chunk (`stale`), whichever process looks and however long
  after: its search scans its chunks, and the pass walks it again from the start, whose
  first statement writes its row unfilled with the new walk's start. Its row stays stale
  until then, so one whose refill fails is tried again as any unfilled shadow.
- **Read.** A search reads a shadow through its copy, by its key ranges, where its
  target's row says `ready` for the search's model and is not stale (`filled`), and scans
  its chunks elsewhere. An embedding rebuild's publication marks every shadow unfilled
  (`unmark`): the copy it publishes holds no shadow's rows. It stamps its time on the
  row (`UNMARKED_AT`), which every later write keeps, so the row of a walk that began
  before it, as one a pass under way goes on with, is `stale`: the rows behind its place
  went into the copy the publication replaced, and the pass walks it again from the start.

The fill's statements run under the tag `vector.shadow.fill`, the re-stamp's under
`vector.shadow.restamp`.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from server.core import governance_journal, instances, naming, org_registry, write_deadline
from server.core.ch import get_client, query_tag, uncounted_in_request, unscoped_write_limit_s
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import copy_fill, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.workers import pass_context

log = logging.getLogger(__name__)

FILL_TAG: Final = "vector.shadow.fill"
RESTAMP_TAG: Final = "vector.shadow.restamp"
SLOT: Final = methods.SHADOW_COPY_SLOT
# The key of the row's detail that holds the walk's place: the address and chunk of the
# chunks' key past which the fill goes on.
CURSOR: Final = "cursor"
# The place a walk starts from.
START: Final[copy_repo.Walk] = ("", -1)
# The key of the row's detail that holds when an embedding rebuild's publication last
# marked it unfilled (`unmark`), on the store's clock.
UNMARKED_AT: Final = "unmarked_at"
# The times the row keeps from the one before.
_TIMES: Final = (vi.STARTED_AT, vi.FILL_STARTED_AT, vi.READY_AT, UNMARKED_AT)
FILLED: Final = "shadow.filled"
PENDING: Final = "shadow.pending"
FAILED: Final = "shadow.failed"
WAITING: Final = "shadow.waiting"

# The (target, model) of each org's shadows a search reads through the copy, as this
# process last read them (`_readable`).
_gates: TtlCache[str, frozenset[tuple[str, str]]] = TtlCache(
    vi.STATE_CACHE_SECONDS, name="knowledge.shadow_copy", maxsize=1_024
)


@dataclass
class Filled:
    """What one pass did: its outcomes by name, whether it waited for a process below the
    migration, and whether it left a shadow unfilled; either brings the fill back
    sooner."""

    outcome: Counter[str] = field(default_factory=Counter)
    waiting: bool = False
    pending: bool = False


def lag_ms() -> int:
    """How long after a process below the migration last beat a shadow's chunk may still
    be written with no copy row: its live window, then a writer's fleet read kept from
    before its end (`chunk_writes.shadow_copied`), then the time that writer takes from its
    read to its chunks' commit, which its write deadline and the insert's limit bound: the
    writer's own limit, whatever statement bound the caller's scope sets."""
    lag_s = instances.live_window_s() + instances.FLEET_CACHE_S
    return int((lag_s + write_deadline.DEADLINE_S + unscoped_write_limit_s()) * 1000)


def stale(row: Mapping[str, Any], below_ms: int) -> bool:
    """Whether the copy of the shadow whose target's row is `row` may lack a chunk: the
    row records no start of the walk that filled the copy or fills it; that walk began
    before an embedding rebuild's publication marked the row unfilled (`UNMARKED_AT`), so
    the rows behind its place went into the copy the publication replaced; or the newest
    beat of a process below the migration, `below_ms` old (`instances.read_below`, read
    before the row), came less than `lag_ms` before that start, or after, so a chunk may
    have been written with no copy row. A live process beat within the lag, so every row
    is stale while one is. The row's own write stamped its mark or its walk's last
    statement, so the start's age on the store's clock is the row's age plus the time
    between the two."""
    detail = row["detail"]
    began = vi.stamp_ms(detail.get(vi.STARTED_AT))
    wrote = vi.stamp_ms(detail.get(vi.READY_AT if row["value"] == vi.READY else vi.FILL_STARTED_AT))
    if began is None or wrote is None:
        return True
    unmarked = vi.stamp_ms(detail.get(UNMARKED_AT))
    if unmarked is not None and began <= unmarked:
        return True
    return below_ms <= int(row["age_ms"]) + wrote - began + lag_ms()


async def filled(
    org: str, values: index_state.SlotValues | None, targets: Iterable[str], *, model: str
) -> set[str]:
    """Those of `targets` whose shadow a search of `model` reads through its copy: its
    row says `ready` in `values`, the org's slot values, and is readable for `model`
    (`_readable`). None of them with unread values."""
    if values is None:
        return set()
    marked = {t for t in targets if values.get((t, SLOT), "") == vi.READY}
    if not marked:
        return set()
    readable = await _readable(org)
    return {t for t in marked if (t, model) in readable}


async def _readable(org: str) -> frozenset[tuple[str, str]]:
    """The (target, model) of each shadow of `org` whose copy a search reads: its target's
    row says `ready` for the model and is not `stale`. The beats are read first, as
    `index_state.verified_states` reads them, so the time between the two reads never
    makes a row look newer than a beat, and the answer is kept `vi.STATE_CACHE_SECONDS`.
    None while either cannot be read, an answer that is not kept. The reads are of every
    process sharing the store and every shadow of the org, so they are the request's
    private work (`ch.uncounted_in_request`)."""
    hit = _gates.get(org)
    if hit is not None:
        return hit
    started = time.monotonic()
    try:
        with uncounted_in_request():
            below_ms, _live = await instances.read_below(
                get_client(), vector_copy.SHADOW_COPY_MIGRATION
            )
            rows = await index_state.read_slots(DOCUMENT_INDEX, [SLOT], org=org)
    except Exception as e:  # noqa: BLE001 — a search scans the shadows' chunks rather than fail
        log.warning(
            "shadow copy of %s: unread, its shadows are scanned: %s",
            log_value(org),
            error_summary(e),
        )
        return frozenset()
    found = frozenset(
        (str(r["namespace"]), str(r["detail"].get("model") or ""))
        for r in rows
        if r["value"] == vi.READY and not stale(r, below_ms)
    )
    _gates.put(org, found, started=started)
    return found


def place(row: Mapping[str, Any] | None, model: str) -> copy_repo.Walk | None:
    """Where the fill of a shadow whose target's row is `row` goes on from for `model`:
    None when the row says `ready` for it, the walk's place it keeps, or the start."""
    row = row or {}
    detail = row.get("detail") or {}
    if detail.get("model") != model:
        return START
    if row.get("value") == vi.READY:
        return None
    cursor = detail.get(CURSOR)
    return (str(cursor[0]), int(cursor[1])) if cursor else START


async def fill(
    model: str,
    counted: Collection[tuple[str, str]],
    refused: Collection[str] | None,
    *,
    deadline: float,
) -> Filled:
    """The pass over `counted`, the (org, shadow) of each shadow the count found holding
    live chunk vectors of `model`, for the orgs that take work (module docstring). No
    statement starts past `deadline` (`time.monotonic()`)."""
    shadows = [(org, ns) for org, ns in sorted(counted) if org_registry.takes_work(org, refused)]
    out = Filled()
    if not shadows:
        return out
    below_ms, live = await instances.read_below(get_client(), vector_copy.SHADOW_COPY_MIGRATION)
    if live or below_ms <= lag_ms():
        out.waiting = True
        out.outcome[WAITING] = len(shadows)
        return out
    held = {
        (str(r["org"]), str(r["namespace"])): r
        for r in await index_state.read_slots(DOCUMENT_INDEX, [SLOT])
    }
    due: dict[tuple[str, str], copy_repo.Walk] = {}
    for org, shadow in shadows:
        row = held.get((org, naming.target_of(shadow)))
        if row is not None and _walked(row) and stale(row, below_ms):
            due[(org, shadow)] = START
        elif (at := place(row, model)) is not None:
            due[(org, shadow)] = at
    if not due:
        return out
    width = await copy_repo.copy_width()

    def spent() -> bool:
        pass_context.check_stop()
        return time.monotonic() > deadline

    with query_tag(FILL_TAG):
        for (org, shadow), at in due.items():
            done = await fill_one(org, shadow, model=model, width=width, after=at, spent=spent)
            out.outcome[done] += 1
            out.pending |= done != FILLED
    return out


async def fill_one(
    org: str,
    shadow: str,
    *,
    model: str,
    width: int,
    after: copy_repo.Walk,
    spent: Callable[[], bool],
) -> str:
    """Fill one shadow's copy from the walk's place `after` and re-stamp it, then mark its
    target's row `ready`; the outcome's name: `FILLED`, `PENDING` when `spent` says the
    pass's deadline is past before a statement, or `FAILED`. Each statement's start is
    recorded on the row first, unfilled, with the place it goes on from, and a walk's
    start with its first statement, or with the mark when it sends none. A failure is the
    shadow's alone, and leaves its row unfilled, or stale for a refill that failed before
    its first statement: its search scans its chunks, and the next pass goes on from its
    place, or from the start."""
    target = naming.target_of(shadow)
    begins = after == START

    def stamps(at: str) -> tuple[str, ...]:
        return (at, vi.STARTED_AT) if begins else (at,)

    async def started() -> None:
        nonlocal begins
        await _write(org, shadow, "", model=model, at=after, stamp=stamps(vi.FILL_STARTED_AT))
        begins = False

    copied = moved = 0
    try:
        # The deletes of the copy rows of chunks gone meanwhile, and of the re-stamped
        # rows, record nothing.
        with governance_journal.not_journalled("knowledge.shadow_copy"):
            while not spent():
                walk = await copy_repo.shadow_fill_upto(
                    org, shadow, model=model, width=width, after=after
                )
                if walk is None:
                    break
                rows, upto = walk
                copied += await copy_repo.fill_shadow(
                    org, shadow, model=model, width=width, after=after, upto=upto, started=started
                )
                if rows < copy_fill.FILL_ROWS:
                    break
                after = upto
            else:
                return PENDING
            with query_tag(RESTAMP_TAG):
                while not spent():
                    batch = await copy_repo.restamp_shadow(
                        org, shadow, model=model, started=started
                    )
                    moved += batch
                    if batch < copy_repo.RESTAMP_BATCH:
                        break
                else:
                    return PENDING
        await _write(org, shadow, vi.READY, model=model, stamp=stamps(vi.READY_AT))
    except Exception as e:  # noqa: BLE001 — one shadow's fill must not cost the others theirs
        pass_context.note_failure(e, "shadow copy")
        log.warning(
            "shadow copy of %s/%s: not filled: %s",
            log_value(org),
            log_value(target),
            error_summary(e),
        )
        return FAILED
    if copied or moved:
        log.info(
            "shadow copy of %s/%s: %d rows copied, %d stamped",
            log_value(org),
            log_value(target),
            copied,
            moved,
        )
    return FILLED


async def unmark(*, actor: str, ch: _CHClient | None = None) -> None:
    """Mark every shadow's copy unfilled, its place dropped, its times kept and the
    store's clock stamped under `UNMARKED_AT`: an embedding rebuild's publication, whose
    copy holds no shadow's rows. Each shadow's search scans its chunks until the next
    count fills it again, by a walk begun after the stamp (`stale`)."""
    for row in await index_state.read_slots(DOCUMENT_INDEX, [SLOT], ch=ch):
        if _walked(row):
            await index_state.write_slot(
                DOCUMENT_INDEX,
                str(row["org"]),
                str(row["namespace"]),
                SLOT,
                "",
                detail="{}",
                keep=_TIMES,
                stamp=(UNMARKED_AT,),
                actor=actor,
                ch=ch,
            )


def _walked(row: Mapping[str, Any]) -> bool:
    """Whether a target's row says `ready` or keeps a walk's place."""
    return bool(row["value"]) or CURSOR in row["detail"]


async def _write(
    org: str,
    shadow: str,
    value: str,
    *,
    model: str,
    at: copy_repo.Walk | None = None,
    stamp: tuple[str, ...] = (),
) -> None:
    """Write the shadow's target's row of it: `value`, for `model`, with the walk's place
    `at`, the times kept and the store's clock under each key of `stamp`."""
    detail: dict[str, Any] = {"model": model}
    if at is not None:
        detail[CURSOR] = list(at)
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        naming.target_of(shadow),
        SLOT,
        value,
        detail=json.dumps(detail, sort_keys=True),
        keep=_TIMES,
        stamp=stamp,
        actor=DOCUMENT_INDEX.actor,
    )
