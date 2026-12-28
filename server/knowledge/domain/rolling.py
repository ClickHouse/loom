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

The governance pass removes every copy, retired copy and older version that reached its
expire age without being derived again (`server/knowledge/app/rolling_sweep.py`); every
store outside its reach that could hold text derived from a copy is named in
`DERIVED_STORES`, with why it needs no step: its class says what this build writes and
its reason why. Where an earlier build wrote text of such a copy there, the reason also
says what those rows keep and what removes them.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain.modes import Rung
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
# stamped, the addresses a legal hold left unstamped, and where a stamping that stopped
# early resumes (the keyset position of its edges, [] with none under way); and, for a
# removed source, that every copy it left is gone.
EXPIRY_SWEPT_KEY: Final = "rolling_expiry_at"
EXPIRED_KEY: Final = "rolling_expired"
MAX_AGE_KEY: Final = "max_derived_age_s"
PURGED_KEY: Final = "purged_unrederived"
DECISIONS_DONE_KEY: Final = "rolling_decisions_done"
DECISIONS_HELD_KEY: Final = "rolling_decisions_held"
DECISIONS_AFTER_KEY: Final = "rolling_decisions_after"
REMOVED_DONE_KEY: Final = "rolling_removed_done"

# Why a store outside the two purge maps (`document_purge.PURGED_TABLES`, the decision
# purge's tables) needs no step to keep text derived from a rolling copy within the window.
NEVER_WRITTEN: Final = "never written from a copy that may be rolling"
NO_COPY_TEXT: Final = "holds no text of a copy"
# Every such store, with its class and the reason (tests/unit/test_rolling_derived_stores.py
# pins the list against the schema and the code that writes each).
DERIVED_STORES: Final[Mapping[str, tuple[str, str]]] = {
    "loom.llm_response_cache": (
        NEVER_WRITTEN,
        "memory.ask answers; an ask over a rolling passage bypasses the cache",
    ),
    "loom.learnings_queue": (
        NEVER_WRITTEN,
        "curator draft answers; a question over a rolling copy ends rolling_source",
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
        "records as no copy that may be rolling. A node an earlier build wrote keeps such a "
        "query with no TTL, and a provider rebuild embeds it again; no step but a namespace's "
        "erasure removes it",
    ),
    "loom.code_search_trace": (NO_COPY_TEXT, "ids, paths and scores"),
    "loom.knowledge_gaps": (NO_COPY_TEXT, "the questions asked, as samples"),
}

Due = Literal["keep", "rederive", "purge"]


@dataclass(frozen=True, slots=True)
class Rolling:
    """A rolling window of `days` days: each copy is derived again before it ends, unless
    `rederive` is off (strict mode)."""

    days: int
    rederive: bool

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
    (default on) from its `kind_options`. None for another kind, a source assigned to a
    worker subject, and an attested source that sets no `rolling_days`, which keeps its
    copies as any source."""
    return None if is_worker_source(src) else window_of(src.kind, src.kind_options)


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
        margin. A strict source derives none again: never."""
        grace = min(ALERT_GRACE, (self.expire_age - self.rederive_age) / 2)
        return self.rolling.rederive and self.settled and oldest >= self.rederive_age + grace

    @property
    def sweep_every(self) -> timedelta:
        """How often a turn that lists only changed items reads every copy for the due
        ones it did not list: four times between a copy's due time and its expire age."""
        return (self.expire_age - self.rederive_age) / 4

    def sweep_due(self, swept_at: datetime | None) -> bool:
        """Whether such a turn reads every copy now, after the last at `swept_at`."""
        return swept_at is None or self.now - swept_at >= self.sweep_every

    def derived(self, derived_at: datetime | None) -> datetime | None:
        """A copy's derivation time; None for a legacy copy, derived before the source
        began rolling (`since`) or naming no time."""
        return derived_at if derived_at is not None and derived_at >= self.since else None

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


def may_be_rolling(metadata: Mapping[str, Any]) -> bool:
    """Whether a document may be a copy of a rolling source: one stamped `source_terms:
    rolling`, or any copy of a rolling kind (`rolling_kind`), since one derived before the
    stamp existed carries none. A reader that keeps text derived from a document past its
    request treats such a copy as rolling and keeps none of it."""
    return metadata.get(TERMS_KEY) == TERMS or rolling_kind(metadata.get("source_kind"))


def document_rolling(metadata: Mapping[str, Any], src: KnowledgeSource | None) -> Rolling | None:
    """The window a document's copy is under, from its metadata and `src`, the source its
    `source_name` names (None when none is registered): a stamped copy is rolling, under
    its source's window or else the default; an unstamped copy of a rolling kind is under
    its source's window, and the default when its source is gone or is now of another
    kind; any other is under none."""
    if not may_be_rolling(metadata):
        return None
    if src is not None and src.kind != metadata.get("source_kind"):
        src = None  # a source added again under the name: not the one that wrote the copy
    window = rolling_of(src) if src is not None else None
    if metadata.get(TERMS_KEY) == TERMS or src is None:
        return window or Rolling(DEFAULT_DAYS, True)
    return window


__all__ = [
    "ALERT_GRACE",
    "ATTESTATION_KEY",
    "CEILING_DAYS",
    "DAYS_KEY",
    "DECISIONS_AFTER_KEY",
    "DECISIONS_DONE_KEY",
    "DECISIONS_HELD_KEY",
    "DEFAULT_DAYS",
    "DERIVED_STORES",
    "EXPIRED_KEY",
    "EXPIRY_SWEPT_KEY",
    "MAX_AGE_KEY",
    "MAX_ATTESTED_DAYS",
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
    "SWEPT_KEY",
    "TERMS",
    "Clock",
    "Due",
    "Rolling",
    "attested",
    "cleared",
    "clock",
    "document_rolling",
    "expired_map",
    "may_be_rolling",
    "rolling_kind",
    "rolling_of",
    "rung_of",
    "spread",
    "window_of",
]
