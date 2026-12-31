"""Holds of the dependencies a background pass waits for: the embedder and the stores,
which every pass shares (`failures.SHARED`), and each extractor service by its URL.

A failure that names a dependency holds the pass only once the dependency is confirmed
down (`dependency_checks`). A confirmed outage holds the dependency in this process for
`failures.HOLD_FIRST_S`, doubling on each renewal up to `failures.HOLD_MAX_S`, and
nothing is charged to an item meanwhile. A shared hold (`hold_shared`) stops every pass:
the ingest worker takes no job and the sync worker starts no turn until it ends. A
service's hold (`hold_service`) stops only the work routed to it: an ingest job, a
transcription or a sync file whose format goes to that URL waits for it with no call
(`service_held`; the queue reads leave its jobs out, `held_services`), and every other
job and file goes on, so one route down never stalls another's work. Once the hold ends,
the next call to it asks whether it is back (`service_released`). Each process learns of
an outage itself and sends at most one try per hold, so nothing replica-wide lives here.
An upstream hold is one source's, stored in its sync state (`source_sync`) and renewed
from there (`renew_upstream`), never in this registry.

The registry alone, with no I/O, so a call that shows a dependency answering (an
embedding, an extraction) ends its hold from any layer; the checks that confirm an
outage are `dependency_checks`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from server.core.datetimes import utc_now
from server.knowledge.domain import failures
from server.knowledge.domain.failures import Dependency

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Hold:
    dependency: Dependency
    since: datetime  # when the outage was first confirmed, kept across renewals
    until: datetime
    backoff_s: float

    def record(self) -> dict[str, str | float]:
        """The hold as a sync state stores it and the surfaces show it."""
        return {
            "dependency": self.dependency,
            "since": self.since.isoformat(),
            "until": self.until.isoformat(),
            "backoff_s": self.backoff_s,
        }


# Each shared dependency held now or lately: its last hold, which the next renewal
# doubles and keeps the start of.
_LAST: dict[str, Hold] = {}
# When each dependency last answered after a hold: a shared one, or `extractor` once a
# held extractor service answered with no other service's hold left running.
_RECOVERED_AT: dict[str, datetime] = {}
# Each extractor service held now or lately, by URL, as `_LAST` keeps a shared one's.
_SERVICES: dict[str, Hold] = {}
# The held extractor services that answered while another service's hold still ran: the
# extractors' recovery waits for no hold to run (`_extractors_recovered`).
_ANSWERED_UNDER_HOLD: set[str] = set()


def hold_shared(dep: Dependency) -> Hold:
    """Hold the shared dependency `dep` in this process from now (`_renewed`)."""
    return _renewed(_LAST, dep, dep, f"knowledge passes: {dep} unavailable; held until %s")


def hold_service(url: str) -> Hold:
    """Hold the extractor service at `url` in this process from now (`_renewed`): the
    jobs and files routed to it wait for it (`service_held`); nothing else does."""
    return _renewed(
        _SERVICES,
        url,
        "extractor",
        "knowledge passes: an extractor service is unavailable; its work held until %s",
    )


def _renewed(held: dict[str, Hold], key: str, dep: Dependency, line: str) -> Hold:
    """The hold `held` keeps under `key`, from now for the next backoff after its last
    hold, keeping the outage's start. Confirmed again while its hold runs (by another job
    or turn of this process), the hold stands as it is; one that ended more than
    `failures.HOLD_MAX_S` ago was another outage, so the backoff starts over. `line` is
    logged once per hold this process starts, with its end."""
    now = utc_now()
    last = held.get(key)
    if last is not None and last.until > now:
        return last
    last = _same_outage(last, now)
    hold = _after(dep, last, now)
    held[key] = hold
    # Once per hold this process starts, not per job or turn that confirms it.
    log.log(logging.WARNING if last is None else logging.INFO, line, hold.until.isoformat())
    return hold


def service_held(url: str) -> Hold | None:
    """The hold of the extractor service at `url`, while it runs."""
    held = _SERVICES.get(url)
    return held if held is not None and held.until > utc_now() else None


def held_services() -> frozenset[str]:
    """The URLs of the extractor services whose hold runs now."""
    now = utc_now()
    return frozenset(url for url, held in _SERVICES.items() if held.until > now)


def service_released(url: str) -> bool:
    """Whether the hold of the extractor service at `url` ran out with no answer from it
    since: the next call to it asks whether it is back, and either answers
    (`service_answered`) or holds it again (`hold_service`)."""
    held = _SERVICES.get(url)
    return held is not None and held.until <= utc_now()


def held_for(dep: Dependency, seconds: float) -> Hold:
    """A hold of one job's or source's `dep` for `seconds` from now, kept nowhere: an
    org's embedding route held its call, which holds no other org's work."""
    now = utc_now()
    return Hold(dep, now, now + timedelta(seconds=seconds), seconds)


def renew_upstream(previous: Hold | None) -> Hold:
    """A source's upstream hold from now: `previous`, the one its sync state keeps,
    renewed for the next backoff with its start kept, unless it ended more than
    `failures.HOLD_MAX_S` ago: that was another outage, so the backoff starts over, as a
    shared hold's does. Nothing is kept here."""
    now = utc_now()
    return _after("upstream", _same_outage(previous, now), now)


