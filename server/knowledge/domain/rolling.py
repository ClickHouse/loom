"""A rolling source's window: how long Loom keeps a copy derived from one of the source's
items, and when each copy is derived again so that none outlives the window
(docs/architecture/source-governance.md#rolling-sources). Pure: no I/O.

Every source of a kind whose terms bound how long a copy may be kept is rolling
(`rolling_kind`, `rolling_of`), with a window of `rolling_days` days. A copy is derived
again (fetched, converted and embedded with no stored vector reused) once it is
`Clock.rederive_age` old; `Clock.expire_age`, a day before the window ends, is the age by
which a copy not derived again is due to go (`Clock.due` answers `purge`), so that a purge
started then is done by the window's end. The clock starts once, when the source begins
rolling (`rolling_since`): a copy derived before that is due at a point of the first
`rederive_age` its address picks (`spread`), so the copies a source already holds are
derived again over that span rather than at once. A change of window applies to every
copy from its own derivation, so a shorter one never makes a copy due or expire later.

A rolling source is mined for decisions only once an admin turns mining on for it
(`mining.switch_of`). Before it mines a copy, the decision mining worker records the
copy's revision and derivation time (`MINED_KEY`, `record_mined`), each decision mined from
the copy carries the earliest end of the windows of the copies it rests on (`Recorded`,
`window_end`), and the governance pass stamps each decision edge citing that revision once
it is due (`decision_due`), so the decision cascade has purged the decision, confirmed or
not, before the copy's window ends.

The governance pass removes every copy, retired copy and older version that reached its
expire age without being derived again (`server/knowledge/app/rolling_sweep.py`); every
store outside its reach that could hold text derived from a copy is named in
`DERIVED_STORES`, with why it needs no step: its class says what this build writes and
its reason why. Such text can still be there, written by an earlier build or derived from
a worker-fed copy while its source's terms bound none, which stays once they bind: a store
with a TTL keeps it to that TTL, and the reasons of the two with none say what removes it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal, NamedTuple

from server.core.datetimes import as_aware_utc, parse_iso_aware
from server.knowledge.domain.assigned_source import copy_source_id, is_copy_address
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.source_fields import TERMS_KEY
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source

# not a setting: a copy removed for privacy is gone within it (the purge worker's pass
# plus the vector purge's bound, `PURGE_DUE_BY`)
PURGE_LEAD: Final = timedelta(hours=24)
# not a setting: the window of every stored source that sets no `rolling_days`
DEFAULT_DAYS: Final = 28
# not a setting: the most days a Drive source's terms keep a copy; a source passes it only
# with a terms attestation
CEILING_DAYS: Final = 30
MIN_DAYS: Final = 2  # not a setting: the window less PURGE_LEAD must be a day or more
MAX_ATTESTED_DAYS: Final = 365  # not a setting: wire contract with a terms attestation
# not a setting: how long past its re-derive age a copy may wait for its turn before its
# source counts as overdue
ALERT_GRACE: Final = timedelta(hours=2)
# not a setting: how long before a copy's expire age the decisions mined from it are
# stamped, so the decision cascade deletes them and their vectors before then: its forced
# sweep (6 h), the purge's bound (22 h) and a governance sweep's interval (1 h), with an
# hour to spare for a stamp put off while a mining turn holds the lease (`STAMP_WAIT`)
DECISION_LEAD: Final = timedelta(hours=30)
# not a setting: the shortest window a mined source may keep, so a decision's stamp falls
# well after its copy was derived (the expire age less DECISION_LEAD is 42 h or more)
MINING_MIN_DAYS: Final = 4
MINED_MAX: Final = 4  # not a setting: the mined revision ranges kept per address
# not a setting: how far past now the decisions of a copy the mining worker mines come due
# at the earliest: the decision cascade's forced sweep (6 h), by which its backfill writes
# an edge the extractor's write left out, and a governance sweep's interval, so the read of
# every edge that the copy's range coming due starts finds that edge
MINING_MARGIN: Final = timedelta(hours=7)
# not a setting: how long a mining turn of a rolling source yields its lease to the
# governance pass that asked for it (`STAMP_WANTED_KEY`): the pass's cadence, within which
# a pass left behind comes back
STAMP_WAIT: Final = timedelta(minutes=15)
# The `source_terms` stamp of a copy derived under a rolling window.
TERMS: Final = "rolling"
# The source's options, in its `kind_options`.
DAYS_KEY: Final = "rolling_days"
REDERIVE_KEY: Final = "rolling_rederive"
ATTESTATION_KEY: Final = "terms_attestation"
# When the source began rolling, in its sync state.
SINCE_KEY: Final = "rolling_since"
# When a turn that lists only changed items last looked for the due copies it left out.
SWEPT_KEY: Final = "rolling_swept_at"
# The addresses whose versions below a re-derived head wait for their purge, a document
# map: address -> [the head's revision, when it was queued].
QUEUE_KEY: Final = "rolling_purge_below"
# The copies derived again since the source began rolling.
REDERIVED_KEY: Final = "rederived_total"
# The media copies handed to transcription again since the source began rolling: each
# job writes its copy later, so `REDERIVED_KEY` does not count it.
REDERIVE_QUEUED_KEY: Final = "rederive_queued"
# The governance pass's keys. When it last swept the source's expired copies; a strict
# source's copies it removed, a document map: file id -> the revision removed, which no
# turn fetches again; the age of the oldest live copy and the copies removed with none
# derived again; whether the decisions mined from the source before its window are
# stamped (also set by the sweep that begins a stamping by revision in the window, under
# the turn lease an older build's sweep takes too: that build reads only this key, and
# stamps none of them), the addresses a later sweep reads alone (those a legal hold left
# unstamped, and those whose decisions another removal marked, which the cascade may keep
# for that cause), and where a stamping that stopped early resumes (the keyset position
# of its edges, [] with none under way); and, for a removed source, that every copy it
# left is gone.
EXPIRY_SWEPT_KEY: Final = "rolling_expiry_at"
EXPIRED_KEY: Final = "rolling_expired"
MAX_AGE_KEY: Final = "max_derived_age_s"
PURGED_KEY: Final = "purged_unrederived"
DECISIONS_DONE_KEY: Final = "rolling_decisions_done"
DECISIONS_HELD_KEY: Final = "rolling_decisions_held"
DECISIONS_AFTER_KEY: Final = "rolling_decisions_after"
REMOVED_DONE_KEY: Final = "rolling_removed_done"
# The copy revisions the mining worker mined, a document map: address -> [[first revision,
# last revision, derived at], ...], oldest first (`record_mined`).
MINED_KEY: Final = "rolling_mined"
# Once every live process keeps no confirmed decision under a provider's terms, when the
# latest stamping that reads every edge citing the source began (ISO UTC; '' none in the
# window), and whether it read them all; while it has not, `DECISIONS_AFTER_KEY` is its
# position and `TERMS_SPENT_KEY` the ranges already due when it began, as `MINED_KEY`
# stores them, which it drops once it read every edge.
TERMS_READ_AT_KEY: Final = "rolling_terms_read_at"
TERMS_SWEPT_KEY: Final = "rolling_terms_swept"
TERMS_SPENT_KEY: Final = "rolling_terms_spent"
# When the governance pass last found a mining turn holding the source's mining lease that
# its decision step takes (ISO UTC; '' none since the step last took it): a turn of the
# source stops before its next document for `STAMP_WAIT` after it.
STAMP_WANTED_KEY: Final = "rolling_stamp_wanted_at"

# Why a store outside the two purge maps (`document_purge.PURGED_TABLES`, the decision
# purge's tables) needs no step to keep text derived from a rolling copy within the window.
NEVER_WRITTEN: Final = "never written from a copy that may be rolling"
NO_COPY_TEXT: Final = "holds no text of a copy"
# Every such store, with its class and the reason (tests/unit/test_rolling_derived_stores.py
# pins the list against the schema and the code that writes each). A class judges a copy
# when its text is written: a worker-fed copy whose source's terms bind none is then no
# rolling copy, and text derived from it stays once they bind, since the rolling leg
# removes only the copies, their versions and the decisions mined from them. A store with
# a TTL keeps such text to it; the two with none say what removes it.
DERIVED_STORES: Final[Mapping[str, tuple[str, str]]] = {
    "loom.llm_response_cache": (
        NEVER_WRITTEN,
        "memory.ask answers; an ask over a rolling passage bypasses the cache. An earlier "
        "build judges a copy by its stamp and kind alone, so a row it cached during a roll "
        "may hold text of an unstamped worker-fed copy under its source's window; the "
        "cache's 7-day TTL removes it, or sooner an erasure of its namespace or user",
    ),
    "loom.learnings_queue": (
        NEVER_WRITTEN,
        "curator draft answers; a question over a rolling copy ends rolling_source. A "
        "draft written from a worker-fed copy while its source's terms bound none keeps the "
        "copy's text once they bind, and an earlier build, which judges a copy by its stamp "
        "and kind alone, may have drafted during a roll from an unstamped worker-fed copy "
        "under its source's window. Under the Postgres memory authority a draft is kept in "
        "Postgres loom.learning_candidates instead. Neither store has a TTL: a review keeps "
        "the text, and only an erasure removes it, or for an accepted draft a redaction of "
        "the fact it became",
    ),
    "loom.session_summaries": (NO_COPY_TEXT, "a session's digest of its own handoff rows"),
    "loom.entity_summaries": (NO_COPY_TEXT, "no code path derives a new summary; re-embed only"),
    "loom.embedding_cache": (
        NO_COPY_TEXT,
        "vectors only, and a worker call has no request org, so it skips the cache",
    ),
    "loom.search_misses": (NO_COPY_TEXT, "the asker and the normalized query"),
    "loom.search_trace_log": (
        NEVER_WRITTEN,
        "the returned keys and their scores; a query Loom composed is stored as not captured "
        "unless its composer read its records as no copy that may be rolling. A row an "
        "earlier build logged keeps such a query to the log's 180-day TTL, and no step but "
        "a namespace's erasure, or a person erasure for the rows whose reader is that "
        "person, removes it sooner",
    ),
    "loom.query_nodes": (
        NEVER_WRITTEN,
        "past queries; a query Loom composed writes no node unless its composer read its "
        "records as no copy that may be rolling. A node of a query composed from a "
        "worker-fed copy while its source's terms bound none (a mined decision's "
        "restatement search) keeps the query once they bind, and a node an earlier build "
        "wrote keeps any composed query. Neither has a TTL, a provider rebuild embeds it "
        "again, and no step but a namespace's erasure removes it",
    ),
    "loom.code_search_trace": (NO_COPY_TEXT, "ids, paths and scores"),
    "loom.knowledge_gaps": (NO_COPY_TEXT, "the questions asked, as samples"),
}

Due = Literal["keep", "rederive", "purge"]


@dataclass(frozen=True, slots=True)
class Rolling:
    """A rolling window of `days` days: each copy is derived again before it ends, unless
    `rederive` is off (strict mode). Of a source a worker feeds (`worker_fed`), only the
    worker's next put of a copy derives it again, so none counts as overdue."""

    days: int
    rederive: bool
    worker_fed: bool = False

    @property
    def expire_age(self) -> timedelta:
        """The age by which a copy not derived again is due to go, so that a purge started
        then is done by the window's end."""
        return timedelta(days=self.days) - PURGE_LEAD

    def rederive_age(self, margin: timedelta) -> timedelta:
        """The age a copy is derived again at: `margin` before the window ends, never below
        half the expire age."""
        return max(timedelta(days=self.days) - margin, self.expire_age / 2)


