"""The cadence and rate of an observed source's listings (docs/architecture/document-sources.md,
Observed access): the bounds a source's `listing_cadence_s` meets, the requests a listing
is taken to send, the state a new present starts in, and the counts an admin is shown.
The listing pass (`observed_listing`) lists at these; an add, an update, a present and
the worklist read them without it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from server.clients._checked_access import CheckedAccess
from server.core.datetimes import utc_now
from server.core.errors import BadConfigError
from server.knowledge.app import conformance, mirrors, notion_paths, source_draw
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import observed
from server.knowledge.domain.kinds.base import LISTING_CADENCE, LISTING_CADENCE_MAX_S
from server.knowledge.domain.sources import KnowledgeSource, has_home, home
from server.knowledge.store import presenters as store
from server.knowledge.store import sources as source_store
from server.settings import settings


def listing_bound_s() -> int:
    """Seconds a presenter's last complete listing admits them after it started:
    knowledge_source_acl_stale_seconds, the bound every mirrored listing is judged by, at
    most observed.LISTING_BOUND_MAX_S, so the listing rows' TTL never expires a listing
    the bound still trusts."""
    return min(int(settings.knowledge_source_acl_stale_seconds), observed.LISTING_BOUND_MAX_S)


def cadence_floor_s() -> int:
    """The smallest cadence any observed source lists at: a pass's interval, since a
    listing runs in a sync pass."""
    return int(settings.knowledge_source_sync_interval_seconds)


def listing_share() -> float:
    """The share of each cadence an observed source's listings start in: the first
    observed.LISTING_PHASE_SHARE of a pass's mirrored phase (`sync.mirrored_phase_s`),
    the only part of a pass its turn runs in, out of each sync interval, all of it at
    most. The rest of the phase is left to storing what they list, so at every load this
    admits a pass still fetches and retires. The estimate takes the phase to be the
    source's own: the deployment's other mirrored turns start in it too, and where they
    take it the source's listings fall behind and their presenters go stale, admitting
    nobody, which the stale gauge reports. A listing begun in its part may run on past
    it; the estimate counts the part alone."""
    phase = min(1.0, sync.mirrored_phase_s() / cadence_floor_s())
    return observed.LISTING_PHASE_SHARE * phase


def cadence_ceiling_s() -> int:
    """The largest cadence an observed source may set: half the listing bound, so each
    presenter is listed again before their last listing stops admitting them, and no more
    than the option takes (`LISTING_CADENCE_MAX_S`)."""
    return min(listing_bound_s() // 2, LISTING_CADENCE_MAX_S)


def bound_raises_ceiling() -> bool:
    """Whether raising knowledge_source_acl_stale_seconds raises `cadence_ceiling_s`:
    the setting is below the listing bound's own cap, and half the bound below the
    option's."""
    return listing_bound_s() < min(2 * LISTING_CADENCE_MAX_S, observed.LISTING_BOUND_MAX_S)


def cadence_of(src: KnowledgeSource) -> int:
    """The cadence the source lists each presenter at: the one its options state
    (`listing_cadence_s`), else the kind's default, at most `cadence_ceiling_s` and at
    least `cadence_floor_s`."""
    stated = src.kind_options.get(LISTING_CADENCE.key)
    stated_s = int(stated) if isinstance(stated, int) else int(LISTING_CADENCE.default)
    return max(cadence_floor_s(), min(stated_s, cadence_ceiling_s()))


type Adapter = observed.ListingAdapter[CheckedAccess]


def adapter_for(src: KnowledgeSource) -> Adapter:
    """The listing adapter of an observed source's kind, its completeness from the kind's
    release proof (`conformance.kind_person_listing`). ValueError for a kind with none."""
    if src.kind != "notion":
        raise ValueError(f"no listing adapter for a {src.kind!r} source")
    proof = conformance.kind_person_listing(src.kind)
    return notion_paths.listing(src, complete_enumeration=bool(proof.enumeration_complete))


def presenter_rps(src: KnowledgeSource, adapter: Adapter) -> float:
    """The requests a second one presenter's own credential lists at: the source's
    declared rate, else the kind's published one."""
    return source_draw.default_rps(src, adapter.documented)


