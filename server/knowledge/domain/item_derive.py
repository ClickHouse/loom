"""A source's re-derivation after a profile change: the state of its lap over the stored
items, the cancel and resume a namespace admin writes beside it, and when a lap starts
(docs/architecture/links.md#re-deriving-after-a-profile-change). Pure.

A lap starts when the profile's version passes the one the last lap targeted (a
backfill), or when the profile class digests this build applies are not those the last
lap targeted (a catch-up: the first lap once the link writers run, a build that applies
a new class, a shipped extractor's new version). An item is behind when its derivation
record is missing, not `current`, of another revision, or not at those digests; classes
a build does not apply are never compared, so builds that apply different classes do not
re-derive each other's items. A lap that targets a class a build does not apply is a
later build's, which that build alone walks and ends: an earlier build's walk would pass
over the items behind on that class alone.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Set
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from typing import Any, Final, Literal, NamedTuple, Protocol

from server.knowledge.domain.source_profile import (
    TEXT_CLASS,
    digest_current,
    digest_parts,
    digest_text,
)

# not a setting: one source's failure entries (about 100 KB of state)
FAILURES_KEPT: Final = 1_000
# not a setting: the addresses one state carries to try again first
RETRY_KEPT: Final = 1_000
# not a setting: passes an item may fail before it counts as unprocessed
MAX_ATTEMPTS: Final = 3
# not a setting: the least time between two checks of an idle source for derives left
# pending by a failed wave
REPAIR_EVERY_S: Final = 3_600
# not a setting: the records one page of the check for items a build that derives from
# the stored text derived reads (`text_check_due`)
TEXT_CHECK_ITEMS: Final = 100
# not a setting: how far before its last read, or before the last lap's start, the check
# reads. A record lands after the time its version was taken by its wave's run, on a
# clock up to `past_time.CLOCK_MARGIN_S` off, both far under an hour.
TEXT_CHECK_MARGIN_S: Final = REPAIR_EVERY_S
_NS: Final = 1_000_000_000
# The reason an item whose claim another writer held counts under, once the retry list
# cannot hold it and no later read finds it again.
BUSY: Final = "busy"
# The reason a copy counts under when a changed strip rule left it without text that
# only a fetch from the upstream restores.
REFETCH_PENDING: Final = "refetch_pending"

WireState = Literal["current", "backfill", "catch_up", "cancelled"]


class Phase(StrEnum):
    IDLE = "idle"  # no lap runs; answered `current`
    BACKFILL = "backfill"  # a lap a profile apply started
    CATCH_UP = "catch_up"  # a lap the classes this build applies started
    CANCELLED = "cancelled"


_LAPS: Final = (Phase.BACKFILL, Phase.CATCH_UP)


class Record(Protocol):
    """What `behind` reads of a derivation record."""

    @property
    def state(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def profile_digest(self) -> str: ...


def _int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _float(value: Any) -> float:
    return float(value) if type(value) in (int, float) and value >= 0 else 0.0


def _phase(value: Any) -> Phase:
    try:
        return Phase(value)
    except ValueError:
        return Phase.IDLE


def _counts(value: Any) -> dict[str, int]:
    found = value if isinstance(value, dict) else {}
    return {str(k): n for k, v in found.items() if (n := _int(v))}


@dataclass
class DeriveState:
    """A source's lap, written only by the holder of the source's turn lease. A row
    written for another source id (an earlier source of the name) reads as a new state,
    and so does one a build cannot read."""

    source_id: str = ""
    phase: Phase = Phase.IDLE
    cancelled_phase: Phase = Phase.IDLE  # the phase a resume restores
    profile_version: int = 0  # the version the last lap targeted
    target_digest: str = ""  # the class digests the last lap targeted (`digest_text`)
    cursor: str = ""  # the last address the lap examined
    walked: bool = False  # the lap examined the source's last address
    swept: bool = False  # the lap's end check for records still behind read its last page
    swept_to: str = ""  # the last address that check found, past which it reads next
    done: int = 0
    total: int = 0
    unprocessed: dict[str, int] = field(default_factory=dict)  # by reason
    failures: dict[str, int] = field(default_factory=dict)  # "<uri>@<revision>" -> passes
    retry: list[str] = field(default_factory=list)  # tried first by the next pass
    # the documents' highest version when the repair's last read of every pending record
    # started: a later write is read by the next one
    done_at: int = 0
    # the last address the repair's read under way reached: its next check reads past it
    repaired_to: str = ""
    checked_at: float = 0.0  # epoch seconds of the last repair check
    started_at: float = 0.0
    finished_at: float = 0.0
    control_at: float = 0.0  # the time of the control row read last
    # epoch seconds of the last check for items a build that derives from the stored
    # text derived (`text_check_due`) that ended or failed
    text_checked_at: float = 0.0
    # the position, (record version in ns, address), past which the check reads next
    # (`text_check_from`); a build that does not know the fields drops them when it
    # writes the state, and the check then reads from the last lap's start
    text_checked_to: int = 0
    text_checked_uri: str = ""

    @classmethod
    def of(cls, detail: Mapping[str, Any], source_id: str) -> DeriveState:
        if detail.get("source_id") != source_id:
            return cls(source_id)
        retry = detail.get("retry")
        return cls(
            source_id,
            _phase(detail.get("phase")),
            _phase(detail.get("cancelled_phase")),
            _int(detail.get("profile_version")),
            str(detail.get("target_digest") or ""),
            str(detail.get("cursor") or ""),
            detail.get("walked") is True,
            detail.get("swept") is True,
            str(detail.get("swept_to") or ""),
            _int(detail.get("done")),
            _int(detail.get("total")),
            _counts(detail.get("unprocessed")),
            _counts(detail.get("failures")),
            [str(u) for u in retry[:RETRY_KEPT]] if isinstance(retry, list) else [],
            _int(detail.get("done_at")),
            str(detail.get("repaired_to") or ""),
            _float(detail.get("checked_at")),
            _float(detail.get("started_at")),
            _float(detail.get("finished_at")),
            _float(detail.get("control_at")),
            _float(detail.get("text_checked_at")),
            _int(detail.get("text_checked_to")),
            str(detail.get("text_checked_uri") or ""),
        )

    def stored(self) -> dict[str, Any]:
        """The state as its row's `detail` holds it."""
        return asdict(self)

    @property
    def lap(self) -> bool:
        """Whether a lap runs: a backfill or a catch-up."""
        return self.phase in _LAPS

    def start(self, phase: Phase, version: int, wanted: Mapping[str, str], now: float) -> None:
        """A new lap from the first address; the caller sets `total`. Items left to try
        again stay first."""
        self.phase, self.cancelled_phase = phase, Phase.IDLE
        self.profile_version, self.target_digest = version, digest_text(wanted)
        self.cursor, self.walked, self.swept, self.swept_to = "", False, False, ""
        self.done = self.total = 0
        self.unprocessed, self.failures = {}, {}
        self.started_at, self.finished_at = now, 0.0

    def text_checked(self, now: float, last: tuple[int, str] | None) -> None:
        """A page of the check ran. `last`: the position of the last record of a full
        page with no item behind, which the next pass reads past; None when the check
        ended, and the next one, REPAIR_EVERY_S on, reads past `now` less
        TEXT_CHECK_MARGIN_S."""
        if last is not None:
            self.text_checked_to, self.text_checked_uri = last
            return
        self.text_checked_at = now
        self.text_checked_to = int(now * _NS) - TEXT_CHECK_MARGIN_S * _NS
        self.text_checked_uri = ""

    def finish(self, now: float) -> None:
        """The lap ended: every address examined and nothing left to try again. `done_at`
        is the repair's own, so the first repair after the lap reads the records a failed
        wave left `pending`, a deleted item's included, which the lap's reads of live
        items never find."""
        self.phase, self.cursor = Phase.IDLE, ""
        self.walked, self.swept, self.swept_to = False, False, ""
        self.finished_at = now

    def resume(self) -> None:
        """The cancelled lap goes on from its cursor and tries again the items it gave up
        on: their failures and counts are cleared, and the lap's end check, which finds
        every item still behind, reads from the first address again."""
        self.phase, self.cancelled_phase = self.cancelled_phase, Phase.IDLE
        self.failures, self.unprocessed = {}, {}
        self.swept, self.swept_to = False, ""

    @property
    def ending(self) -> bool:
        """Whether no later read of the lap finds an item again: its end check for items
        still behind started, and each of its reads starts past the last."""
        return self.lap and (self.swept or bool(self.swept_to))

    def count(self, reason: str, n: int = 1) -> None:
        self.unprocessed[reason] = self.unprocessed.get(reason, 0) + n

    def _untracked(self, reason: str) -> None:
        """An item past the state's bounds: left to the lap's end check, which finds
        every item still behind, or, once nothing finds it again, counted unprocessed
        under `reason`, so each item counts once. While no lap runs it counts none: the
        repair and every sync turn read its `pending` record again."""
        if self.ending:
            self.count(reason)

    def defer(self, uri: str, reason: str) -> None:
        """Try `uri` again first; past RETRY_KEPT it is untracked (`_untracked`)."""
        if uri in self.retry:
            return
        if len(self.retry) < RETRY_KEPT:
            self.retry.append(uri)
        else:
            self._untracked(reason)

    def note_failure(self, uri: str, revision: int, reason: str) -> None:
        """One more failed pass of `uri` at `revision`: tried again at the next pass,
        until MAX_ATTEMPTS passes, when it counts unprocessed under `reason`, once, and
        the lap tries it no more. Past FAILURES_KEPT entries it is untracked
        (`_untracked`)."""
        key = f"{uri}@{revision}"
        if key not in self.failures and len(self.failures) >= FAILURES_KEPT:
            self._untracked(reason)
            return
        tries = self.failures[key] = self.failures.get(key, 0) + 1
        if tries < MAX_ATTEMPTS:
            self.defer(uri, reason)
        elif tries == MAX_ATTEMPTS:
            self.count(reason)

    def has_failed(self, uri: str, revision: int) -> bool:
        """Whether `uri` failed a pass at `revision`."""
        return f"{uri}@{revision}" in self.failures

    def given_up(self, uri: str, revision: int) -> bool:
        """Whether the lap tries `uri` at `revision` no more: it failed MAX_ATTEMPTS
        passes and counts unprocessed."""
        return self.failures.get(f"{uri}@{revision}", 0) >= MAX_ATTEMPTS

    def settled(self, uri: str, revision: int) -> None:
        self.failures.pop(f"{uri}@{revision}", None)

    def forget_moved(self, at: Mapping[str, int]) -> None:
        """Drop the failed passes of each address of `at` at a revision other than its
        own there (0 for a deleted one): a write moved the item since, and derived it."""

        def moot(entry: str) -> bool:
            uri, _, revision = entry.rpartition("@")
            return uri in at and revision != str(at[uri])

        self._forget(moot)

    def forget_unpending(self, pending: Set[str], *, after: str, upto: str | None) -> None:
        """Drop the failed passes of the addresses past `after`, up to `upto` (None: to
        the last), that a read of the records left `pending` there did not find. While
        no lap runs that read alone tries an item again, so nothing reads them before
        the next lap, which starts with none."""

        def moot(entry: str) -> bool:
            uri = entry.rpartition("@")[0]
            return uri > after and (upto is None or uri <= upto) and uri not in pending

        self._forget(moot)

    def _forget(self, moot: Callable[[str], bool]) -> None:
        self.failures = {k: n for k, n in self.failures.items() if not moot(k)}