def attested(options: Mapping[str, Any]) -> bool:
    """Whether a source's `kind_options` hold a terms attestation (`answer_attested`)."""
    from server.knowledge.domain.kinds.base import answer_attested  # kinds imports this module

    return answer_attested(options.get(ATTESTATION_KEY)) is True


def cleared() -> dict[str, Any]:
    """The sync-state keys of a source that is no longer rolling: no clock, no purge queue,
    no count and no record of the governance pass's sweeps, so a window that applies again
    starts afresh and stamps the decisions mined in between."""
    return {
        SINCE_KEY: "",
        SWEPT_KEY: "",
        QUEUE_KEY: {},
        REDERIVED_KEY: 0,
        REDERIVE_QUEUED_KEY: 0,
        EXPIRY_SWEPT_KEY: "",
        EXPIRED_KEY: {},
        MAX_AGE_KEY: 0,
        PURGED_KEY: 0,
        DECISIONS_DONE_KEY: False,
        DECISIONS_HELD_KEY: [],
        DECISIONS_AFTER_KEY: [],
        REMOVED_DONE_KEY: False,
        MINED_KEY: {},
        TERMS_READ_AT_KEY: "",
        TERMS_SWEPT_KEY: False,
        TERMS_SPENT_KEY: {},
        STAMP_WANTED_KEY: "",
    }


