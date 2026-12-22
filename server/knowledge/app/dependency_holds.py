"""Holds of the dependencies a background pass shares: the embedder, the extractors and
the stores (`failures.SHARED`).

A failure that names a dependency holds the pass only once the dependency is confirmed
down (`dependency_checks.down`). A confirmed outage holds the dependency in this process
(`hold_shared`) for `failures.HOLD_FIRST_S`, doubling on each renewal up to
`failures.HOLD_MAX_S`: the ingest worker takes no job and the sync worker starts no turn
until the hold ends, and nothing is charged to an item meanwhile. Each process learns of
an outage itself and sends at most one try per hold, so nothing replica-wide lives here.
An upstream hold is one source's, stored in its sync state (`source_sync`) and renewed
from there (`renew_upstream`), never in this registry. A transcriber's hold is the
transcribe lane's alone (`hold_transcriber`): document ingest and syncs never call a
transcriber, so its outage never holds them.

The registry alone, with no I/O, so a call that shows a dependency answering (an
embedding, an extraction) ends its hold from any layer; the checks that confirm an
outage are `dependency_checks`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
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
# When each shared dependency last answered after a hold.
_RECOVERED_AT: dict[str, datetime] = {}
# The extractor services a hold of the extractors waits on: each confirmed down by a check
# and not answered since. The hold ends once none is left, so one service's answer never
# ends a hold another one's outage set.
_EXTRACTORS_DOWN: set[str] = set()
# Each transcriber held now or lately, by URL: its last hold, which the next renewal
# doubles and keeps the start of. Only the transcribe lane reads it.
_TRANSCRIBERS: dict[str, Hold] = {}


def hold_shared(dep: Dependency) -> Hold:
    """Hold the shared dependency `dep` in this process from now, for the next backoff
    after its last hold, keeping the outage's start. Confirmed again while its hold runs
    (by another job or turn of this process), the hold stands as it is; one that ended
    more than `failures.HOLD_MAX_S` ago was another outage, so the backoff starts over."""
    now = utc_now()
    last = _LAST.get(dep)
    if last is not None and last.until > now:
        return last
    last = _same_outage(last, now)
    held = _after(dep, last, now)
    _LAST[dep] = held
    # Once per hold this process starts, not per job or turn that confirms it.
    log.log(
        logging.WARNING if last is None else logging.INFO,
        "knowledge passes: %s unavailable; held until %s",
        dep,
        held.until.isoformat(),
    )
    return held


def hold_transcriber(url: str) -> Hold:
    """Hold the transcriber at `url` in this process from now, as `hold_shared` holds a
    shared dependency: confirmed again while its hold runs, the hold stands; one that ended
    more than `failures.HOLD_MAX_S` ago was another outage. The transcribe lane's jobs of
    that route wait for it (`transcriber_held`); nothing else reads it."""
    now = utc_now()
    last = _TRANSCRIBERS.get(url)
    if last is not None and last.until > now:
        return last
    last = _same_outage(last, now)
    held = _after("extractor", last, now)
    _TRANSCRIBERS[url] = held
    log.log(
        logging.WARNING if last is None else logging.INFO,
        "knowledge transcriptions: a transcriber is unavailable; its jobs held until %s",
        held.until.isoformat(),
    )
    return held


def transcriber_held(url: str) -> Hold | None:
    """The hold of the transcriber at `url`, while it runs."""
    held = _TRANSCRIBERS.get(url)
    return held if held is not None and held.until > utc_now() else None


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
    """The shared dependencies that answered again after a hold later than `at` (every
    one that did, when `at` is None)."""
    return frozenset(d for d, ended in _RECOVERED_AT.items() if at is None or ended > at)


def extractors_asked(answers: Mapping[str, bool]) -> None:
    """Whether each extractor service, by URL, answered: at a check, or by serving an
    extraction or a transcript to any caller. One that did not joins the services a hold
    of the extractors waits on, one that did leaves them and ends its own transcriber hold,
    and the extractors' hold ends once none is left."""
    for url, ok in answers.items():
        if ok:
            _EXTRACTORS_DOWN.discard(url)
            _TRANSCRIBERS.pop(url, None)
        else:
            _EXTRACTORS_DOWN.add(url)
    if not _EXTRACTORS_DOWN:
        answered("extractor")


def _reset_for_tests() -> None:
    _LAST.clear()
    _RECOVERED_AT.clear()
    _EXTRACTORS_DOWN.clear()
    _TRANSCRIBERS.clear()