def _same_outage(last: Hold | None, now: datetime) -> Hold | None:
    """`last`, unless it ended more than `failures.HOLD_MAX_S` before `now`: a hold that
    old belongs to another outage, so the next one starts over."""
    if last is not None and now - last.until > timedelta(seconds=failures.HOLD_MAX_S):
        return None
    return last


def _after(dep: Dependency, last: Hold | None, now: datetime) -> Hold:
    """The hold of `dep` from `now` for the backoff that follows `last`, keeping its start."""
    backoff = failures.next_hold_s(last.backoff_s if last is not None else None)
    since = last.since if last is not None else now
    return Hold(dep, since, now + timedelta(seconds=backoff), backoff)


def answered(*deps: Dependency) -> None:
    """`deps` answered: a hold of each ends, and its backoff starts over."""
    for dep in deps:
        if _LAST.pop(dep, None) is not None:
            _RECOVERED_AT[dep] = utc_now()


def held_shared() -> Hold | None:
    """The shared dependency held now with the latest end, if any."""
    now = utc_now()
    return max((h for h in _LAST.values() if h.until > now), key=lambda h: h.until, default=None)


def recovered_since(at: datetime | None) -> frozenset[str]:
    """The dependencies that answered again after a hold later than `at` (every one that
    did, when `at` is None): a shared one, or `extractor` (`service_answered`)."""
    _extractors_recovered()
    return frozenset(d for d, ended in _RECOVERED_AT.items() if at is None or ended > at)


def service_answered(url: str) -> None:
    """The extractor service at `url` answered, at a check, with its capabilities, or to
    an extraction or a transcription call of any caller, a refusal or a busy answer
    included: its hold ends. The extractors count as recovered (`recovered_since`) only
    once no other service's hold is left running: a file given up on an extractor names
    no service, and one routed to a service still held would be asked for again only to
    wait for it."""
    if _SERVICES.pop(url, None) is not None:
        _ANSWERED_UNDER_HOLD.add(url)
        _extractors_recovered()


def _extractors_recovered() -> None:
    """Record the extractors' recovery once a held service answered and no service's hold
    runs: at the answer, or at the first read after the last other hold ended, cleared by
    its own service's answer or run out with no call to it."""
    if _ANSWERED_UNDER_HOLD and not any(service_held(u) is not None for u in _SERVICES):
        _ANSWERED_UNDER_HOLD.clear()
        _RECOVERED_AT["extractor"] = utc_now()


def _reset_for_tests() -> None:
    _LAST.clear()
    _RECOVERED_AT.clear()
    _SERVICES.clear()
    _ANSWERED_UNDER_HOLD.clear()