def rolling_kind(kind: object) -> bool:
    """Whether the sources of `kind` are rolling: its spec's terms bound how long a copy may
    be kept (a `bounded` `KindSpec.ceiling`, whose rung is `rolling`)."""
    from server.knowledge.domain.kinds import SPECS  # kinds imports this module

    spec = SPECS.get(kind) if isinstance(kind, str) else None
    return spec is not None and spec.ceiling.storage == "bounded"


def rolling_of(src: KnowledgeSource) -> Rolling | None:
    """The window of a source the sync worker writes: every source of a rolling kind
    (`rolling_kind`), with `rolling_days` (default `DEFAULT_DAYS`) and `rolling_rederive`
    (default on) from its `kind_options`. None for another kind, an attested source that
    sets no `rolling_days`, which keeps its copies as any source, and a source a worker
    feeds, whose window its terms in force set (`worker_window`): a caller that decides
    by the window of any source reads it with `source_windows.window`."""
    return None if is_worker_source(src) else window_of(src.kind, src.kind_options)


def worker_window(terms: Terms) -> Rolling | None:
    """The window of a worker-fed source whose terms in force are `terms`: bounded terms,
    whose ceiling is `rolling(bounded_days)`, keep each copy that many days. The worker
    holds the content, so Loom derives no copy again itself: a copy past the window is
    purged and the next put of it is written anew (`rederive` on). A worker sends no
    unchanged item again, so an old copy is no sign of a sweep behind (`worker_fed`). None
    for other terms."""
    if terms.storage != "bounded":
        return None
    return Rolling(terms.bounded_days, True, worker_fed=True)