def requests_each(recorded: int, stored: int, page_size: int) -> int:
    """The upstream requests each listing of a source is taken to send for its rate: the
    most any presenting or waiting person's last complete listing sent (`recorded`), and
    at least what listing its `stored` items takes at `page_size`, all a source no
    presenter has listed yet has to go on."""
    return max(recorded, observed.listing_requests(stored, page_size))


@dataclass(frozen=True, slots=True)
class Summary:
    """An observed source's presenters as an admin is shown them: presenting (`stale`
    of whom admit nobody now, `in_progress` of whom wait for their first listing) and
    waiting; the cadence it lists at, the smallest that would list every waiting
    presenter too, and the listing requests a day at its cadence."""

    presenters: int
    stale: int
    waiting: int
    in_progress: int
    cadence_s: int
    smallest_cadence_s: int
    listing_requests_per_day: int


def _rate_of(src: KnowledgeSource, recorded: int, stored: int) -> tuple[int, float]:
    """The requests each listing of `src` is taken to send at its kind's page size
    (`requests_each`, from the most a listing sent, `recorded`, and its `stored` items),
    and the requests a second each presenter's own credential lists at (`presenter_rps`)."""
    adapter = adapter_for(src)
    return requests_each(recorded, stored, adapter.page_size), presenter_rps(src, adapter)


def _summary_of(src: KnowledgeSource, found: store.Tally, stored: int) -> Summary:
    """`src`'s `Summary` from its presenter rows' tally and its stored items."""
    requests, rate_rps = _rate_of(src, found.listing_requests, stored)
    cadence = cadence_of(src)
    return Summary(
        presenters=found.presenting,
        stale=found.presenting - found.fresh,
        waiting=found.waiting,
        in_progress=found.in_progress,
        cadence_s=cadence,
        smallest_cadence_s=observed.smallest_cadence_s(
            presenters=found.presenting + found.waiting,
            requests=requests,
            rate_rps=rate_rps,
            floor_s=cadence_floor_s(),
            share=listing_share(),
        ),
        listing_requests_per_day=observed.requests_per_day(
            presenters=found.presenting, requests=requests, cadence_s=cadence
        ),
    )


async def _tally(src: KnowledgeSource, *, besides: str = "") -> store.Tally:
    """`src`'s presenter rows counted now, `besides`'s left out, a complete listing fresh
    within the listing bound (`store.tally`)."""
    now = utc_now()
    return await store.tally(
        src.org,
        src.source_id,
        fresh_from=now - timedelta(seconds=listing_bound_s()),
        now=now,
        besides=besides,
    )


async def _stored_items(src: KnowledgeSource) -> int:
    """The items `src` stores: none before its namespace has a mirror."""
    homed = await mirrors.homed(src)
    return await source_store.count_items(src.org, *home(homed)) if has_home(homed) else 0


async def summary(src: KnowledgeSource) -> Summary:
    """The observed `src`'s `Summary`, from its presenter rows and stored items now."""
    return _summary_of(src, await _tally(src), await _stored_items(src))


@dataclass(frozen=True, slots=True)
class Waiting:
    """The people waiting to be listed on an observed source: when the first of them
    presented, and the smallest cadence that lists every presenter and every one of
    them, which can exceed the largest a source may set (`cadence_ceiling_s`)."""

    since: datetime
    smallest_cadence_s: int


async def waiting(src: KnowledgeSource) -> Waiting | None:
    """The observed `src`'s `Waiting`, from its presenter rows and stored items now; None
    while nobody waits."""
    found = await _tally(src)
    if found.waiting_since is None:
        return None
    summed = _summary_of(src, found, await _stored_items(src))
    return Waiting(found.waiting_since, summed.smallest_cadence_s)