@dataclass(frozen=True, slots=True)
class Control:
    """A namespace admin's cancel or resume of a source's lap, its own row so the
    lease holder's state writes never lose it. A row written for another source id (an
    earlier source of the name) is none."""

    source_id: str
    action: Literal["cancel", "resume"]
    profile_version: int
    by: str
    at: float

    @classmethod
    def of(cls, detail: Mapping[str, Any], source_id: str) -> Control | None:
        action = detail.get("action")
        if detail.get("source_id") != source_id or action not in ("cancel", "resume"):
            return None
        return cls(
            source_id,
            action,
            _int(detail.get("profile_version")),
            str(detail.get("by") or ""),
            _float(detail.get("at")),
        )

    def stored(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AliasOrgRow:
    """An org's row of the alias catch-up, under namespace '': whether every namespace is
    done, the time of its last repair check, and the namespace the next check reads from
    ('' for the first). It holds no item's address, since a namespace's erasure deletes
    the rows under that namespace and this one is under none: the address the next check
    reads past is on a row under that namespace (`DERIVE_ALIAS_REPAIR_KEY`)."""

    done: bool = False
    checked_at: float = 0.0  # epoch seconds
    repair_from: str = ""

    @classmethod
    def of(cls, detail: Mapping[str, Any]) -> AliasOrgRow:
        return cls(
            detail.get("done") is True,
            _float(detail.get("checked_at")),
            str(detail.get("repair_from") or ""),
        )

    def stored(self) -> dict[str, Any]:
        return asdict(self)

    def repair_due(self, now: float) -> bool:
        """At most once per REPAIR_EVERY_S."""
        return now - self.checked_at >= REPAIR_EVERY_S


class Due(NamedTuple):
    """A source's state with its control row and profile applied, whether it has page
    work, and whether a new lap started (its `total` is the caller's to count)."""

    state: DeriveState
    work: bool
    started: bool


def behind(rec: Record | None, revision: int, wanted: Mapping[str, str]) -> bool:
    """No record, a pending or retracted one, one of another revision, or one not at
    `wanted`'s class digests (`digest_current`)."""
    return (
        rec is None
        or rec.state != "current"
        or rec.revision != revision
        or not digest_current(rec.profile_digest, wanted)
    )


def _copy(state: DeriveState) -> DeriveState:
    return replace(
        state,
        unprocessed=dict(state.unprocessed),
        failures=dict(state.failures),
        retry=list(state.retry),
    )


def _apply(st: DeriveState, control: Control | None) -> None:
    """A control row newer than the last one read, applied once: a cancel of the running
    lap's version, or a resume of a cancelled lap of it (`DeriveState.resume`). One of
    another version is read and ignored."""
    if control is None or control.at <= st.control_at:
        return
    st.control_at = control.at
    if control.profile_version != st.profile_version:
        return
    if control.action == "cancel" and st.lap:
        st.cancelled_phase, st.phase = st.phase, Phase.CANCELLED
    elif control.action == "resume" and st.phase is Phase.CANCELLED:
        st.resume()


def due(
    state: DeriveState,
    control: Control | None,
    version: int,
    wanted: Mapping[str, str],
    now: float,
) -> Due:
    """Start a lap when the profile's version passed the last lap's (a backfill, from
    any phase, a cancelled one included), or, while idle, when `wanted` is not current in
    the last lap's target (a catch-up, a state never written included); then apply the
    control row, so a cancel sent while a lap no worker had started yet stops it. A
    running lap has page work unless it targets a class `wanted` lacks (`_foreign`), and
    so has an idle source with addresses to try again; a cancelled one has none."""
    st = _copy(state)
    started = False
    if version > st.profile_version:
        st.start(Phase.BACKFILL, version, wanted, now)
        started = True
    elif st.phase is Phase.IDLE and not digest_current(st.target_digest, wanted):
        st.start(Phase.CATCH_UP, version, wanted, now)
        started = True
    _apply(st, control)
    work = (st.lap and not _foreign(st, wanted)) or (st.phase is Phase.IDLE and bool(st.retry))
    return Due(st, work, started)


def _foreign(st: DeriveState, wanted: Mapping[str, str]) -> bool:
    """Whether the lap targets a class `wanted` lacks: a later build started it, and
    only that build walks and ends it. This build's walk compares only the classes it
    applies, so it would pass over the items behind on that class alone, and its end
    check would end the lap at a target the later build then reads as current."""
    return not digest_parts(st.target_digest).keys() <= wanted.keys()


def repair_due(state: DeriveState, now: float) -> bool:
    """Whether an idle source with nothing to try again is checked for derives a failed
    wave left pending: at most once per REPAIR_EVERY_S."""
    return (
        state.phase is Phase.IDLE and not state.retry and now - state.checked_at >= REPAIR_EVERY_S
    )


def text_check_due(state: DeriveState, wanted: Mapping[str, str], now: float) -> bool:
    """Whether an idle source with nothing to try again is checked for items a build
    that derives from the stored text derived: once every replica derives from the text
    a read serves (`wanted` holds the `text` part), at most once per REPAIR_EVERY_S after
    a check that ended or failed, and at the next pass after a full page with no item
    behind (`DeriveState.text_checked`)."""
    return (
        TEXT_CLASS in wanted
        and state.phase is Phase.IDLE
        and not state.retry
        and now - state.text_checked_at >= REPAIR_EVERY_S
    )


def text_check_from(state: DeriveState) -> tuple[int, str]:
    """The position, (record version in ns, address), past which the check reads: where
    its last page left it, or, when later, the last lap's start less TEXT_CHECK_MARGIN_S.
    A record from before the lap's start is the lap's to derive. One written during the
    lap is read, as one an earlier build wrote while the gate was closed and the lap
    waited in its end check, past the address that check had read to; the items the lap
    gave up on are passed over (`_Page.unstamped`). A build that derives from the stored
    text and ends a lap of its own targets no `text` part, so the next pass starts a
    catch-up lap (`due`)."""
    lap = max(0, int(state.started_at * _NS) - TEXT_CHECK_MARGIN_S * _NS)
    return max((state.text_checked_to, state.text_checked_uri), (lap, ""))


_WIRE: Final[Mapping[Phase, WireState]] = {
    Phase.IDLE: "current",
    Phase.BACKFILL: "backfill",
    Phase.CATCH_UP: "catch_up",
    Phase.CANCELLED: "cancelled",
}


def wire_state(phase: Phase) -> WireState:
    """The phase as `derivation.state` answers it: `current` while no lap runs."""
    return _WIRE[phase]