def rung_of(src: KnowledgeSource) -> Rung | None:
    """A rolling source's mode, `rolling(rolling_days)`: what its contract card shows as
    the admin's choice, and why a choice for one of its data sets is refused. None for a
    source that is not rolling."""
    window = rolling_of(src)
    return Rung("rolling", days=window.days) if window is not None else None


def window_of(kind: str, options: Mapping[str, Any]) -> Rolling | None:
    """`rolling_of` for a source of `kind` with `options` that is no worker's."""
    if not rolling_kind(kind):
        return None
    days = options.get(DAYS_KEY)
    if type(days) is not int:
        if attested(options):
            return None
        days = DEFAULT_DAYS
    return Rolling(days, options.get(REDERIVE_KEY) is not False)


def spread(uri: str, span: timedelta) -> timedelta:
    """A point of `[0, span)` that `uri` picks: the same fraction of every span for an
    address, so a shorter span never moves it later, and even over the span across
    addresses."""
    fraction = int(hashlib.sha256(uri.encode()).hexdigest()[:16], 16)  # of 2**64
    return timedelta(seconds=(int(span.total_seconds()) * fraction) >> 64)


@dataclass(frozen=True, slots=True)
class Clock:
    """A rolling source's clock in one turn: its window, when the source began rolling
    (`since`), how long before the window ends a copy is derived again (`margin`), and the
    turn's time."""

    rolling: Rolling
    since: datetime
    margin: timedelta
    now: datetime

    @property
    def expire_age(self) -> timedelta:
        """The window's `Rolling.expire_age`, at which `due` answers `purge`."""
        return self.rolling.expire_age

    @property
    def rederive_age(self) -> timedelta:
        """The window's `Rolling.rederive_age` at the clock's margin."""
        return self.rolling.rederive_age(self.margin)

    @property
    def settled(self) -> bool:
        """Whether every copy derived before the source began rolling is past its expire
        age: derived again by now, or due to go."""
        return self.now >= self.since + self.expire_age

    def overdue(self, oldest: timedelta) -> bool:
        """Whether a source whose oldest copy within its expire age is `oldest` old is behind
        on deriving its copies again: it derives again, it is `settled`, and that copy is
        `ALERT_GRACE` past its re-derive age, or halfway to its expire age where the margin
        leaves less than twice that, so a copy counts before the sweep removes it at any
        margin. A strict source derives none again, and a worker-fed one's copy waits for
        the worker's next put of it: never."""
        if not self.rolling.rederive or self.rolling.worker_fed or not self.settled:
            return False
        grace = min(ALERT_GRACE, (self.expire_age - self.rederive_age) / 2)
        return oldest >= self.rederive_age + grace

    @property
    def sweep_every(self) -> timedelta:
        """How often a turn that lists only changed items reads every copy for the due
        ones it did not list: four times between a copy's due time and its expire age."""
        return (self.expire_age - self.rederive_age) / 4

    def sweep_due(self, swept_at: datetime | None) -> bool:
        """Whether such a turn reads every copy now, after the last at `swept_at`."""
        return swept_at is None or self.now - swept_at >= self.sweep_every

    def derived(self, derived_at: datetime | None) -> datetime | None:
        """A copy's derivation time; None for a legacy copy (`_own`)."""
        return _own(derived_at, self.since)

    def due_at(self, derived_at: datetime | None, uri: str) -> datetime:
        """When the copy at `uri` derived at `derived_at` is due to be derived again: a
        legacy copy at its point of the first `rederive_age` after `since`."""
        own = self.derived(derived_at)
        return (
            self.since + spread(uri, self.rederive_age) if own is None else own + self.rederive_age
        )

    def due(self, derived_at: datetime | None, uri: str) -> Due:
        """`purge` once the copy is `expire_age` old (a legacy copy counted from `since`),
        `rederive` once it is due (`due_at`) in a window that derives again, else
        `keep`."""
        if self.now - (self.derived(derived_at) or self.since) >= self.expire_age:
            return "purge"
        if self.rolling.rederive and self.now >= self.due_at(derived_at, uri):
            return "rederive"
        return "keep"