async def join_state(src: KnowledgeSource, besides: str) -> observed.PresenterState:
    """The state a new present to `src` starts in: presenting while the source's rate can
    list one more presenter at its cadence and nobody waits ahead of them, else waiting.
    Read under the namespace's sources lease, beside every other present."""
    found = await _tally(src, besides=besides)
    if found.waiting:
        return observed.PresenterState.WAITING
    requests, rate_rps = _rate_of(src, found.listing_requests, await _stored_items(src))
    fits = observed.admitted(
        presenting=found.presenting,
        waiting=1,
        cadence_s=cadence_of(src),
        requests=requests,
        rate_rps=rate_rps,
        floor_s=cadence_floor_s(),
        share=listing_share(),
    )
    return observed.PresenterState.PRESENTING if fits else observed.PresenterState.WAITING


async def require_cadence(src: KnowledgeSource, cadence_s: int) -> None:
    """Refuse a cadence the observed `src` cannot list its presenters at, waiting ones
    included, each listing sending as many requests as the largest listing sent, or its
    stored items take (`cadence_check`)."""
    found = await _tally(src)
    requests, rate_rps = _rate_of(src, found.listing_requests, await _stored_items(src))
    cadence_check(
        cadence_s,
        presenters=found.presenting + found.waiting,
        requests=requests,
        rate_rps=rate_rps,
    )


def bounds_check(cadence_s: int) -> None:
    """Refuse a cadence no observed source takes, whatever its presenters and rate: all a
    new source, which has none yet, is checked against (`_refuse`, with a pass's interval
    the smallest cadence it meets)."""
    _refuse(cadence_s, cadence_floor_s(), rate_why="")


def cadence_check(cadence_s: int, *, presenters: int, requests: int, rate_rps: float) -> None:
    """Refuse a cadence of an observed source with `presenters` presenters each sending
    `requests` requests a listing at `rate_rps` requests a second on their own accounts,
    in the share of each cadence listings start in (`listing_share`), below the smallest
    its rate holds (`observed.smallest_cadence_s`), or past the bounds (`_refuse`)."""
    smallest = observed.smallest_cadence_s(
        presenters=presenters,
        requests=requests,
        rate_rps=rate_rps,
        floor_s=cadence_floor_s(),
        share=listing_share(),
    )
    why = (
        f"{presenters:,} presenters each sending {requests:,} requests a listing must fit "
        "the rate budget of each presenter's own account, in the share of the part of "
        "each sync interval a pass's mirrored sources start in that listing takes, the "
        "rest left to storing what they list"
    )
    _refuse(cadence_s, smallest, rate_why=why)


def _refuse(cadence_s: int, smallest: int, *, rate_why: str) -> None:
    """Refuse `cadence_s` for an observed source that meets no cadence below `smallest`:
    422 BAD_CONFIG `kind_options`, as every other kind option refusal, above half the
    listing bound, past which each listing would stop admitting its presenter before the
    next one; else 422 `cadence_unmeetable` naming `smallest` below it
    (`source_draw.cadence_refusal`), bound by the rate (`rate_why`) while that is above a
    pass's interval, else by the interval, since a listing runs in a sync pass."""
    ceiling = cadence_ceiling_s()
    if cadence_s > ceiling:
        raise BadConfigError(
            f"kind_options.listing_cadence_s: at most {ceiling:,} s, half of "
            "knowledge_source_acl_stale_seconds, so each presenter is listed again before "
            "their last listing stops admitting them",
            reason="kind_options",
        )
    if cadence_s >= smallest:
        return
    if smallest > cadence_floor_s():
        raise source_draw.cadence_refusal(smallest, f"listing_cadence_s: {rate_why}", binds="rate")
    why = "a listing runs in a sync pass (knowledge_source_sync_interval_seconds)"
    raise source_draw.cadence_refusal(smallest, f"listing_cadence_s: {why}", binds="turns")


__all__ = [
    "Adapter",
    "Summary",
    "Waiting",
    "adapter_for",
    "bound_raises_ceiling",
    "bounds_check",
    "cadence_ceiling_s",
    "cadence_check",
    "cadence_floor_s",
    "cadence_of",
    "join_state",
    "listing_bound_s",
    "listing_share",
    "presenter_rps",
    "require_cadence",
    "requests_each",
    "summary",
    "waiting",
]