def clock(
    detail: Mapping[str, Any], rolling: Rolling, *, margin_h: int, now: datetime
) -> tuple[Clock, dict[str, Any]]:
    """The clock of a source whose sync state is `detail`, and the state keys to write ({}
    when unchanged). The source begins rolling at `now` when the state names no start, and
    keeps the start whatever its window becomes: a copy's due time and expiry count from
    its own derivation, so a shorter window makes the copies past its ages due at once and
    never defers one."""
    now = now.replace(microsecond=0)
    since = parse_iso_aware(detail.get(SINCE_KEY))
    keys: dict[str, Any] = {}
    if since is None:
        since = now
        keys[SINCE_KEY] = now.isoformat()
    return Clock(rolling, since, timedelta(hours=margin_h), now), keys


def expired_map(detail: Mapping[str, Any], window: Rolling) -> dict[str, str]:
    """A strict source's removed revisions as its sync state `detail` holds them
    (`EXPIRED_KEY`: file id -> revision), the well-formed entries only; {} for a window that
    derives again, whose removed copies the next turn fetches as new files."""
    stored = detail.get(EXPIRED_KEY)
    if window.rederive or not isinstance(stored, Mapping):
        return {}
    return {str(k): v for k, v in stored.items() if isinstance(v, str)}


def decision_due(derived_at: datetime, window: Rolling) -> datetime:
    """When the extractor's edges citing a copy derived at `derived_at` are stamped:
    `DECISION_LEAD` before its expire age, so the cascade has deleted the decisions mined
    from it and their vectors before the copy's window ends."""
    return derived_at + window.expire_age - DECISION_LEAD


def _own(derived_at: datetime | None, since: datetime | None) -> datetime | None:
    """A copy's own derivation time; None for a legacy copy, derived before the source
    began rolling at `since` or naming no time."""
    return derived_at if derived_at is not None and (since is None or derived_at >= since) else None


def counted_from(derived_at: datetime | None, since: datetime | None) -> datetime | None:
    """The time a copy's age counts from, as `Clock.due` counts it, which a mined copy's
    range is recorded at: its own derivation time, else `since`; None for a legacy copy of
    a source whose clock has not started."""
    return _own(derived_at, since) or since


class Mined(NamedTuple):
    """One `MINED_KEY` range of an address: the copy revisions from `first` to `last`,
    mined from copies derived no earlier than `derived_at`."""

    first: int
    last: int
    derived_at: datetime


def mined_ranges(stored: object) -> list[Mined]:
    """An address's well-formed `MINED_KEY` entries, oldest first."""
    found: list[Mined] = []
    for entry in stored if isinstance(stored, list) else ():
        if not (isinstance(entry, list) and len(entry) == 3):
            continue
        first, last, at = entry[0], entry[1], parse_iso_aware(entry[2])
        if type(first) is int and type(last) is int and first <= last and at is not None:
            found.append(Mined(first, last, at))
    return sorted(found, key=lambda m: m.first)


def mined_map(detail: Mapping[str, Any], key: str = MINED_KEY) -> dict[str, list[Mined]]:
    """The well-formed ranges of each address that holds any in the sync state `detail`,
    under `key` (`MINED_KEY`, or `TERMS_SPENT_KEY`)."""
    stored = detail.get(key)
    return {
        uri: found
        for uri, raw in (stored.items() if isinstance(stored, Mapping) else ())
        if (found := mined_ranges(raw))
    }


def stored_ranges(ranges: Sequence[Mined]) -> list[list[Any]]:
    """`ranges` as `MINED_KEY` stores them."""
    return [[first, last, at.isoformat()] for first, last, at in ranges]


def record_mined(ranges: Sequence[Mined], revision: int, derived_at: datetime) -> list[Mined]:
    """`ranges` with the copy at `revision`, derived at `derived_at`, added, unless a range
    holds it already. Past `MINED_MAX` the two oldest merge into one from the first
    revision of the older to the last of the newer, at the earlier derivation time, so each
    revision they held comes due no later than its own time."""
    if any(first <= revision <= last for first, last, _at in ranges):
        return list(ranges)
    out = sorted([*ranges, Mined(revision, revision, derived_at)], key=lambda m: m.first)
    while len(out) > MINED_MAX:
        older, newer = out[0], out[1]
        out[:2] = [Mined(older.first, newer.last, min(older.derived_at, newer.derived_at))]
    return out


class Recorded(NamedTuple):
    """A copy the mining worker recorded before mining it (`record_mined`): the revision
    the extractor mines alone, when the decisions mined from it come due (`decision_due`)
    and when its window ends, which each of those decisions carries."""

    revision: int
    due: datetime
    ends: datetime

    @classmethod
    def of(cls, revision: int, derived_at: datetime, window: Rolling) -> Recorded:
        """The copy at `revision` whose age counts from `derived_at` (`counted_from`)."""
        return cls(
            revision, decision_due(derived_at, window), derived_at + timedelta(days=window.days)
        )


def _judged_by(
    ranges: Sequence[Mined], revision: int, written_at: datetime | None, since: datetime | None
) -> Mined | None:
    """The range of an address's `ranges` that an edge citing `revision` there, first
    written at `written_at` (`LineageEdge.first_written_at`, which no state change moves),
    is judged by: the one holding it. Revision 0 is the decision cascade's backfill's, on
    an edge the extractor's write left out: written once mining was last turned on for the
    source (`since`), its decision was mined from a recorded copy no older than the range
    derived earliest; written before, with mining off or at no known time, it may rest on
    a copy no range records, whatever state it moved to since. None when there is none."""
    if revision:
        return next((m for m in ranges if m.first <= revision <= m.last), None)
    written = as_aware_utc(written_at)
    if written is None or since is None or written < since:
        return None
    return min(ranges, key=lambda m: m.derived_at, default=None)


def stamp_at(
    ranges: Sequence[Mined],
    revision: int,
    window: Rolling,
    now: datetime,
    *,
    written_at: datetime | None,
    since: datetime | None,
) -> datetime:
    """When an edge citing the copy at `revision`, first written at `written_at`, is
    stamped: `decision_due` of the range it is judged by (`_judged_by`, mining last turned
    on at `since`), else `now`: an edge mined before mining was turned on, or whose range
    was dropped once due."""
    held = _judged_by(ranges, revision, written_at, since)
    return now if held is None else decision_due(held.derived_at, window)


def window_end(
    ranges: Sequence[Mined],
    revision: int,
    window: Rolling,
    *,
    written_at: datetime | None,
    since: datetime | None,
) -> datetime | None:
    """The end of the window of the copy at `revision`, from the range an edge citing it,
    first written at `written_at`, is judged by (`_judged_by`, mining last turned on at
    `since`), as the decisions mined from it carry it (`Recorded.ends`); None with no such
    range, for an edge `stamp_at` stamps at once."""
    held = _judged_by(ranges, revision, written_at, since)
    return None if held is None else held.derived_at + timedelta(days=window.days)


def marked(metadata: Mapping[str, Any]) -> bool:
    """Whether a copy's metadata marks it as a rolling source's: stamped `source_terms:
    rolling`, or of a rolling kind (`rolling_kind`), since one derived before the stamp
    existed carries none. The ask, the curator and the restatement check of a mined
    decision count such a copy as rolling with no source read."""
    return metadata.get(TERMS_KEY) == TERMS or rolling_kind(metadata.get("source_kind"))


def unresolved_at(uri: str, metadata: Mapping[str, Any]) -> bool:
    """Whether the document at `uri` is a copy at an assigned source's addresses
    (`is_copy_address`) that `marked` does not mark: a worker-fed source rolls by its
    terms in force, not by its kind, and its copy written before those terms bound its
    copies, or by an earlier build, carries no stamp, so only its source's window says
    whether it is rolling (`document_rolling`)."""
    return is_copy_address(uri) and not marked(metadata)


def may_be_rolling_at(uri: str, metadata: Mapping[str, Any]) -> bool:
    """Whether the document at `uri` may be a copy of a rolling source: one `marked`
    marks, or one at an assigned source's addresses, which its source's window decides
    (`unresolved_at`)."""
    return marked(metadata) or is_copy_address(uri)


def document_rolling(
    uri: str, metadata: Mapping[str, Any], src: KnowledgeSource | None, window: Rolling | None
) -> Rolling | None:
    """The window the document at `uri` is under, from its metadata and `src`, the source
    the caller read for it (None when it found none), whose own window is `window`
    (`source_windows.window`). A copy that `src` wrote is under `window`, stamped or not:
    the terms in force of the source that wrote it decide, for a suite pin, `loom
    decisions extract` and the decision mining worker, which hand a stamped copy here,
    while the ask and the curator hand only a copy `marked` does not mark. `src` wrote a
    copy at an assigned source's addresses when it is the source the address names, and
    any other copy `marked` marks when it holds the copy's kind. A copy that may be
    rolling (`may_be_rolling_at`) whose writer the caller did not find, a removed source
    included, is under the default window, fail closed; any other document is under
    none."""
    if is_copy_address(uri):
        wrote = src is not None and src.source_id == copy_source_id(uri)
    else:
        wrote = src is not None and marked(metadata) and src.kind == metadata.get("source_kind")
    if wrote:
        return window
    return Rolling(DEFAULT_DAYS, True) if may_be_rolling_at(uri, metadata) else None


__all__ = [
    "ALERT_GRACE",
    "ATTESTATION_KEY",
    "CEILING_DAYS",
    "DAYS_KEY",
    "DECISION_LEAD",
    "DECISIONS_AFTER_KEY",
    "DECISIONS_DONE_KEY",
    "DECISIONS_HELD_KEY",
    "DEFAULT_DAYS",
    "DERIVED_STORES",
    "EXPIRED_KEY",
    "EXPIRY_SWEPT_KEY",
    "MAX_AGE_KEY",
    "MAX_ATTESTED_DAYS",
    "MINED_KEY",
    "MINED_MAX",
    "MINING_MARGIN",
    "MINING_MIN_DAYS",
    "MIN_DAYS",
    "NEVER_WRITTEN",
    "NO_COPY_TEXT",
    "PURGED_KEY",
    "PURGE_LEAD",
    "QUEUE_KEY",
    "REDERIVED_KEY",
    "REDERIVE_KEY",
    "REDERIVE_QUEUED_KEY",
    "REMOVED_DONE_KEY",
    "SINCE_KEY",
    "STAMP_WAIT",
    "STAMP_WANTED_KEY",
    "SWEPT_KEY",
    "TERMS",
    "TERMS_READ_AT_KEY",
    "TERMS_SPENT_KEY",
    "TERMS_SWEPT_KEY",
    "Clock",
    "Due",
    "Mined",
    "Recorded",
    "Rolling",
    "attested",
    "cleared",
    "clock",
    "counted_from",
    "decision_due",
    "document_rolling",
    "expired_map",
    "marked",
    "may_be_rolling_at",
    "mined_map",
    "mined_ranges",
    "record_mined",
    "rolling_kind",
    "rolling_of",
    "rung_of",
    "spread",
    "stamp_at",
    "stored_ranges",
    "unresolved_at",
    "window_end",
    "window_of",
    "worker_window",
]
