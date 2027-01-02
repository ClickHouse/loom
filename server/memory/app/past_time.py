"""A read of memory at a past record time or about a world time.

`read_keys` answers a set of keys of one namespace from their version history
(`server.memory.store.past_time`) with the rule every read of the past applies
(`server.memory.domain.past_time.decide`), and states what the answer covers. Four checks
keep content that is gone from coming back: the head check (`head_verdict`: a key with no
head, an erasure stamped on the head in place, a retention window that has passed, a
`high` key past its expiry) with the window's test of each version (`aged_out`), the
erasure fence (an erasure still running, or just finished), the refusal probe (a text its
writer deleted) and the label check (a key that is `high` in any version is `high` in
every one). `memory.history` applies the same checks to the versions it lists
(`history_guard`). The versions are read with their label columns, those the request may
not read too, and the request's label scope judges the version that decides: one it
leaves out hides the key, and no version below it answers instead. Each name a key is
held under, the target and each readable shadow, is judged apart over its own versions,
bounds and head, and a read by key picks across the names as the live read picks a head
(`judge_names`), so a row the request cannot read under one name changes no answer under
another. The statements leave out another person's kept version
(`label_scope.unkept_and`), so it decides nothing among a name's versions. One that is
the newest version under its name is that name's stored head, and the name's head is
taken from its history instead (`store.bounds_and_heads`), the version it would hold had
the kept version never been written; under the Postgres authority a newer revision of its
row key that the history lacks stands in its place where there is one. `read_scope`
answers one page of a namespace's keys the same way: one statement names the page's keys
in key order, and the keys are then read as `read_keys` reads them, under the
caller-shaped row limit, so a scope too large to read is refused before it is read. A key
those checks drop takes no place on a page: the page is the one a scope that never held
the key answers with.

With ClickHouse alone, a read that serves a key under the identity asked sends three
statements: the versions, the bounds with the heads and the namespace's directory row,
and the erasure ledger with the sizes of the refusal probe; and a fourth, the probe's
digest match, when the refusal scope of a key's user holds a deletion. Keys under any
number of users send the same statements: one leg reads the sizes of every user's
refusal scope, and one digest match serves them all, while the users' ids fit one
bound parameter; ids past it are read and matched a batch at a time.
The digest match is one statement while its candidates fit one bound parameter
(`server.core.ch_params.chunks`: 64 KiB, about 780 candidates). Which lengths and
anchors of the refusal scope make candidates, and when an anchor lookup or a passage
lookup follows, is the probe's own rule (`server.memory.store.refusals`): a long served
text in a scope that holds deletions may send more statements. Under the Postgres memory
authority the heads and the refusal probe are the authority's own statements: the
authority's heads are read after the bounds statement, and the ledger is read alone; the
probe reads the sizes of every served key's scopes in one statement and matches them in
Postgres on one connection, one more statement per 2,000 pairs of user and fingerprint
when a scope holds a deletion. A request that reads a set of the shadow sends one more
Postgres statement for each 512 keys before the bounds, which reads the shadow's heads
under a kept set it does not read with the revisions the history lacks, and one after
the authority's heads, which reads the shadow's head versions: the bounds statement
takes each such kept row key's head from the history, and a kept head the last read
finds at another version gives none (`store.bounds_and_heads`). Under that authority a
read by key, a list's page, a search's page and a read of named versions first read what
its journal holds of their keys, one more Postgres statement (`store.journal_held`; a read
by key that widens to other identities reads their keys in a second), and their versions
and bounds leave out each version the authority lost, as `memory.history` does.

`scope_coverage` states what such a read of a namespace would cover, at one instant or
at the two ends of a period, from the same inputs and with no key, value or row read.

A read of the past writes nothing: no touch, no recall count, no usage event.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from itertools import islice
from typing import Any, Literal

from server.core import audit_label, label_scope, pg
from server.core.ch import caller_shaped, get_client, sequential_reads, uncounted_in_request
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import (
    BackendUnavailableError,
    PastTimeUnsupportedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.naming import named
from server.core.past_time import (
    KIND_LEVELS,
    Gap,
    GapReason,
    Instants,
    Kind,
    KindCoverage,
    ValidBasis,
    bound_time,
    build_coverage,
    kind_coverage,
    resolve_instants,
)
from server.core.read_envelope import Coverage
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
from server.memory.app import per_item_marks
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.past_time import (
    CHANGE_KINDS,
    Decision,
    LadderVersion,
    Verdict,
    counts_from,
    decide,
    key_delete,
    overtaken,
    takes_over,
)
from server.memory.domain.temporal_sql import LIVE_STATUSES, SERVED_STATUSES
from server.memory.store import past_time as store
from server.memory.store import refusals as refusal_store
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import (
    ByName,
    Head,
    Holdings,
    KeyBounds,
    KeyId,
    Registration,
    VersionId,
)
from server.memory.store.refusals import ReadProbe
from server.memory.store.rows import MemoryRow, read_memory_value, version_time
from server.settings import settings

Since = Literal["current", "changed", "deleted"]
# The tag a consolidation leaves on the row it writes from several users' rows.
_CONSOLIDATED = "consolidated"
_BASES = ("stated", "anchor", "first_write")
# The user and session a shared copy lies under: none.
_SHARED_IDENTITY = ("-", "-")
# Why a read by key and a list name shared copies at level `none`.
_NO_SHARED_COPY = "this op reads no shared copy"
# Why a search names at level `none` a kind it returns only with no time field,
# whatever a read of the kind itself answers at.
_NOT_SEARCHED = "this search does not read this kind at a past time"


def instants_of(
    op: str,
    *,
    known_as_of: datetime | None,
    as_of: datetime | None,
    as_of_basis: str | None = None,
    version: int | None = None,
    stated_dates_only: bool = False,
    todays: dict[str, Any] | None = None,
) -> Instants | None:
    """The instants a read is asked at, or None for a read with no time field.
    `as_of_basis` is sent by an op that has the field: `knowledge_time` makes `as_of`
    the record time. `todays` names the arguments only today's state answers and their
    values: any that is set beside a time field is refused, and so is
    `stated_dates_only` without one."""
    instants = resolve_instants(
        known_as_of=known_as_of,
        as_of=as_of,
        as_of_basis=as_of_basis,
        version=version,
        now=utc_now(),
    )
    if instants is None:
        if stated_dates_only:
            raise ValidationError(
                "stated_dates_only applies to a read at another time; send it with "
                "known_as_of or as_of, or leave it out"
            )
        return None
    set_today = sorted(name for name, value in (todays or {}).items() if value)
    if set_today:
        raise PastTimeUnsupportedError(
            f"{op} cannot combine a time field with {', '.join(set_today)}: "
            f"{'it reads' if len(set_today) == 1 else 'they read'} today's state. "
            "Send the time field without it, or read today's state without the time field."
        )
    return instants


@dataclass(frozen=True, slots=True)
class Window:
    """The retention window in force on a namespace's memory."""

    days: int
    # The namespace was registered longer ago than the window: keys may have left.
    may_have_removed: bool


@dataclass(frozen=True, slots=True)
class Fence:
    """What the erasures unfinished at the read's start, or finished since, may reach."""

    # A namespace or list erasure that may cover the namespace: every row is dropped.
    whole: bool = False
    # The users a user erasure names: their versions are dropped, and every version a
    # consolidation wrote.
    users: frozenset[str] = frozenset()
    # A speaker erasure whose decision reach covers the namespace: the extractor's
    # versions and typed records are dropped (the decisions it purges), every other
    # version is served.
    extractor: bool = False

    def drops_writer(self, agent: str, user_id: str, session_id: str) -> bool:
        """Whether the fence drops everything this writer wrote, its memory keys and its
        typed records alike: any writer's when the fence covers the namespace, a fenced
        user's, and the decision extractor's (`EXTRACTOR_WRITER`) when a speaker erasure
        is unfinished. `record_query._unfenced` is the same rule in SQL."""
        return (
            self.whole
            or user_id.lower() in self.users
            or (self.extractor and (agent, user_id, session_id) == EXTRACTOR_WRITER)
        )

    def drops(
        self, rows: Sequence[MemoryRow | HistoryVersion], key: KeyId, *, consolidated: bool = False
    ) -> bool:
        """Whether the key of `rows` is dropped. `consolidated` says a version of the key
        the caller does not hold in `rows` was written by a consolidation
        (`store.Head.consolidated`)."""
        if self.drops_writer(key[0], key[1], key[2]):
            return True
        return bool(self.users) and (
            consolidated
            or any(r.user_id.lower() in self.users or _CONSOLIDATED in r.tags for r in rows)
        )

    def drops_read(
        self,
        rows: Sequence[MemoryRow],
        key: KeyId,
        admitted: Callable[[MemoryRow], bool],
        *,
        consolidated: bool = False,
    ) -> bool:
        """`drops` over the versions a read at a bound returned (`store.versions_at`) that a
        check of the key as a whole judges (`_judged_whole`), with `admitted` the
        request's test of a version."""
        if not self.users:
            return self.drops_writer(key[0], key[1], key[2])
        return self.drops(_judged_whole(rows, admitted), key, consolidated=consolidated)


@dataclass(frozen=True, slots=True)
class KeyAnswer:
    """What one key answers at the instants asked."""

    decision: Decision[MemoryRow]
    # The item fields of the version that decided; None when none is served.
    recorded_at: datetime | None = None
    superseded_at: datetime | None = None
    since: Since | None = None
    # The key is `high` in some version.
    high: bool = False
    # The text matches a deletion and is not served.
    refused: bool = False
    # The head check or the fence hid the key: it answers as one that never existed.
    dropped: bool = False
    gaps: frozenset[str] = frozenset()
    # For a key no version decided (a head check's `not_retained` or `pending`, a delete),
    # its newest version read: the row a list that leaves rows out judges the key by.
    newest: MemoryRow | None = None
    # A delete under the served version's own name lies above it: the version is history
    # that delete kept, which the refusal probe reads with the erasure-only scope.
    retained: bool = False

    @property
    def verdict(self) -> Verdict:
        return self.decision.verdict

    @property
    def row(self) -> MemoryRow | None:
        return self.decision.row

    @property
    def found(self) -> bool:
        return self.verdict in ("value", "redacted") and self.row is not None

    @property
    def serves_value(self) -> bool:
        return self.verdict == "value" and self.row is not None and not self.refused

    @property
    def sensitivity(self) -> str:
        """The label the answer carries: `high` for a key that is `high` in any version,
        the stricter of the label then and now; else the version's own."""
        if self.high:
            return "high"
        return "" if self.row is None else self.row.sensitivity


@dataclass(frozen=True, slots=True)
class PastRead:
    # By the `memory_key` asked.
    answers: dict[str, KeyAnswer]
    coverage: Coverage


@dataclass(slots=True)
class _Tally:
    # How many answers each gap applies to.
    gaps: dict[str, int] = field(default_factory=dict)
    basis: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_BASES, 0))
    undated: int = 0


def _passed(at: datetime | None, days: int, now: datetime) -> bool:
    return at is not None and as_aware_utc(at) + timedelta(days=days) <= now


def aged_out(created_at: datetime | None, window: Window | None, now: datetime) -> bool:
    """Whether the retention window in force has removed a version first written at
    `created_at`: `created_at` plus the window has passed. Every version of one life of
    a key carries the same `created_at`, so a life leaves whole. A read by key and
    `memory.history` apply this one test to each version."""
    return window is not None and _passed(created_at, window.days, now)


def window_due(head: Head, window: Window | None, now: datetime) -> bool:
    """Whether the retention window in force removes the key: its head is due by the
    retention TTL of the head (`coalesce(expires_at, created_at + N days)`: the head's
    own expiry when it has one, else the window), or the versions of its current life
    are (`aged_out`). The earlier of the two decides, so a key that is due answers
    `not_retained` until a merge removes its head, and as a key with no head after it.
    Every read of memory at another time applies this one test."""
    if window is None:
        return False
    life_over = aged_out(head.created_at, window, now)
    if head.expires_at is not None:
        return life_over or _passed(head.expires_at, 0, now)
    return life_over


def head_verdict(
    head: Head | None, bounds: KeyBounds | None, window: Window | None, now: datetime
) -> Literal["serve", "drop", "not_retained", "pending"]:
    """Whether a key's history may be served, from its head. A read by key and
    `memory.history` both ask it. The tests run in this order, and the first that holds
    decides:

    1. No head (purged, or removed by a retention TTL): no history is served.
    2. A window that has passed: `not_retained`, so a head its writer keeps with a later
       expiry never answers `pending`.
    3. A head deleted where the history holds no delete at that version: an erasure
       stamped it in place, and the key is dropped. A history that is behind, or holds
       no row of the key, holds no such delete, so a stamped head never answers
       `pending`; a writer's own delete whose history row has not landed is dropped
       until it lands.
    4. A head above the history's newest row, or no history: the history is behind.
    5. A key that is `high` in any version, whose head is past its own expiry, with no
       window in force (under one, test 2 has answered): the expiry is the key's
       retention, and the key is dropped."""
    if head is None:
        return "drop"
    if window_due(head, window, now):
        return "not_retained"
    if head.tombstoned_at is not None and (bounds is None or bounds.last_delete != head.version):
        return "drop"
    if bounds is None or head.version > bounds.newest:
        return "pending"
    if bounds.high and _passed(head.expires_at, 0, now):
        return "drop"
    return "serve"


def _since(row: MemoryRow, bounds: KeyBounds) -> Since:
    """`deleted` when a delete of the key lies above the version; `current` when none
    does and the key's newest version has its content and status (a touch, a
    verification or an entity re-emit is not a change); `changed` otherwise."""
    if bounds.last_delete is not None and bounds.last_delete > row.version:
        return "deleted"
    same = bounds.newest_sha256 == str(row.content_sha256) and bounds.newest_status == row.status
    return "current" if same else "changed"


def _superseded_at(row: MemoryRow, rows: Sequence[MemoryRow], bounds: KeyBounds) -> datetime | None:
    """When the name's version moves off `row`: the first time a version of the name above
    it counts from (`counts_from`), of those read and the first above the bound
    (`KeyBounds.next_above`). A judged retirement counts from when it took effect, after
    its stamp, so a version stamped above it may count first."""
    above = [counts_from(r) for r in rows if r.version > row.version]
    if bounds.next_above is not None:
        above.append(bounds.next_above)
    return version_time(min(above)) if above else None


@dataclass(frozen=True, slots=True)
class ReadRule:
    """How the calling op's read with no time field judges a head, which the rule
    applies at the record bound."""

    # The statuses it serves on a question about the record alone, and about a world
    # time; None for every status.
    record_served: tuple[str, ...] | None
    world_served: tuple[str, ...] | None
    # It hides a head past its `expires_at`.
    expiry_applies: bool
    # It hides a head past its `valid_to`.
    ends_apply: bool = False


# A read by key: any status of the head then, a live one about a world time.
KEY_RULE = ReadRule(None, LIVE_STATUSES, expiry_applies=True)


def _never(instants: Instants, *gaps: str) -> KeyAnswer:
    """What a key that never existed answers at `instants`: nothing held, or still
    pending."""
    never: Decision[MemoryRow] = decide(
        [],
        instants.record_ns,
        instants.world,
        served=None,
        ends_apply=False,
        settled=instants.settled,
    )
    return KeyAnswer(never, dropped=True, gaps=frozenset(gaps))


def _admits(label: LabelScope, row: MemoryRow) -> bool:
    """Whether `label`, the request's label scope of the namespace, admits `row`, a version
    read from the history by the names alone."""
    return label_scope.admits(row, label, table="loom.memory_versions")


def _judged_whole(
    rows: Sequence[MemoryRow], admitted: Callable[[MemoryRow], bool]
) -> list[MemoryRow]:
    """Of the versions a read at a bound returned (`store.versions_at`), those a check of
    the key as a whole judges (the erasure fence, a search's test for a consolidation's
    version): each `admitted`, the request's test of a version, lets in, and of the others
    those among the `store.VERSIONS_PER_KEY` newest at the bound under their name. The
    read returns more of the others only where the versions the request may read reach
    further down the name, and what such a check answers does not turn on that."""
    above: dict[str, int] = {}
    judged = []
    for r in sorted(rows, key=lambda r: r.version, reverse=True):
        if above.get(r.namespace, 0) < store.VERSIONS_PER_KEY or admitted(r):
            judged.append(r)
        above[r.namespace] = above.get(r.namespace, 0) + 1
    return judged


def judge(
    key: KeyId,
    rows: Sequence[MemoryRow],
    bounds: KeyBounds | None,
    head: Head | None,
    instants: Instants,
    *,
    window: Window | None,
    fence: Fence,
    label: LabelScope,
    stated_dates_only: bool,
    now: datetime,
    rule: ReadRule = KEY_RULE,
    admitted: Callable[[MemoryRow], bool] | None = None,
) -> KeyAnswer:
    """What one key answers: the head check, the fence and the label check, then the
    rule over the versions read. A read by key and a list both ask it, each with the
    `rule` of its own read. `rows` hold the versions the request may not read too, but
    for another person's kept versions, which the statements leave out
    (`label_scope.unkept_and`), and `label`, the request's label scope of the namespace,
    judges the version that decides, one withheld for its unstated start too: one it
    leaves out answers as a key that never existed. A delete decides as the delete it
    is, which serves no version, so a hidden version never gives its place to the
    version below it. The fields of the answer, the version a list judges a key the rule
    served nothing of by (`newest`), and whether the versions read may leave out one below
    them (`cut`) are read from the versions `label` admits alone, but a name's list also
    counts as full when its rows reach `store.LIST_ROWS_MAX`, whatever their labels.
    `admitted` is `label`'s test of a row when the caller holds one that remembers its
    answers."""
    admitted = admitted or partial(_admits, label)
    readable = [r for r in rows if admitted(r)]
    newest = max(readable, key=lambda r: r.version, default=None)

    def absent(*gaps: str, verdict: Verdict | None = None) -> KeyAnswer:
        if verdict is None:
            return _never(instants, *gaps)
        return KeyAnswer(Decision[MemoryRow](verdict), gaps=frozenset(gaps), newest=newest)

    if bounds is None and head is None:
        return absent()
    if fence.drops_read(rows, key, admitted, consolidated=head is not None and head.consolidated):
        return absent()
    state = head_verdict(head, bounds, window, now)
    if state == "drop":
        return absent()
    if state == "not_retained":
        return absent("retention_window", verdict="not_retained")
    if state == "pending" or bounds is None or head is None:
        return absent("pending", verdict="pending")
    # A full page may leave versions below it unread: the answer can be cut. The page
    # counts the versions the request may read (`store.versions_at`), so a hidden one
    # neither fills it nor marks it cut, until the name's rows reach the most a read
    # returns (`store.LIST_ROWS_MAX`): those hold its newest `VERSIONS_PER_KEY` rows, so
    # a page cut there holds no version that decides among them, and neither would a
    # read of the newest `VERSIONS_PER_KEY` rows whatever their labels, but where a
    # readable correction below those rows moves the start of one among them, which
    # that read does not see (`domain.past_time.decide`).
    truncated = len(readable) >= store.VERSIONS_PER_KEY or len(rows) >= store.LIST_ROWS_MAX
    # A version of an earlier life of the key that the window has removed. Within a
    # life `created_at` does not rise as the version falls, so when the window has
    # removed the lowest version read it has removed every unread one below it, and
    # the page is not cut. A page cut at its readable versions ends at the lowest of
    # them. A restored snapshot can carry an older `created_at` at a newer version; the
    # answer there is still `not_retained`, which serves nothing.
    if truncated and aged_out(min(rows, key=lambda r: r.version).created_at, window, now):
        truncated = False
    rows = [r for r in rows if not aged_out(r.created_at, window, now)]
    readable = [r for r in readable if not aged_out(r.created_at, window, now)]
    decision = decide(
        rows,
        instants.record_ns,
        instants.world,
        served=rule.record_served if instants.world is None else rule.world_served,
        ends_apply=rule.ends_apply,
        expiry_applies=rule.expiry_applies,
        stated_dates_only=stated_dates_only,
        anonymized_through=bounds.anonymized_through,
        first_write=bounds.first_write,
        settled=instants.settled,
        exact_version=instants.version,
        truncated=truncated,
        readable=admitted,
    )
    gaps = {"cut"} if decision.cut else set()
    row = decision.row
    decider = row if row is not None else decision.withheld
    if decider is not None and not admitted(decider):
        return absent()
    if row is None:
        return KeyAnswer(decision, high=bounds.high, gaps=frozenset(gaps), newest=newest)
    return KeyAnswer(
        decision,
        recorded_at=version_time(row.version),
        superseded_at=_superseded_at(row, readable, bounds),
        since=_since(row, bounds),
        high=bounds.high,
        gaps=frozenset(gaps),
        retained=bounds.last_delete is not None and bounds.last_delete > row.version,
    )


def judge_names(
    key: KeyId,
    rows: Sequence[MemoryRow],
    bounds: Mapping[str, KeyBounds],
    heads: Mapping[str, Head],
    instants: Instants,
    *,
    window: Window | None,
    fence: Fence,
    label: LabelScope,
    stated_dates_only: bool,
    now: datetime,
    rule: ReadRule = KEY_RULE,
    admitted: Callable[[MemoryRow], bool] | None = None,
) -> KeyAnswer:
    """What one key answers under the names the request reads it under (`ByName`): each
    name, the target and each readable shadow, is judged apart (`judge`) over its own
    versions and head, as the live read resolves a head under each name, and the answer
    is the one a read by key serves (`_picked`), or a name's cut where which one that is
    turns on versions below its page (`_cut_below`). A key is one row across its names:
    `bounds` carry the facts of the key's whole history across the names whose head the
    request may read (`key_wide`, which `bounds_and_heads` applies), `high` and the
    expiry's anonymize, and the answer's `since` is dated against the head a read by key
    serves today (`served_head`), and its `superseded_at` against every name whose head
    the check serves (`_dated`). Where the head check does not serve the name of the
    head served today, its answer stands for the key: `pending` or `not_retained`, as
    the version that name held at the bound is not known, or one that never existed, as
    for a key held under one name whose head the check drops. Where it serves that name
    but another name's head is above that name's history (`pending`) and that head's
    life began by the bound (`_began_by`), the answer adds `pending`, whichever version
    it serves: the row the history lacks may be the one a read at the bound served. A
    version the request may not read hides the key under its own name alone, and a name
    whose head it may not read contributes nothing. The erasure fence judges the key
    over its versions under every name (`Fence.drops_read`)."""
    admitted = admitted or partial(_admits, label)
    if fence.drops_read(rows, key, admitted):
        return _never(instants)
    names = sorted({*bounds, *heads, *(r.namespace for r in rows)})
    answers = {
        name: judge(
            key,
            [r for r in rows if r.namespace == name],
            bounds.get(name),
            heads.get(name),
            instants,
            window=window,
            fence=fence,
            label=label,
            stated_dates_only=stated_dates_only,
            now=now,
            rule=rule,
            admitted=admitted,
        )
        for name in names
    }
    today = served_head(heads, now)
    serving = serving_names(heads, bounds, window, now)
    if today is not None and today[0] not in serving:
        return answers[today[0]]
    picked = _picked(answers, instants)
    answer = _cut_below(answers, picked, rows) or _dated(
        picked, rows, bounds, heads, today, serving, label, instants.record_ns
    )
    behind = any(
        head_verdict(head, bounds.get(name), window, now) == "pending"
        and _began_by(head, instants.record_ns)
        for name, head in heads.items()
    )
    return replace(answer, gaps=answer.gaps | {"pending"}) if behind else answer


def _began_by(head: Head, record_ns: int) -> bool:
    """Whether the life `head` belongs to may have begun by the stamp `record_ns`: its
    first write is no later than the settle window after it, the test the statement that
    reads the heads the history lacks applies (`store.first_write_by`)."""
    return as_aware_utc(head.created_at).timestamp() <= store.first_write_by(record_ns)


def _picked(answers: Mapping[str, KeyAnswer], instants: Instants) -> KeyAnswer:
    """Of a key's answers under each name, the one a read by key serves, as the live read
    picks a head (`reads.WILDCARD_KEY_ORDER`): a served version before any other answer,
    and of those one of a served status first (`SERVED_STATUSES`); any answer before one
    of a key the name holds nothing of; then the newest version decided or read; the
    first name in order on a tie. A key held under no name answers as one that never
    existed."""

    def rank(answer: KeyAnswer) -> tuple[bool, bool, bool, int]:
        row = answer.row or answer.decision.withheld or answer.newest
        served = answer.found and row is not None and row.status in SERVED_STATUSES
        return answer.found, served, not answer.dropped, 0 if row is None else row.version

    return max(answers.values(), key=rank) if answers else _never(instants)


def _cut_below(
    answers: Mapping[str, KeyAnswer], picked: KeyAnswer, rows: Sequence[MemoryRow]
) -> KeyAnswer | None:
    """The answer of a name whose page of versions the bound filled with none that decides
    (`Decision.cut`), where a version of it below the page could be picked over `picked`:
    which name a read by key serves then turns on versions the read did not reach, so the
    key answers as cut. Only a version below the lowest one read can be unread, so a
    served version `picked` above that one keeps its place. None for no such name."""
    row = picked.row
    for name, answer in answers.items():
        if answer is picked or not answer.decision.cut:
            continue
        lowest = min((r.version for r in rows if r.namespace == name), default=0)
        held = picked.found and row is not None and row.status in SERVED_STATUSES
        if not (held and row is not None and row.version > lowest):
            return answer
    return None


def _takes_over(row: MemoryRow, by: MemoryRow, label: LabelScope) -> bool:
    """Whether a read by key would serve `by`, a version of another name, over `row`
    (`takes_over`), the request's reading of it judged under `label`."""
    return takes_over(
        row.status,
        by_status=by.status,
        readable=_admits(label, by),
        deleted=by.tombstoned_at is not None,
    )


def _ended(bounds: Mapping[str, KeyBounds], heads: Mapping[str, Head]) -> int | None:
    """The newest delete that ended the key, over the names whose head the request may read
    (`domain.past_time.key_delete`); a name whose head it may not read contributes nothing.
    Under one name every delete the request may read ends the key; under two such a delete
    stamped while the other name held a version the request may read that is no delete
    ended its own name's versions alone. None for none."""
    names = [name for name in heads if name in bounds]
    if len(names) <= 1:
        return max((d for name in names if (d := bounds[name].last_delete)), default=None)
    return key_delete({name: bounds[name].turns for name in names})


def _dated(
    answer: KeyAnswer,
    rows: Sequence[MemoryRow],
    bounds: Mapping[str, KeyBounds],
    heads: Mapping[str, Head],
    today: tuple[str, Head] | None,
    serving: Collection[str],
    label: LabelScope,
    record_ns: int,
) -> KeyAnswer:
    """`answer` with its `since` and `superseded_at` dated across the key's names, as a
    read by key serves the key. `since` is `deleted` when a delete that ended the key lies
    above the version (`_ended`), so a delete under one name while the other held a
    version the request may read is no delete of the key; otherwise it is dated against
    `today`, the head a read by key serves today (`served_head`), and its name's bounds:
    `current` when that name's newest version has the version's content and status, and
    `changed` otherwise. The version is superseded at the first time after the read's
    record bound that its key's version moves off it: under its own name when any version
    above it counts (`judge`), and under each other name whose head the check serves
    (`serving`) when the first version above it that a read by key takes over it
    (`_takes_over`) counts, such as the version a rewrite moved the key there with, or
    one a rollback left live there. A version there the request may not read, a delete,
    or one of an unserved status above a served one does not end it, nor does any
    version of a name the check does not serve, which a read by key leaves out, nor one
    that counted by the bound, which a read at the bound has already passed over. Each
    version is placed at the time it counts from (`counts_from`), and a judged retirement
    that a newer version of its name the request may read overtook before it counted
    (`overtaken`) is never its name's version, so it ends nothing, where one it may not
    read overtakes nothing, as in a namespace without it: the versions read hold every
    version of the name between it and the bound, and `KeyBounds.next_above` the first
    place of one above the bound. An answer with a version and a `since` has a head today,
    so `today` is set."""
    row = answer.row
    if row is None or answer.since is None:
        return answer
    ended = _ended(bounds, heads)
    held = None if today is None else bounds.get(today[0])
    since: Since = answer.since
    if ended is not None and ended > row.version:
        since = "deleted"
    elif held is not None:
        same = held.newest_sha256 == str(row.content_sha256) and held.newest_status == row.status
        since = "current" if same else "changed"
    served = row.status in SERVED_STATUSES
    ends = [] if answer.superseded_at is None else [answer.superseded_at]
    for name in sorted(set(serving) - {row.namespace}):
        of_name = bounds.get(name)
        # Its versions read that the request may read, and the first place of one stamped
        # above the bound.
        others = [
            (r.version, counts_from(r)) for r in rows if r.namespace == name and _admits(label, r)
        ]
        if of_name is not None and of_name.next_above is not None:
            others.append((record_ns + 1, of_name.next_above))
        above = [
            at
            for r in rows
            if r.namespace == name
            and r.version > row.version
            and (at := counts_from(r)) > record_ns
            and not overtaken(r.version, at, others)
            and _takes_over(row, r, label)
        ]
        later = None
        if of_name is not None:
            later = of_name.next_served_above if served else of_name.next_found_above
        if later is not None:
            above.append(later)
        if above:
            ends.append(version_time(min(above)))
    return replace(answer, since=since, superseded_at=min(ends, default=None))


def _key_wide(bounds: Mapping[str, KeyBounds], heads: Mapping[str, Head]) -> ByName[KeyBounds]:
    """One key's bounds under each name, each with the facts of the key's whole history
    across the names whose head the request may read (the names of `heads`): `high` when
    a version under any of them is `high`, and the newest version an expiry anonymized
    under any of them, with its time, which redacts every version at or below it under
    either name. A name whose head the request may not read adds nothing."""
    readable = [b for name, b in bounds.items() if name in heads]
    high = any(b.high for b in readable)
    marked = max(
        (b for b in readable if b.anonymized_through is not None),
        key=lambda b: b.anonymized_through or 0,
        default=None,
    )
    through = None if marked is None else marked.anonymized_through
    at = None if marked is None else marked.anonymized_at
    return {
        name: replace(b, high=high, anonymized_through=through, anonymized_at=at)
        for name, b in bounds.items()
    }


def key_wide(
    bounds: Mapping[KeyId, ByName[KeyBounds]], heads: Mapping[KeyId, ByName[Head]]
) -> dict[KeyId, ByName[KeyBounds]]:
    """`_key_wide` of each key of `bounds`, under its heads of `heads`."""
    return {key: _key_wide(of_key, heads.get(key, {})) for key, of_key in bounds.items()}


async def bounds_and_heads(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    held: Holdings | None = None,
) -> tuple[dict[KeyId, ByName[KeyBounds]], dict[KeyId, ByName[Head]], Registration | None]:
    """`store.bounds_and_heads`, each key's bounds under each name carrying the facts of
    the key across its readable names (`key_wide`): what every guard of a read at another
    time judges a key by. `held` is what the Postgres authority's journal holds of the keys
    (`store.journal_held`), so no version it lost is among the bounds."""
    bounds, heads, registration = await store.bounds_and_heads(
        org, namespace, ids, record_ns, scope=scope, held=held
    )
    return key_wide(bounds, heads), heads, registration


def held_by_name(
    heads: Mapping[str, Head],
    bounds: Mapping[str, KeyBounds],
    window: Window | None,
    now: datetime,
) -> bool:
    """Whether the head check keeps the key, as `judge_names` gates it: the head a read by
    key serves today (`served_head`) is one whose name the check does not drop
    (`head_verdict`). A key it drops answers as one that never existed whatever its
    versions hold, so its versions need not be read."""
    today = served_head(heads, now)
    return today is not None and head_verdict(today[1], bounds.get(today[0]), window, now) != "drop"


def serving_names(
    heads: Mapping[str, Head],
    bounds: Mapping[str, KeyBounds],
    window: Window | None,
    now: datetime,
) -> frozenset[str]:
    """The names a read by key serves a version of the key under: those whose head the
    request may read (the names of `heads`) and the head check serves (`head_verdict`).
    Only a version of one of them takes over a version of another name."""
    return frozenset(
        name
        for name, head in heads.items()
        if head_verdict(head, bounds.get(name), window, now) == "serve"
    )


def served_head(heads: Mapping[str, Head], now: datetime) -> tuple[str, Head] | None:
    """Of a key's heads under each name, the one a read by key serves at `now`, with its
    name, as the live read picks one (`memory.get`, which reads with
    `include_expired=False`): of the heads neither deleted nor past their own expiry, a
    head of a served status before another (`Head.served`), then the newest, then the
    latest written (`WILDCARD_KEY_ORDER`). Where none is, the one it would pick with
    deleted and expired heads read, in the same order. None for a key with no head."""
    live = {
        name: head
        for name, head in heads.items()
        if head.tombstoned_at is None and not _passed(head.expires_at, 0, now)
    }
    return max(
        (live or heads).items(),
        key=lambda held: (held[1].served, held[1].version, held[1].created_at),
        default=None,
    )


def _window(registration: Registration | None, now: datetime) -> Window | None:
    """The retention window in force: the namespace's `retention_days` when above zero,
    else its org's default when above zero, else `retention_memory_days` when above zero,
    else none; none under the Postgres authority, where no memory window is applied.
    `registration` is the namespace's directory row, which the statement that reads the
    bounds and the heads carries."""
    fallback = window_fallback()
    if fallback is None:
        return None
    days = (registration.retention_days if registration else 0) or fallback
    if days <= 0:
        return None
    # A namespace with no directory row has no registration time: it is taken as older
    # than the window, so the answer says keys may have left.
    return Window(days, registration is None or _passed(registration.created_at, days, now))


def window_fallback() -> int | None:
    """The days of the retention window in force where neither the namespace nor its org
    sets one (`_window`): `retention_memory_days`, 0 for none, as a value at or below 0
    is; None under the Postgres authority, where no memory window applies."""
    return None if pg.enabled() else max(0, int(settings.retention_memory_days))


async def window_days(org: str, namespace: str) -> int | None:
    """The days of the retention window in force on `namespace`'s memory (`_window`),
    None for no window. `namespace.rollback` refuses an `as_of` before the window's
    start, reads no version past the window, and leaves a head the window has passed
    when the history does not say the head changed."""
    with sequential_reads():
        _, _, registration = await store.bounds_and_heads(
            org, namespace, [], 0, scope=request_scope()
        )
    window = _window(registration, utc_now())
    return None if window is None else window.days


def _fence_of(erasures: Iterable[tuple[str, str]], namespace: str) -> Fence:
    """The fence of the ledger's rows that may reach `namespace`, each a
    `(scope_type, scope_value)`. A speaker saga fences the extractor's versions of the
    namespaces its decision reach covers; one whose value cannot be read fences all."""
    from server.erasure.domain.scopes import may_cover, speaker_fence_of

    users: set[str] = set()
    extractor = False
    for scope_type, value in erasures:
        if scope_type == "user_id":
            users.add(value.lower())
        elif scope_type == "speaker":
            try:
                fence = speaker_fence_of(value)
            except ValueError:
                return Fence(whole=True)
            extractor |= fence.decisions_reach == "org" or fence.covers(namespace)
        elif may_cover(scope_type, value, namespace):
            return Fence(whole=True)
    return Fence(users=frozenset(users), extractor=extractor)


async def _fence(org: str, namespace: str, started_s: int) -> Fence:
    """The erasures that were unfinished when the read started, or have finished since.
    A failed read of the ledger fails the request."""
    from server.erasure.app import ledger_reads

    rows = await ledger_reads.unfinished_reaching(
        org, namespace, None, started_s, ledger_reads.LEDGER_CLOCK_MARGIN_S
    )
    return _fence_of(((str(r["scope_type"]), str(r["scope_value"])) for r in rows), namespace)


async def unfenced_read[T](
    org: str,
    namespace: str,
    started_s: int,
    read: Callable[[list[str], bool], Awaitable[T]],
    *,
    what: str,
) -> tuple[T | None, Fence]:
    """What `read(users, extractor)` answers with the rows of the writers an erasure's
    fence holds left out in its statement, before any `LIMIT` (`Fence.drops_writer`):
    those of `users`, lowercased, and with `extractor` the decision extractor's. The fence
    is that of the erasures unfinished at `started_s`, the request's start, or finished
    since (`_fence`), read after each statement, so an erasure that started while it ran
    is seen; when it holds a user or the extractor the statement did not leave out, the
    statement runs again without them, so their rows take no place on a page and do not
    count toward whether more follow. Where the statement chooses one row of a line before
    the term applies, a fenced row gives its line to no other (`past_time_records`). None,
    with the fence, when the fence covers the namespace. A ledger that fails fails the
    request, and one that holds something new at each of `_PAGE_READINGS_MAX` readings
    answers 503, naming `what` was read."""
    users: frozenset[str] = frozenset()
    extractor = False
    for _ in range(_PAGE_READINGS_MAX):
        answer = await read(sorted(users), extractor)
        fence = await _fence(org, namespace, started_s)
        if fence.whole:
            return None, fence
        if fence.users <= users and (extractor or not fence.extractor):
            return answer, fence
        users |= fence.users
        extractor |= fence.extractor
    raise BackendUnavailableError(
        f"the erasure ledger changed during each of {_PAGE_READINGS_MAX} readings of "
        f"{what}; retry shortly",
        operation="erasure_ledger",
    )


# (user_id, erasure_only): the served rows of one user that one refusal scope is probed for.
_ProbeGroup = tuple[str, bool]


def _probe_groups[K](answers: dict[K, KeyAnswer]) -> dict[_ProbeGroup, list[K]]:
    """The keys whose text would be served, by the refusal scope each is probed in. A
    version below a delete under its own name (`KeyAnswer.retained`) is probed with the
    erasure-only scope, as retained history of a deleted key is: a point deletion refuses
    its own value from being written again, which must not hide the history that deletion
    kept, whether or not the key stood under another name then."""
    groups: dict[_ProbeGroup, list[K]] = {}
    for key, answer in answers.items():
        row = answer.row
        if answer.verdict != "value" or row is None:
            continue
        groups.setdefault((row.user_id or "-", answer.retained), []).append(key)
    return groups


@dataclass(frozen=True, slots=True)
class _Sized:
    """A probe group whose scope's sizes were read with the erasure ledger."""

    keys: tuple[Any, ...]
    probe: ReadProbe
    sizes: tuple[int, ...]


async def _fence_and_sizes[K](
    org: str, namespace: str, started_s: int, answers: dict[K, KeyAnswer]
) -> tuple[Fence, dict[_ProbeGroup, _Sized]]:
    """The fence, and the sizes of the refusal scope of each group of `answers`, which
    are the answers under no fence: one statement reads the ledger and the sizes of
    every group, so a served read sends one statement for the two, whatever the number
    of users its keys lie under. The ledger is still read after the content
    statements, and its failure fails the request. Under the Postgres authority the
    refusal policy is the authority's, so the ledger is read alone."""
    from server.erasure.app import ledger_reads

    if pg.enabled():
        return await _fence(org, namespace, started_s), {}
    sized: dict[_ProbeGroup, _Sized] = {}
    for (user_id, erasure_only), keys in _probe_groups(answers).items():
        probe = refusal_store.read_probe(
            (org, namespace, user_id),
            [row.value for k in keys if (row := answers[k].row) is not None],
            erasure_only=erasure_only,
        )
        sized[(user_id, erasure_only)] = _Sized(tuple(keys), probe, ())
    reaching, sizes = await store.ledger_and_sizes(
        org,
        namespace,
        started_s,
        ledger_reads.LEDGER_CLOCK_MARGIN_S,
        [read.probe for read in sized.values()],
    )
    for group, held in zip(list(sized), sizes, strict=True):
        sized[group] = replace(sized[group], sizes=tuple(held))
    return _fence_of(reaching, namespace), sized


async def _refused[K](
    org: str,
    namespace: str,
    answers: dict[K, KeyAnswer],
    sized: dict[_ProbeGroup, _Sized],
) -> set[K]:
    """The keys whose served text matches a refusal. The groups whose sizes were read
    with the ledger, for the keys each still holds, are matched against them in one
    statement, and none is sent when no scope holds anything; a group the fence took
    a key from, and each key of a group that matched, is probed whole. Under the
    Postgres authority every served key is probed in one batch (`_refused_postgres`)."""
    if pg.enabled():
        return await _refused_postgres(org, namespace, answers)
    ch = get_client()
    refused: set[K] = set()

    async def matches(user_id: str, erasure_only: bool, keys: list[K]) -> bool:
        values = [row.value for k in keys if (row := answers[k].row) is not None]
        return await refusal_store.refused_values(
            ch, (org, namespace, user_id), values, erasure_only=erasure_only
        )

    groups = _probe_groups(answers)
    read = [
        group
        for group, keys in groups.items()
        if (held := sized.get(group)) is not None and held.keys == tuple(keys)
    ]
    matched: dict[_ProbeGroup, bool] = {}
    if read:
        hits = await refusal_store.refused_sized(
            ch, [(sized[group].probe, sized[group].sizes) for group in read]
        )
        matched = dict(zip(read, hits, strict=True))
    for group, keys in groups.items():
        if not (matched[group] if group in matched else await matches(*group, keys)):
            continue
        if len(keys) == 1:
            refused.add(keys[0])
            continue
        for key in keys:
            if await matches(*group, [key]):
                refused.add(key)
    return refused


async def _refused_postgres[K](org: str, namespace: str, answers: dict[K, KeyAnswer]) -> set[K]:
    """The keys whose served text matches a refusal under the Postgres authority: one
    probe per served key, in the scope of its group (`_probe_groups`), all matched by
    one `refused_values_many` on one connection."""
    keys: list[K] = []
    probes: list[ReadProbe] = []
    for (user_id, erasure_only), group in _probe_groups(answers).items():
        for key in group:
            if (row := answers[key].row) is not None:
                keys.append(key)
                probes.append(
                    refusal_store.read_probe(
                        (org, namespace, user_id), [row.value], erasure_only=erasure_only
                    )
                )
    matched = await refusal_store.refused_values_many(probes)
    return {key for key, hit in zip(keys, matched, strict=True) if hit}


def _coverage(
    instants: Instants,
    namespace: str,
    answers: Sequence[KeyAnswer],
    *,
    history: HistoryStart,
    window: Window | None,
    counted: bool = False,
    every_kind: bool = False,
    searched: Sequence[Kind] | None = None,
    cut: bool = False,
    shared: SharedSet | None = None,
    shared_cut: bool = False,
) -> Coverage:
    """The coverage of `answers`. `counted` (a list) puts on each gap the number of
    answers it applies to. `every_kind` (a statement of what the namespace can answer
    for, which reads no content) names each kind after memory at the level
    `KIND_LEVELS` gives it, and counts no basis: there is no answer to count.
    `searched` (a search) names the kinds the search with no time field returns and
    this one does not, each at level `none` and never as a gap, and says the order, the
    vectors and the grants are today's; `cut` says candidates of the memory may be
    missing. `shared` (a search, which returns shared copies) names shared copies after
    memory with where their history starts, and lists their gaps: `shared_cut` says
    candidates among them may be missing. A read by key and a list read no shared copy
    and name the kind at level `none`."""
    tally = _Tally()
    for answer in answers:
        for reason in answer.gaps:
            tally.gaps[reason] = tally.gaps.get(reason, 0) + 1
        decision = answer.decision
        basis = decision.valid_basis
        if instants.world is not None and basis is not None and not answer.dropped:
            tally.basis[basis] += 1
            if basis != "stated":
                tally.undated += 1
        elif decision.date_not_stated:
            tally.undated += 1
    kind: Kind = "memory"
    gaps: list[Gap] = []

    def gap(reason: GapReason) -> None:
        gaps.append(
            Gap(kind=kind, reason=reason, count=tally.gaps.get(reason) if counted else None)
        )

    if history.after_asked:
        gap("before_retained_history")
    if "retention_window" in tally.gaps or (window is not None and window.may_have_removed):
        gap("retention_window")
    if "pending" in tally.gaps or not instants.settled:
        gap("pending")
    if "cut" in tally.gaps or cut:
        gap("cut")
    if "below_precision" in tally.gaps:
        gap("below_precision")
    if tally.undated:
        gaps.append(Gap(kind=kind, reason="date_not_stated", count=tally.undated))
    kinds = [kind_coverage(kind, retained_from=history.retained_from)]
    if shared is not None:
        kinds.append(shared.kind())
        gaps += shared.gaps()
        if shared_cut:
            gaps.append(Gap(kind="shared", reason="cut"))
    elif every_kind:
        kinds += [kind_coverage(other) for other in KIND_LEVELS if other != kind]
    elif searched is None:
        kinds.append(KindCoverage(kind="shared", level="none", reason=_NO_SHARED_COPY))
    kinds += _not_searched(searched or ())
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=kinds,
        gaps=gaps,
        todays=["access"] if searched is None else ["ranking", "vectors", "access"],
        retention_days=None if window is None else window.days,
        valid_basis=(None if instants.world is None or every_kind else ValidBasis(**tally.basis)),
        searched=searched is not None,
    )


async def audit_high_reads(
    org: str,
    namespace: str,
    agent: str,
    served: Sequence[tuple[str, MemoryRow]],
    *,
    mirror: str = "",
    item_hmac: str = "",
) -> None:
    """One `memory.sensitive_read` audit row per served value of a key that is `high`
    in any version: `served` holds each such key with the version served. `item_hmac`: the
    keyed hash (`decision_mirror.item_hmac`) of the item of `mirror`, `namespace`'s, that a
    per-item decision served is read through, which each row names so only a reader the
    decision is served to is served it (`audit_label.per_item_field`). Never raises."""
    if not served:
        return
    from server.memory.app.provenance import writer_actor
    from server.observability import audit
    from server.observability.budget_shape import note_budget_shape

    note_budget_shape("audited")
    await audit.emit_many(
        "memory.sensitive_read",
        org=org,
        namespace=namespace,
        actor=writer_actor(agent),
        subjects=[
            {
                "memory_key": key,
                "memory_id": str(row.memory_id),
                "version": row.version,
                **audit_label.per_item_field(row, namespace, mirror, item_hmac),
            }
            for key, row in served
        ],
    )


def unresolved(instants: Instants) -> PastRead:
    """The answer for an id that resolves to no namespace the caller reaches: a coverage
    that names no namespace and no retained history, the same for a foreign id and one
    that never existed."""
    return PastRead({}, _coverage(instants, "", [], history=HistoryStart(), window=None))


async def _admit(org: str, namespace: str) -> None:
    """Under the Postgres authority, wait until ClickHouse's history holds every revision
    `namespace` has committed that the caller's label scope admits, or raise 503
    PROJECTION_BEHIND (`pg_validation.admit`'s `scope`); nothing otherwise."""
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    scope = await pg_validation.caller_scope(org, [namespace])
    await pg_validation.admit(org, [namespace], owed=pg_memory.MEMORY_ROW, scope=scope)


async def key_of_id(org: str, namespace: str, memory_id: str, *, live: bool) -> KeyId | None:
    """The key of `namespace` whose history holds `memory_id` inside the caller's scope,
    or None. It is read as `read_keys` reads the key's versions, behind the Postgres
    authority's delivery barrier and with sequential consistency: an id whose write
    answered a moment ago resolves, where a history that is behind would answer it as
    an id never written. The `read_keys` that follows in the same request passes
    `admitted=True`.

    Under the Postgres authority a narrowed scope decides before the barrier, so an id
    outside it answers None at once, as an id never written does, whatever the
    namespace has yet to deliver; on ClickHouse alone the one scoped key read decides.
    `live`: the id has a live head in `namespace`, which holds its user and session
    before the history does; an id with none is in the history already."""
    import server.memory.store as memory_repo

    scope = request_scope()
    if scope.narrowed and pg.enabled():
        if live:
            inside: object = await memory_repo.get_by_id(
                memory_id,
                org=org,
                namespace=namespace,
                scope=scope,
                fresh=True,
                # A head deleted since its namespace was found is still in the scope.
                include_tombstoned=True,
            )
        else:
            inside = await store.key_of_id(org, namespace, memory_id, scope=scope)
        if inside is None:
            return None
    await _admit(org, namespace)
    with sequential_reads():
        return await store.key_of_id(org, namespace, memory_id, scope=scope)


@dataclass(frozen=True, slots=True)
class HistoryStart:
    """Where the namespace's retained history starts, against the time asked."""

    # The time asked is before every version the history holds.
    after_asked: bool = False
    # The oldest version stamp held; 0 when it was not read (`past_time_retained_from`
    # off) or the history holds none.
    oldest: int = 0

    @property
    def retained_from(self) -> datetime | None:
        """When the oldest version held was recorded; None when `oldest` is 0."""
        return bound_time(self.oldest) if self.oldest else None

    @classmethod
    def of(cls, oldest: int, record_ns: int) -> HistoryStart:
        """The start of a history whose oldest version stamp is `oldest`, 0 for a
        history that holds none, against the time asked."""
        return cls(after_asked=bool(oldest) and record_ns < oldest, oldest=oldest)


async def _history_start(
    org: str,
    namespace: str,
    record_ns: int,
    *,
    versions: Iterable[Sequence[MemoryRow]] = (),
    fenced_users: Sequence[str] = (),
    dated: bool = False,
) -> HistoryStart:
    """Whether the time asked is before the retained history the caller reads: its
    versions that the request's label condition admits. `versions` are those the read
    found of the keys it asked, at or below the time asked inside the caller's scope and
    read by the namespace's names alone: when the label condition admits one of them the
    answer is no, with no statement, and a read that found only versions it may not read
    asks as a read that found none does. Otherwise one statement asks, or two when the
    first finds none (`store.before_retained_history`). With `past_time_retained_from` on,
    or with `dated` (a read whose answer is where the history starts), one aggregate over
    the namespace's whole version range reads the oldest version in their place
    (`store.oldest_version`). `fenced_users` are the users an erasure's fence holds,
    lowercased: the history starts where it would without what that fence drops
    (`store.fenced_and`).

    Its statements pass over the versions the caller may not read, so inside a request
    they run uncounted in it (`ch.uncounted_in_request`): they count in no
    `Server-Timing`, whose bytes read would grow with those versions, and carry the op as
    their `log_comment`. A statement that fails still fails the read. The label scope is
    taken before them, so the request notes what it lets in as every read of the scope
    does."""
    dated = dated or settings.past_time_retained_from
    label = await label_scope.scope(org, [namespace])
    if not dated and any(_admits(label, r) for rows in versions for r in rows):
        return HistoryStart()
    scope = request_scope()
    with uncounted_in_request():
        if dated:
            oldest = await store.oldest_version(
                org, namespace, label=label, scope=scope, fenced_users=fenced_users
            )
            return HistoryStart.of(oldest, record_ns)
        before = await store.before_retained_history(
            org, namespace, record_ns, label=label, scope=scope, fenced_users=fenced_users
        )
    return HistoryStart(after_asked=before)


def _holds(rows: Sequence[MemoryRow], label: LabelScope) -> bool:
    """Whether an identity whose versions of a key at or below the record bound are
    `rows` holds the key for the request: the newest of them under one of the namespace's
    names is a version `label` admits. `store.holders_at` judges every other identity
    so, and a read with no time field takes the caller's own head only where the label
    scope admits it: an identity whose newest version under each name is one the request
    may not read holds nothing, whatever older version it may read, and a read by key
    widens past it. `rows` are, under each name, its newest versions down to its
    `store.VERSIONS_PER_KEY`-th one the request may read, at most `store.LIST_ROWS_MAX`
    rows, so each name's newest version is among them."""
    newest: dict[str, MemoryRow] = {}
    for r in rows:
        if r.namespace not in newest or r.version > newest[r.namespace].version:
            newest[r.namespace] = r
    return any(_admits(label, r) for r in newest.values())


@dataclass(frozen=True, slots=True)
class _Content[K]:
    # The identity each asked key is read under.
    ids: dict[K, KeyId]
    versions: dict[KeyId, list[MemoryRow]]
    bounds: dict[KeyId, ByName[KeyBounds]]
    heads: dict[KeyId, ByName[Head]]
    # The namespace's directory row; None when it was never registered.
    registration: Registration | None
    # For a read of named versions, each version asked with its key's versions read at
    # it, as a read by key of that version holds them (`store.versions_naming`), which it
    # is judged over in place of `versions`.
    asked_rows: Mapping[K, list[MemoryRow]] | None = None


async def _content(
    org: str,
    namespace: str,
    identity: tuple[str, str, str],
    memory_keys: Sequence[str],
    instants: Instants,
    *,
    widen: bool,
) -> _Content[str]:
    """The identity each asked key is read under, with its versions, its bounds and its
    head, and the namespace's directory row. The exact identity answers when, under one of
    the namespace's names, its newest version of the key at or below the record bound is
    one the request may read (`_holds`); otherwise, with `widen`, the identity of the same
    user whose version then a read serves, a live one before a retired one
    (`store.holders_at`), as a read with no time field widens. The `*` agent takes that
    holder in the caller's scope at once, of a named user and session. The bounds and the
    heads are read once, for the identities settled on. Under the Postgres authority, what
    its journal holds of the identities is read before their versions
    (`store.journal_held`), once for the identities asked and once for those a widening
    adds, so no version the authority lost is among the versions or the bounds. The
    statements run one after another: a read holds one ClickHouse connection at a time, as
    a read with no time field does."""
    scope = request_scope()
    agent, user_id, session_id = identity
    ids = {k: (agent, user_id, session_id, k) for k in memory_keys}
    record_ns = instants.record_ns
    held: Holdings | None = None

    async def versions_of(keys: Sequence[KeyId]) -> dict[KeyId, list[MemoryRow]]:
        nonlocal held
        read = await store.journal_held(org, namespace, keys)
        held = None if read is None else {**(held or {}), **read}
        return await store.versions_at(org, namespace, keys, record_ns, scope=scope, held=read)

    if agent == "*":
        user, session = (named(v, wildcard=True) for v in (user_id, session_id))
        ids |= await store.holders_at(
            org, namespace, list(ids), record_ns, user_id=user, session_id=session, scope=scope
        )
        versions = await versions_of(list(ids.values()))
    else:
        versions = await versions_of(list(ids.values()))
        missing: list[str] = []
        if widen:
            label = await label_scope.scope(org, [namespace])
            missing = [
                k for k, key_id in ids.items() if not _holds(versions.get(key_id, []), label)
            ]
        wider = (
            await store.holders_at(org, namespace, missing, record_ns, user_id=user_id, scope=scope)
            if missing
            else {}
        )
        if wider:
            ids |= wider
            versions |= await versions_of(list(wider.values()))
    bounds, heads, registration = await bounds_and_heads(
        org, namespace, list(ids.values()), record_ns, scope=scope, held=held
    )
    return _Content(ids, versions, bounds, heads, registration)


async def read_keys(
    org: str,
    namespace: str,
    identity: tuple[str, str, str],
    memory_keys: Sequence[str],
    instants: Instants,
    *,
    stated_dates_only: bool = False,
    widen: bool = True,
    admitted: bool = False,
    shown: str = "",
) -> PastRead:
    """What each of `memory_keys` under `identity` (agent, user_id, session_id) answers
    at `instants`, and what the answers cover. The coverage names `shown`, else
    `namespace`: a per-item decision read in its mirror is shown under its collection.

    Under the Postgres authority the read first waits until ClickHouse holds the
    namespace's committed revisions, or answers 503 PROJECTION_BEHIND; `admitted` says
    this request has waited there already (`key_of_id`). A store that fails fails the
    request: there is no partial answer."""
    started_s = int(time.time())
    now = utc_now()
    memory_keys = list(dict.fromkeys(memory_keys))
    if not admitted:
        await _admit(org, namespace)
    with sequential_reads():
        content = await _content(org, namespace, identity, memory_keys, instants, widen=widen)
        history = await _history_start(
            org, namespace, instants.record_ns, versions=content.versions.values()
        )
    answers, window, _ = await _guarded(
        org,
        namespace,
        content,
        instants,
        stated_dates_only=stated_dates_only,
        started_s=started_s,
        now=now,
        rule=KEY_RULE,
    )
    coverage = _coverage(
        instants, shown or namespace, list(answers.values()), history=history, window=window
    )
    return PastRead(answers, coverage)


async def served_answers[K](
    org: str, namespace: str, answers: Mapping[K, KeyAnswer], instants: Instants
) -> dict[K, KeyAnswer]:
    """`answers` of a read of `namespace` at `instants`, once the request's answer is
    marked when one of them serves another principal's per-item row, as a read of the
    present marks it (`per_item_marks.serves`). Where no request holds the mark, such a key
    answers as one that never existed."""
    found = {key: a.row for key, a in answers.items() if a.found}
    served = await per_item_marks.serves(org, namespace, list(found.values()))
    hidden = {key for key, keep in zip(found, served, strict=True) if not keep}
    return {key: _never(instants) if key in hidden else a for key, a in answers.items()}


# How a statement of what a namespace can answer for asks for less.
_NARROW_COVERAGE = (
    "a shorter window for a period; where the history starts is read over the namespace's "
    "whole version range and cannot be narrowed"
)


@dataclass(frozen=True, slots=True)
class ScopeCoverage:
    """What a namespace's memory can answer for at one instant, or at the two ends of a
    period, read with no row of content."""

    # The block for the instant, or for the period's end.
    at: Coverage
    # The block for the period's start; None for an instant.
    start: Coverage | None = None
    # For a period, how many keys changed in it, by kind; None for an instant.
    changes: dict[str, int] | None = None


async def scope_coverage(
    org: str, namespace: str, instants: Instants, *, since: Instants | None = None
) -> ScopeCoverage:
    """What a read of `namespace` at `instants` would say it covers, with no key, value
    or row read: where the retained history starts inside the caller's scope, at the
    oldest version its label condition admits, the retention window in force and
    whether the instant is settled, as the reads of content gather them
    (`_history_start`, `_window`, `_coverage`). With `since`, the same for the start of
    the period, and the counts `memory.changes` gives for the period
    (`store.change_counts`).

    The oldest version is read whatever `past_time_retained_from` says: where the
    history starts is this read's answer. Under the Postgres authority the read first
    waits at the barrier a read by key waits at (`_admit`). The erasure fence is read
    after the statements; when it holds a user or the extractor they ran with, they run
    again without what that fence drops, and a fence over the namespace answers as a
    namespace that holds no history. Nothing in the answer says an erasure is pending.
    The counts hold no key a read by key would not serve (`store._changes`). A store or a
    ledger that fails fails the request; a read whose fence changed on each reading
    is refused with a 503."""
    started_s, now = int(time.time()), utc_now()
    await _admit(org, namespace)
    scope = request_scope()
    with sequential_reads(), caller_shaped(narrow=_NARROW_COVERAGE):
        _, _, registration = await store.bounds_and_heads(
            org, namespace, [], instants.record_ns, scope=scope
        )
    window = _window(registration, now)
    fence = Fence()
    for _ in range(_PAGE_READINGS_MAX):
        users = tuple(sorted(fence.users))
        counts: dict[str, int] | None = None
        with sequential_reads(), caller_shaped(narrow=_NARROW_COVERAGE):
            history = await _history_start(
                org, namespace, instants.record_ns, fenced_users=users, dated=True
            )
            if since is not None:
                counts = await store.change_counts(
                    store.ChangeQuery(
                        org=org,
                        namespace=namespace,
                        agent=None,
                        user_id=None,
                        session_id=None,
                        since_ns=since.record_ns,
                        until_ns=instants.record_ns,
                        retention_days=None if window is None else window.days,
                        now_s=int(now.timestamp()),
                        fenced_users=users,
                        fenced_extractor=fence.extractor,
                    ),
                    scope=scope,
                )
        held = await _fence(org, namespace, started_s)
        if held.whole:
            history, counts = HistoryStart(), None if since is None else {}
        if held.whole or held == fence:
            break
        fence = held
    else:
        raise BackendUnavailableError(
            f"the erasure ledger changed during each of {_PAGE_READINGS_MAX} readings of "
            "the history; retry shortly",
            operation="erasure_ledger",
        )

    def block(asked: Instants) -> Coverage:
        return _coverage(
            asked,
            namespace,
            [],
            history=HistoryStart.of(history.oldest, asked.record_ns),
            window=window,
            every_kind=True,
        )

    return ScopeCoverage(
        at=block(instants),
        start=None if since is None else block(since),
        changes=(
            None if counts is None else {kind: int(counts.get(kind, 0)) for kind in CHANGE_KINDS}
        ),
    )


# Reads whole versions by key and version (`store.version_rows`).
_ReadText = Callable[[Sequence[tuple[KeyId, int]]], Awaitable[dict[tuple[KeyId, int], MemoryRow]]]


async def _with_text[K](
    content: _Content[K], answers: dict[K, KeyAnswer], read_text: _ReadText
) -> tuple[dict[K, KeyAnswer], bool]:
    """`answers` with the text of each version they serve, which `content`'s versions
    were read without, and whether any such version is gone since the walk. The text is
    put into `content` too, for a second judgement under a fence. A version that is
    gone takes its key's versions with it: judged again, the key answers as one that
    holds none, and no other version stands in."""
    served = {
        key: (content.ids[key], row.version)
        for key, answer in answers.items()
        if answer.verdict == "value" and (row := answer.row) is not None
    }
    if not served:
        return answers, False
    whole = await read_text(list(served.values()))
    out, gone = dict(answers), False
    for key, (key_id, version) in served.items():
        row = whole.get((key_id, version))
        if row is None:
            content.versions[key_id], gone = [], True
            continue
        # A hidden version that shares the served one's number under another name keeps
        # its own row.
        content.versions[key_id] = [
            row if (r.version, r.namespace) == (version, row.namespace) else r
            for r in content.versions[key_id]
        ]
        out[key] = replace(answers[key], decision=replace(answers[key].decision, row=row))
    return out, gone


async def _guarded[K](
    org: str,
    namespace: str,
    content: _Content[K],
    instants: Instants | Callable[[K], Instants],
    *,
    stated_dates_only: bool,
    started_s: int,
    now: datetime,
    rule: ReadRule,
    read_text: _ReadText | None = None,
) -> tuple[dict[K, KeyAnswer], Window | None, Fence]:
    """What each key of `content` answers under the head check, the erasure fence, the
    rule and the refusal probe, with the retention window in force and the fence that
    was read. A read by key, a list and a read of named versions all end here, each
    with its own `rule`, so none serves what these guards withhold. `instants` is the
    read's, or gives each key its own (a read of named versions asks each at its own
    version). `read_text` is sent by a caller whose `content` holds versions with no
    text: it reads the versions the answers serve, whole, before the probe inspects
    them."""
    window = _window(content.registration, now)
    label = await label_scope.scope(org, [namespace])

    def judged(fence: Fence) -> dict[K, KeyAnswer]:
        # A read of named versions judges a row under every version asked whose list holds
        # it, so each row is tested by the label once. Rows are told apart by identity:
        # `content` holds every one of them until this returns.
        tested: dict[int, bool] = {}

        def admitted(row: MemoryRow) -> bool:
            held = tested.get(id(row))
            if held is None:
                held = tested[id(row)] = _admits(label, row)
            return held

        out: dict[K, KeyAnswer] = {}
        for key, key_id in content.ids.items():
            asked = instants if isinstance(instants, Instants) else instants(key)
            rows = (
                content.versions.get(key_id, [])
                if content.asked_rows is None
                else content.asked_rows.get(key, [])
            )
            out[key] = judge_names(
                key_id,
                rows,
                content.bounds.get(key_id, {}),
                content.heads.get(key_id, {}),
                asked,
                window=window,
                fence=fence,
                label=label,
                stated_dates_only=stated_dates_only,
                now=now,
                rule=rule,
                admitted=admitted,
            )
        return out

    # The fence only drops keys, so the answers under no fence name every text the read
    # could serve: the statement that reads the ledger reads the refusal sizes for them.
    # It runs after the content statements, so an erasure that started during them is
    # seen, and the answers are judged under the fence it read before any is returned.
    answers = judged(Fence())
    if read_text is not None:
        answers, gone = await _with_text(content, answers, read_text)
        if gone:
            answers = judged(Fence())
    fence, sized = await _fence_and_sizes(org, namespace, started_s, answers)
    if fence != Fence():
        answers = judged(fence)
    for key in await _refused(org, namespace, answers, sized):
        answers[key] = replace(answers[key], refused=True)
    return answers, window, fence


@dataclass(frozen=True, slots=True)
class VersionsRead:
    """What named versions of a namespace's keys answer now."""

    # By the version asked. One asked for the guards of its key alone holds no text:
    # its answer says whether the guards hide the key.
    answers: dict[VersionId, KeyAnswer]
    # The head of each key under each name that has one, as the head check read it, and
    # what the history holds of each key under each name over its whole range.
    heads: dict[KeyId, ByName[Head]]
    bounds: dict[KeyId, ByName[KeyBounds]]
    window: Window | None


async def rows_today(org: str, namespace: str, ids: Sequence[KeyId]) -> dict[KeyId, MemoryRow]:
    """Today's row of each of `ids` inside the caller's read scope, whole: of its rows
    under each name (`store.rows_today`, one statement, a primary-key range a key), the
    one a read by key serves today (`served_head`)."""
    now = utc_now()
    out: dict[KeyId, MemoryRow] = {}
    for key, by_name in (
        await store.rows_today(org, namespace, ids, scope=request_scope())
    ).items():
        heads = {
            name: Head(row.version, row.tombstoned_at, row.expires_at, row.created_at, row.status)
            for name, row in by_name.items()
        }
        today = served_head(heads, now)
        if today is not None:
            out[key] = by_name[today[0]]
    return out


async def rows_at(
    org: str, namespace: str, versions: Sequence[tuple[str, KeyId, int]]
) -> dict[tuple[str, KeyId, int], MemoryRow]:
    """Each of `versions`, a name, a key and a version of it, whole and with its text as
    the history holds it under that name, inside the caller's read scope and under the
    label condition on each row, in one statement (`store.named_version_rows`); one the
    history no longer holds there, or the caller may not read, is absent. A caller reads
    the text of the head a past-time read judged a key by (`bounds_and_heads`) here, so
    the text and the version come from one row, where the head of a row key whose stored
    head is another person's kept version is taken from the history too."""
    found = await store.named_version_rows(
        org, namespace, [(key, version) for _, key, version in versions], scope=request_scope()
    )
    return {asked: found[asked] for asked in versions if asked in found}


async def version_ladder(
    org: str, namespace: str, memory_keys: Sequence[str]
) -> tuple[dict[str, list[LadderVersion]], dict[str, int]]:
    """The versions the history holds of each key inside the caller's scope, newest
    first, each with its identity, version stamp, content hash (empty for one the caller
    may not read), name, status, whether the caller may read it and whether it is a
    delete, with no text (`store.ladder`), and the lowest version listed of each key
    whose list of the versions the caller may read is cut. Under the Postgres
    authority the read first waits at the barrier a read by key waits at, or answers 503
    PROJECTION_BEHIND; `read_versions` in the same request then passes `admitted=True`."""
    await _admit(org, namespace)
    with sequential_reads():
        return await store.ladder(org, namespace, memory_keys, scope=request_scope())


async def read_versions(
    org: str,
    namespace: str,
    asked: Sequence[VersionId],
    *,
    started_s: int,
    admitted: bool = False,
    guards: Sequence[VersionId] = (),
) -> VersionsRead:
    """What each named version answers, as a read by key of that exact version answers
    it: under the head check, the erasure fence, the label check and the refusal probe
    of `read_keys`, unchanged. The fence judges a key by its versions at or below the
    one asked: a version a consolidation wrote below it hides the key under a user's
    erasure, as it does from a read by key. Each version asked is read at itself: its
    key's versions at or below it, as many as a read by key at it holds, the version
    asked whole and every other with no text, in one statement for each slice of the
    versions asked that fits one form field, each version once however many of the
    versions asked it lies under (`store.versions_naming`). The bounds, the
    heads and the directory row are read once, at the highest version asked
    (`bounds_and_heads`). So the statements that read the versions depend on the
    versions it asks alone; the refusal probe's follow the answers, as for a read by key.
    Under the Postgres authority, what its journal holds of the keys asked is read first
    (`store.journal_held`), so a version it lost is read as one the history never held.
    A version the history no longer holds, and a key those guards hide, answer as a
    version that never existed. A version of `guards` is read for the guards of its key
    alone: it is judged as the others are, over the key's versions at or below it, and
    its text is not read. `started_s` is when the request began reading: an erasure
    unfinished then, or finished since, fences. Nothing is written. A store, a ledger or
    a probe that fails fails the request."""
    now = utc_now()
    bare = set(guards) - set(asked)
    asked = list(dict.fromkeys([*asked, *guards]))
    if not admitted:
        await _admit(org, namespace)
    scope = request_scope()
    ids = list(dict.fromkeys(key for key, _ in asked))
    highest = max((version for _, version in asked), default=0)
    held = await store.journal_held(org, namespace, ids)
    with sequential_reads():
        asked_rows = (
            await store.versions_naming(
                org, namespace, asked, whole=set(asked) - bare, scope=scope, held=held
            )
            if asked
            else {}
        )
        bounds, heads, registration = await bounds_and_heads(
            org, namespace, ids, highest, scope=scope, held=held
        )
    content = _Content(
        {target: target[0] for target in asked},
        {},
        bounds,
        heads,
        registration,
        asked_rows=asked_rows,
    )
    answers, window, _ = await _guarded(
        org,
        namespace,
        content,
        lambda target: Instants("record", target[1], version=target[1]),
        stated_dates_only=False,
        started_s=started_s,
        now=now,
        rule=KEY_RULE,
    )
    return VersionsRead(answers, heads, bounds, window)


# How a list that passes a ceiling of one request asks for less.
_NARROW_LIST = "a prefix, an agent, a user or a session"


# When a page is left short, the next keys are judged this many times as many at once
# as the last, and this many times the keys the last walk left unlisted are walked. A
# run of keys a page does not list costs a number of statements that grows with the
# logarithm of the run up to `_READ_KEYS_MAX` keys, and by one naming and one read for
# each `_READ_KEYS_MAX` keys after.
_FURTHER_READ_GROWTH = 4
# The most keys a page names in one statement, judges at once and walks at once: above
# the first read of the largest page memory.list takes.
# not a setting: bounds the versions one walk holds in this process: under each name a
# key is held under, its newest versions down to its `VERSIONS_PER_KEY`-th one the request
# may read, at most `store.LIST_ROWS_MAX` rows, so twice that for a key the target and its
# shadow both hold
_READ_KEYS_MAX = 4096
# The most keys one page judges and does not list: as many as the largest page lists.
# A key the guards drop is not counted, so a dropped key moves no page's end.
# not a setting: bounds what one request reads of a scope whose keys it does not list
_UNLISTED_KEYS_MAX = 1000
# The most times one request reads a page whose runs read different erasure fences, or
# lost a version between its two statements. Two erasures may land during one page;
# while more keep landing, each reading would send the naming statement again, whose
# cost is the scope's.
# not a setting: bounds the scope-wide statements one request sends while erasures land
_PAGE_READINGS_MAX = 3


@dataclass(frozen=True, slots=True)
class PastPage:
    """One page of a list at another time."""

    # In key order: what each key the page lists answers, and each key the page covers
    # that a gap or a date that is not stated left out, without its row: the coverage
    # counts those. A page covers the keys after its position through the last one it
    # lists, and through the end of the scope when no key the list would list follows.
    # A key the guards dropped is not among them: it answers as a key that never existed.
    answers: dict[KeyId, KeyAnswer]
    # The keys the page lists, in key order: `limit` of them while more follow, or
    # fewer when the page ended at the keys it may judge without listing.
    listed: tuple[KeyId, ...]
    history: HistoryStart
    window: Window | None
    # The last key the page covers, which the next page continues after, when a key the
    # list would list follows the last one listed, or a key the page did not judge
    # follows the last one it may judge without listing. None when the list ended.
    position: KeyId | None
    # What the keys the page covers answer whose history holds no row the request may
    # read under the name of a head it may read (`heads_behind`), less the keys the page
    # judged: the coverage counts them.
    behind: tuple[KeyAnswer, ...] = ()
    # Every key the page judged, those the guards dropped too: each answers as a read of
    # that key does, so `heads_behind` does not count it again.
    judged: frozenset[KeyId] = frozenset()

    @property
    def more(self) -> bool:
        """Another page follows this one."""
        return self.position is not None

    def coverage(self, instants: Instants, namespace: str) -> Coverage:
        """What the page covers: its counts are of the entries listed and of the keys
        a gap left out."""
        listed = set(self.listed)
        counted = [
            answer
            for key, answer in self.answers.items()
            if key in listed or answer.gaps or answer.decision.date_not_stated
        ]
        counted += self.behind
        return _coverage(
            instants, namespace, counted, history=self.history, window=self.window, counted=True
        )


@dataclass(frozen=True, slots=True)
class _PageRead:
    """What the reads of one page share."""

    query: store.ScopeQuery
    instants: Instants
    stated_dates_only: bool
    rule: ReadRule
    started_s: int
    now: datetime


@dataclass(frozen=True, slots=True)
class _Judged:
    """Keys a page named, judged."""

    # In key order: what each key answers. They are the keys given, through the last
    # one walked when more of them passed the head check than were to be walked.
    answers: dict[KeyId, KeyAnswer]
    # The keys whose versions were read: those the head check did not drop.
    walked: int
    # The fence the erasure ledger held after these keys' content was read; None when
    # the head check dropped every key, so no ledger was read.
    fence: Fence | None
    window: Window | None
    # Where the namespace's retained history starts; None when it was not asked.
    history: HistoryStart | None


async def _named_after(page: _PageRead, after: KeyId | None, reach: int) -> list[store.ReducedKey]:
    """The first `reach` keys the page's scope held after `after`, in key order."""
    from server.core.ch import caller_shaped
    from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S

    with sequential_reads(), caller_shaped(narrow=_NARROW_LIST):
        return await store.keys_at(
            page.query,
            page.instants.record_ns,
            scope=request_scope(),
            after=after,
            limit=reach,
            since_s=page.started_s,
            margin_s=LEDGER_CLOCK_MARGIN_S,
            world=page.instants.world,
        )


async def _judged(
    page: _PageRead, named: Sequence[store.ReducedKey], walk: int, *, history: bool
) -> _Judged:
    """What each of `named` answers under the guards of a read of that key (`_guarded`)
    and the page's rule. The heads are read first: a key the head check drops answers
    as one that never existed whatever its versions hold, so its versions are not read.
    Of the other keys the first `walk` are walked, without their text, and the text is
    read only for the version each serves; the keys after the last one walked are left
    to a later call. With `history` the read also asks where the namespace's retained
    history starts. Under the Postgres authority, what its journal holds of the keys is
    read first (`store.journal_held`), so no version it lost is among their versions or
    bounds."""
    from server.core.ch import caller_shaped

    scope = request_scope()
    org, namespace, record_ns = page.query.org, page.query.namespace, page.instants.record_ns

    async def read_text(
        served: Sequence[tuple[KeyId, int]],
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        with sequential_reads(), caller_shaped(narrow=_NARROW_LIST):
            return await store.version_rows(org, namespace, served, scope=scope)

    ids = [r.key for r in named]
    held = await store.journal_held(org, namespace, ids)
    with sequential_reads(), caller_shaped(narrow=_NARROW_LIST):
        bounds, heads, registration = await bounds_and_heads(
            org, namespace, ids, record_ns, scope=scope, held=held
        )
        window = _window(registration, page.now)
        kept = [
            key
            for key in ids
            if held_by_name(heads.get(key, {}), bounds.get(key, {}), window, page.now)
        ]
        if len(kept) > walk:
            kept = kept[:walk]
            ids = ids[: ids.index(kept[-1]) + 1]
        # The walk reads no text: a page of keys with long histories would hold every
        # version's whole value in this process.
        versions = await store.versions_at(
            org, namespace, kept, record_ns, scope=scope, text=False, held=held
        )
        start = (
            await _history_start(org, namespace, record_ns, versions=versions.values())
            if history
            else None
        )
    content = _Content({key: key for key in ids}, versions, bounds, heads, registration)
    fence: Fence | None = None
    if kept:
        answers, _, fence = await _guarded(
            org,
            namespace,
            content,
            page.instants,
            stated_dates_only=page.stated_dates_only,
            started_s=page.started_s,
            now=page.now,
            rule=page.rule,
            read_text=read_text,
        )
    else:
        # Every key is dropped by its head: no ledger and no refusal is read.
        label = await label_scope.scope(org, [namespace])
        answers = {
            key: judge_names(
                key,
                [],
                bounds.get(key, {}),
                heads.get(key, {}),
                page.instants,
                window=window,
                fence=Fence(),
                label=label,
                stated_dates_only=page.stated_dates_only,
                now=page.now,
                rule=page.rule,
            )
            for key in ids
        }
    for r in named[: len(ids)]:
        answer = answers[r.key]
        if r.head_differs and not answer.dropped:
            # Judged over the versions read, not by the reduction: the page says so. A
            # key the guards dropped says nothing, as a key that never existed.
            answers[r.key] = replace(answer, gaps=answer.gaps | {"below_precision"})
    return _Judged(answers, len(kept), fence, window, start)


async def heads_behind(
    query: store.ScopeQuery,
    instants: Instants,
    *,
    window: Window | None,
    started_s: int,
    narrow: str,
    after: KeyId | None = None,
    up_to: KeyId | None = None,
    keeps: Callable[[Mapping[str, Any]], bool] | None = None,
    list_rule: tuple[tuple[str, ...], bool] | None,
    judged: Collection[KeyId] = (),
) -> tuple[KeyAnswer, ...]:
    """What the keys of `query`'s scope answer whose history holds no row the request may
    read under the name of a head it may read, each without a row: `pending`, as a read of
    that key answers (`head_verdict`), or `not_retained` under a window that has passed.
    `after` and `up_to` bound the keys to those one page covers, and `keeps` the heads to
    those whose label columns it keeps (`store.heads_behind`). With `list_rule`, the
    statuses a list serves about either time and its `stated_dates_only`, the answers also
    include the keys the page leaves out for a hidden version that decides at the bound,
    where a namespace without the hidden versions names the key (`store.HiddenKey`), judged
    as that namespace's list judges them (`judge_names` under the list's rule,
    `read_scope`): the head a read by key serves today (`served_head`), under the head check
    of its name (`head_verdict`), which answers before the label check, and beside a head
    that check serves, the head of the name whose answer the rule picks, or another name's
    head the history lacks (`_hidden_answering`). One counts once, where that check answers
    `pending` or `not_retained`.

    A list and a search name their keys from the history, so neither names a key whose
    history holds no such row under any name. Each counts these answers in its coverage,
    which then says that it may miss a key. A key in `judged`, which the caller named
    from its history under another name and judged as a read of that key does
    (`judge_names`), is left out: its answer, by the head that read serves, already
    stands for the key. The erasure fence is read after the heads, and only when one of
    them counts, and a key it drops is left out, as a key that never existed: one the
    list adds for a hidden deciding version by `Head.consolidated` too, one with no
    readable history row under the head's name by its identity alone, as in that
    namespace. `narrow` says how the caller asks for less when the statement passes a
    ceiling of one request."""
    from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S

    # The statement judges the window at the instant the answers do.
    now = utc_now()
    asked = None
    if list_rule is not None:
        days = None if window is None else window.days
        served, stated_dates_only = list_rule
        asked = store.Listed(instants.world, days, now, served, stated_dates_only)
    with sequential_reads(), caller_shaped(narrow=narrow):
        found = await store.heads_behind(
            query,
            instants.record_ns,
            scope=request_scope(),
            after=after,
            up_to=up_to,
            since_s=started_s,
            margin_s=LEDGER_CLOCK_MARGIN_S,
            keeps=keeps,
            listed=asked,
        )
    # Each head counted with the bounds of its name: None for a head the history holds
    # no readable row of under its name. A key the caller judged stands already.
    counted: list[tuple[KeyId, Head, KeyBounds | None]] = []
    for key, held in found.items():
        if key in judged:
            continue
        if not isinstance(held, store.HiddenKey):
            counted.append((key, held, None))
        elif (answering := _hidden_answering(held, instants.record_ns, window, now)) is not None:
            counted.append((key, *answering))
    if not counted:
        return ()
    fence = await _fence(query.org, query.namespace, started_s)
    label = await label_scope.scope(query.org, [query.namespace])
    answers = (
        judge(
            key,
            [],
            bounds,
            head,
            instants,
            window=window,
            fence=fence,
            label=label,
            stated_dates_only=False,
            now=now,
        )
        for key, head, bounds in counted
    )
    return tuple(answer for answer in answers if not answer.dropped)


# What the head check answers for a key the history is behind or the window removes,
# before the label check: what `heads_behind` counts.
_BEHIND = ("pending", "not_retained")


def _hidden_answering(
    held: store.HiddenKey, record_ns: int, window: Window | None, now: datetime
) -> tuple[Head, KeyBounds | None] | None:
    """The head, with its name's bounds, that a list counts a key it reads for a hidden
    deciding version by, once, as the list judges a key it names (`judge_names` under the
    list's rule): the head a read by key serves today where the head check answers for
    it, which then stands for the key. Where the check serves that head, the head of the
    name whose answer the rule picks (`_picked_name`) where the check answers for it, such
    as another name's head the window removes beside the name's version the request may
    read at the bound; else, or where no head is served today, another name's head above
    that name's history whose life began by the bound (`_began_by`), for which the list
    adds `pending`. None where none holds, or the check drops the head served today."""
    today = served_head(held.heads, now)
    if today is not None:
        name, head = today
        verdict = head_verdict(head, held.bounds.get(name), window, now)
        if verdict in _BEHIND:
            return head, held.bounds.get(name)
        if verdict == "drop":
            return None
        picked = _picked_name(held, window, now)
        picked_head, picked_bounds = held.heads[picked], held.bounds.get(picked)
        if head_verdict(picked_head, picked_bounds, window, now) in _BEHIND:
            return picked_head, picked_bounds
    for name, head in held.heads.items():
        bounds = held.bounds.get(name)
        if head_verdict(head, bounds, window, now) == "pending" and _began_by(head, record_ns):
            return head, bounds
    return None


def _picked_name(held: store.HiddenKey, window: Window | None, now: datetime) -> str:
    """Of the names of a key a list reads for a hidden deciding version, the one whose
    answer the list's rule picks (`_picked`), as the list judges a key it names, from what
    the heads statement reads of each: a name whose head the check serves where a version
    the request may read decides there and the rule finds it, first; then a name it does
    not answer as one that never existed, which a head the check drops or, under a head it
    serves, a deciding version the request may not read makes; then, under a head it
    serves, the version that decides there where the request may read it, and otherwise
    the newest version at or below the bound the request may read there; the first name
    in order on a tie. A name with no head the request may read answers as one that
    never existed."""

    def rank(name: str) -> tuple[bool, bool, int]:
        verdict = head_verdict(held.heads[name], held.bounds.get(name), window, now)
        served = verdict == "serve"
        newest = held.at_bound.get(name, 0)
        return (
            served and name in held.readable_decides,
            verdict != "drop" and not (served and name in held.hidden_decides),
            (held.decided.get(name, 0) if served else 0) or newest,
        )

    return max(sorted(held.heads), key=rank)


async def read_scope(
    query: store.ScopeQuery,
    instants: Instants,
    *,
    after: KeyId | None,
    limit: int,
    stated_dates_only: bool,
    served: tuple[str, ...],
    lists: Callable[[KeyAnswer], bool],
    keeps: Callable[[Mapping[str, Any]], bool] | None = None,
) -> PastPage:
    """One page of the keys `query` held at `instants`, in key order after `after`: the
    first `limit` keys that `lists` accepts, each judged by the guards of a read of that key
    under a list's rule, which serves the statuses `served` about either time and hides no
    version past its expiry, and whether another such key follows.

    A key the guards drop takes no place on the page: the page is the one a scope that
    never held it answers with. The statement that names the keys leaves out the users
    an erasure's fence holds; what the head check and the rest of the fence drop is
    known only once a key is read. So when the `limit` keys named first, and the one
    after them, leave the page short, the keys after them are named `_READ_KEYS_MAX`
    at a time and judged in runs that grow, until the page and the key after it are
    found or the scope ends.

    A key `lists` turns down is not listed, and the page judges at most
    `_UNLISTED_KEYS_MAX` of them: when a further key follows those, the page ends with
    the entries it found and the next page continues after the last key it judged. One
    request then reads a bounded part of a scope whose keys the world time or a filter
    leaves out. A page is never cut short for the time it took: a request past its
    deadline fails.

    A page answers under one erasure fence. Each run of keys reads the ledger after its
    own content, so a page of several runs may read a fence that holds an erasure the
    fence of an earlier run lacked. The page is then read again from `after`: no entry
    judged before an erasure the page has read is served, and a page that reads an
    erasure of the namespace answers as the first page of an erased namespace does. A
    page of one run reads the ledger once. A page is read at most `_PAGE_READINGS_MAX`
    times: when every reading met an erasure the reading before it lacked, the request
    is refused with a 503 the caller retries, since nothing else ends a request while
    erasures keep landing in the org.

    The keys are named from the history rows the request may read, so a key whose
    history holds none of those under any name is on no page, nor is a key whose version
    that decides at the bound is hidden under each name. One more statement reads the
    heads of those keys over the keys the page covers (`heads_behind`), of those `keeps`
    keeps: those the request may read whose name's history holds none of those rows, and
    those of the others the head check answers for before the label check. The page
    counts each as that check answers it, `pending` or `not_retained`, less the keys it
    judged: a key named from its other name's history answers by the head a read of it
    serves, once.

    Under the Postgres authority the page first waits at the barrier a read by key waits
    at (`_admit`), so a key whose write answered a moment ago is named. The statements
    run under the ceilings of a caller-shaped read: a scope that passes one is refused,
    never read in part. A store that fails fails the request."""
    rule = ReadRule(served, served, expiry_applies=False)
    page = _PageRead(query, instants, stated_dates_only, rule, int(time.time()), utc_now())
    await _admit(query.org, query.namespace)
    for _ in range(_PAGE_READINGS_MAX):
        answer = await _under_one_fence(page, after, limit, lists)
        if answer is not None:
            behind = await heads_behind(
                query,
                instants,
                window=answer.window,
                started_s=page.started_s,
                narrow=_NARROW_LIST,
                after=after,
                up_to=answer.position,
                keeps=keeps,
                list_rule=(served, page.stated_dates_only),
                judged=answer.judged,
            )
            return replace(answer, behind=behind)
    raise BackendUnavailableError(
        f"the erasure ledger changed during each of {_PAGE_READINGS_MAX} readings of the "
        "page; retry shortly",
        operation="erasure_ledger",
    )


async def _under_one_fence(
    page: _PageRead, after: KeyId | None, limit: int, lists: Callable[[KeyAnswer], bool]
) -> PastPage | None:
    """The page of `read_scope`, or None when a run of its keys read another erasure
    fence than the runs before it: the entries gathered were judged under a fence the
    ledger has since widened, and none of them is returned."""
    fence: Fence | None = None
    covered: dict[KeyId, KeyAnswer] = {}
    listed: list[KeyId] = []
    # The keys read after the last one listed: the page covers them when the scope ends
    # with them, and the next page does when it does not.
    beyond: dict[KeyId, KeyAnswer] = {}
    first: _Judged | None = None
    named: list[store.ReducedKey] = []
    ended = False
    position, reach, run, walk = after, limit + 1, limit + 1, limit + 1
    # The keys judged and not listed, and the last key judged that is not dropped.
    passed, last = 0, after
    judged: set[KeyId] = set()
    while True:
        if not named and not ended:
            # The statement's cost is the scope's, whatever it returns: past the first
            # read it names as many keys as one read may.
            named = await _named_after(page, position, reach)
            ended, reach = len(named) < reach, _READ_KEYS_MAX
        if not named and first is not None:
            break
        read = await _judged(page, named[:run], walk, history=first is None)
        if read.fence is not None:
            if fence is not None and read.fence != fence:
                return None
            fence = read.fence
        first = first or read
        history = first.history or HistoryStart()
        named = named[len(read.answers) :]
        listed_before, held = len(listed), 0
        judged.update(read.answers)
        for key, answer in read.answers.items():
            position = key
            if answer.dropped:
                continue
            held += 1
            if passed >= _UNLISTED_KEYS_MAX:
                # A key the scope holds follows the last one the page may leave out.
                return PastPage(
                    covered | beyond,
                    tuple(listed),
                    history,
                    first.window,
                    last,
                    judged=frozenset(judged),
                )
            if not lists(answer):
                passed, last = passed + 1, key
                if answer.gaps or answer.decision.date_not_stated:
                    # Kept for the page's counts alone, so without its row: a filter
                    # may turn down every key the page judges, each with its text.
                    beyond[key] = replace(answer, decision=replace(answer.decision, row=None))
                continue
            if len(listed) == limit:
                return PastPage(
                    covered,
                    tuple(listed),
                    history,
                    first.window,
                    listed[-1],
                    judged=frozenset(judged),
                )
            covered |= beyond
            beyond = {}
            covered[key] = answer
            listed.append(key)
            last = key
        # A fence over the whole namespace drops every key that follows.
        if (ended and not named) or (fence is not None and fence.whole):
            break
        run = min(run * _FURTHER_READ_GROWTH, _READ_KEYS_MAX)
        # Every key walked and not listed widens the next walk, whatever left it out:
        # the fence drops a key only after its versions are read. A walk reads no more
        # keys than the page may still judge, but past the keys the fence dropped.
        unlisted = read.walked - (len(listed) - listed_before)
        room = _UNLISTED_KEYS_MAX - passed + limit - len(listed) + 1
        fenced = read.walked - held
        walk = min(
            max(limit + 1 - len(listed), unlisted * _FURTHER_READ_GROWTH),
            max(room, fenced * _FURTHER_READ_GROWTH),
            _READ_KEYS_MAX,
        )
    return PastPage(
        covered | beyond, tuple(listed), history, first.window, None, judged=frozenset(judged)
    )


# How a search that passes a ceiling of one request asks for less.
NARROW_SEARCH = "an agent, a user, a session, a type or a tag"


@dataclass(frozen=True, slots=True)
class RankedRead:
    """The candidates of a search at another time that the guards serve."""

    # In rank order: what each served candidate answers, with its whole version row. A
    # refused text is among them, to be served as a hit with no text.
    served: dict[KeyId, KeyAnswer]
    # What the candidates a gap or an unstated date left out answer, without their rows:
    # the coverage counts them.
    left_out: tuple[KeyAnswer, ...]
    history: HistoryStart
    window: Window | None
    # The candidates the rule kept, served or not, less each one the guards then read
    # and dropped: a search's pool at the time asked.
    pool: int
    # The candidates whose answer the read accounts for: every one it judged, less a kept
    # one it neither served nor saw the guards drop (past `limit`, the block's per-key cap
    # or the places a refill fills), which counts as a key the search did not reach.
    judged: frozenset[KeyId] = frozenset()

    def coverage(
        self,
        instants: Instants,
        namespace: str,
        *,
        searched: Sequence[Kind],
        cut: bool,
        shared: SharedSet,
        shared_cut: bool,
    ) -> Coverage:
        """What the search covers: its counts are of the hits and of the candidates a
        gap left out, and `shared` is what it holds of the namespace's shared copies.
        `cut` says own rows may be missing, `shared_cut` shared copies."""
        return _coverage(
            instants,
            namespace,
            [*self.served.values(), *self.left_out],
            history=self.history,
            window=self.window,
            counted=True,
            searched=searched,
            cut=cut,
            shared=shared,
            shared_cut=shared_cut,
        )


def _by_meaning(answer: KeyAnswer, rows: Sequence[MemoryRow]) -> bool:
    """Whether a search may return the key by vector or by words: never one deleted
    since the version it matched, one that is `high` in any version, or one a
    consolidation wrote into, whose text may quote rows removed since, judged over `rows`,
    the versions read that a check of the key as a whole judges (`_judged_whole`)."""
    return (
        not answer.high
        and answer.since != "deleted"
        and not any(_CONSOLIDATED in r.tags for r in rows)
    )


# Names the keys a search serves, in the order it serves them, from the candidates the
# rule kept: each key with the version judged, read without its text, in rank order.
Choose = Callable[[Sequence[tuple[KeyId, MemoryRow]]], Sequence[KeyId]]


async def read_ranked(
    org: str,
    namespace: str,
    instants: Instants,
    ranked: Sequence[tuple[KeyId, str]],
    *,
    limit: int,
    stated_dates_only: bool,
    rule: ReadRule,
    matches: Callable[[MemoryRow], bool],
    choose: Choose | None = None,
    horizon_s: int | None,
) -> RankedRead:
    """The first `limit` of `ranked`, a search's candidates in rank order, each a key
    with the content hash of the version a leg matched, that the guards of a read of
    that key serve (`_guarded`: the head check, the retention window, the erasure fence,
    the rule and the refusal probe).

    The candidates' versions are read without text and judged by `rule`. A candidate is
    kept when the rule answers `value` with a version of the matched hash, a search may
    return it by meaning (`_by_meaning`) and `matches`, the search's content filters,
    accepts that version. `choose` names, of the kept candidates, the keys to serve and
    their order, of which the first `limit` are chosen; without it they are the kept
    candidates in rank order. The text is read for the chosen candidates alone, before
    the fence and the probe judge them: a kept candidate that is not chosen costs no
    statement. A candidate a gap or an unstated date left out is counted, without its
    row.

    A chosen candidate the guards then drop (the fence hides it, or its version has
    left the history since the walk) gives its place to the next kept candidate in the
    same order: the guards read, once, the next `limit` of them that the fence already
    read does not hide, and the first that pass fill the places left. A refused text
    is not dropped: it is served with no text. A search whose chosen candidates all
    pass sends no further statement.

    `horizon_s` is the second the search's set tested the retention window of the readable
    heads today at, None where it tested none (`store.past_time_search.AsOfSet.due_by_s`).
    A head only falls due as time passes, so the set left out no key the head check counts
    `retention_window` at or before that second. Read at a later second with a window in
    force, the search is refused with `search_outlived_horizon`, which depends on the time,
    the caller's labels and the namespace's window alone, so no gap count depends on a
    version the caller may not read. It takes no default, so no caller that ranks an as-of
    set skips the refusal by leaving it out. The set of a caller with nothing to leave out
    reads no head today, so it is None there, though that set tests its deletes at the
    same second: read past it, a delete that falls due after it still ends its key, so the
    search may miss that key's `retention_window` count, which depends on no version the
    caller may not read.

    The caller has waited at the Postgres authority's barrier, and what the authority's
    journal holds of the candidates is read first (`store.journal_held`), so no version it
    lost is among their versions or bounds. The statements run under the ceilings of a
    caller-shaped read. A store or a ledger that fails fails the request."""
    started_s, now = int(time.time()), utc_now()
    scope = request_scope()
    record_ns = instants.record_ns
    matched = dict(ranked)

    async def read_text(served: Sequence[tuple[KeyId, int]]) -> dict[tuple[KeyId, int], MemoryRow]:
        with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
            return await store.version_rows(org, namespace, served, scope=scope)

    held = await store.journal_held(org, namespace, list(matched))
    with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
        bounds, heads, registration = await bounds_and_heads(
            org, namespace, list(matched), record_ns, scope=scope, held=held
        )
        window = _window(registration, now)
        if horizon_s is not None and window is not None and int(now.timestamp()) > horizon_s:
            raise BackendUnavailableError(
                "the search read its candidates after the second its set judged the "
                "retention window at; nothing was served, so resend the search",
                reason="search_outlived_horizon",
                retry_after_s=1,
                retryable=True,
            )
        walked = [
            key
            for key in matched
            if held_by_name(heads.get(key, {}), bounds.get(key, {}), window, now)
        ]
        versions = await store.versions_at(
            org, namespace, walked, record_ns, scope=scope, text=False, held=held
        )
        history = await _history_start(org, namespace, record_ns, versions=versions.values())

    label = await label_scope.scope(org, [namespace])
    admits = partial(_admits, label)

    def kept(key: KeyId, answer: KeyAnswer) -> bool:
        row = answer.row
        return (
            answer.verdict == "value"
            and row is not None
            and str(row.content_sha256) == matched[key]
            and _by_meaning(answer, _judged_whole(versions.get(key, []), admits))
            and matches(row)
        )

    candidates: list[tuple[KeyId, MemoryRow]] = []
    counted: list[KeyId] = []
    for key in matched:
        answer = judge_names(
            key,
            versions.get(key, []),
            bounds.get(key, {}),
            heads.get(key, {}),
            instants,
            window=window,
            fence=Fence(),
            label=label,
            stated_dates_only=stated_dates_only,
            now=now,
            rule=rule,
        )
        row = answer.row
        if row is not None and kept(key, answer):
            candidates.append((key, row))
        elif not answer.dropped and (answer.gaps or answer.decision.date_not_stated):
            counted.append(key)
    order = list(choose(candidates) if choose else [key for key, _ in candidates])
    chosen = order[:limit]

    async def guarded(keys: Iterable[KeyId]) -> tuple[dict[KeyId, KeyAnswer], Fence]:
        content = _Content({key: key for key in keys}, versions, bounds, heads, registration)
        answers, _, fence = await _guarded(
            org,
            namespace,
            content,
            instants,
            stated_dates_only=stated_dates_only,
            started_s=started_s,
            now=now,
            rule=rule,
            read_text=read_text,
        )
        return answers, fence

    answers, fence = await guarded((*chosen, *counted))
    served = {key: answers[key] for key in chosen if kept(key, answers[key])}
    dropped = len(chosen) - len(served)
    gone = {key for key in chosen if answers[key].dropped}
    # One further read, of at most `limit` candidates, bounds the statements of a
    # request whatever an erasure reaches; its ledger is read after its own text. It
    # names no candidate the fence of the first read hides: under a fence over the
    # whole namespace that is every one, and nothing is read.
    rest = (
        key for key in order[limit:] if not fence.drops_read(versions.get(key, []), key, admits)
    )
    if dropped and (further := list(islice(rest, limit))):
        refill, _ = await guarded(further)
        passed = [key for key in further if kept(key, refill[key])]
        dropped += len(further) - len(passed)
        served |= {key: refill[key] for key in passed[: limit - len(served)]}
        gone |= {key for key in further if refill[key].dropped}
    left_out = tuple(
        replace(answer, decision=replace(answer.decision, row=None))
        for key in counted
        if not (answer := answers[key]).dropped
    )
    unreached = {key for key, _ in candidates} - set(served) - gone
    return RankedRead(
        served,
        left_out,
        history,
        window,
        len(candidates) - dropped,
        judged=frozenset(matched) - unreached,
    )


# A key under one name: the namespace a version is stored under (the target or a shadow)
# and the key there, which `memory.history` judges apart (`ByName`).
NamedKey = tuple[str, KeyId]


@dataclass(frozen=True, slots=True)
class HistoryGuard:
    """What `memory.history` withholds, so that it lists a revision, a delete aside,
    only where a read of that exact version would serve it or answer with its marker,
    and returns its text only where that read would."""

    memory_key: str
    # Keys under a name no version of which is listed there: the erasure fence drops the
    # key, or `head_verdict` answers anything but `serve` under that name, or under the
    # name of the head a read by key serves (`pending` too: the version the history lacks
    # may withhold those below).
    hidden: frozenset[NamedKey]
    # Per key under a name, the newest version an expiry anonymized under any name whose
    # head the request may read, with its redaction time (`key_wide`).
    anonymized: dict[NamedKey, tuple[int, datetime | None]]
    # The (memory_id, version) of each revision whose text matches a deletion.
    refused_rows: frozenset[tuple[str, int]]
    # The (memory_id, version) of each revision the retention window has removed
    # (`aged_out`): an earlier life of a key whose current life the window keeps.
    aged: frozenset[tuple[str, int]] = frozenset()
    # Per key under a name with a head there, when its current life began: the head's
    # `created_at`, which every version of that life carries.
    life_began: Mapping[NamedKey, datetime] = field(default_factory=dict)
    # Keys under a name a version of which is labelled `high`, under any name of the key
    # whose head the request may read (`key_wide`).
    high: frozenset[NamedKey] = frozenset()

    def _key(self, r: HistoryVersion) -> NamedKey:
        return r.namespace, (r.agent, r.user_id, r.session_id, self.memory_key)

    def high_key(self, r: HistoryVersion) -> bool:
        """A version of `r`'s key is labelled `high`: a revision of it listed without
        its text is listed without its people tags (`curation.history_row`)."""
        return self._key(r) in self.high

    def _marker(self, r: HistoryVersion) -> tuple[int, datetime | None] | None:
        mark = self.anonymized.get(self._key(r))
        return mark if mark is not None and r.version <= mark[0] else None

    def hides(self, r: HistoryVersion) -> bool:
        """The revision is not listed: nothing of it is returned, probed or audited."""
        return self._key(r) in self.hidden or (r.memory_id, r.version) in self.aged

    def refused(self, r: HistoryVersion) -> bool:
        return (r.memory_id, r.version) in self.refused_rows

    def withholds(self, r: HistoryVersion) -> bool:
        return self._marker(r) is not None or self.refused(r)

    def redacted_at(self, r: HistoryVersion) -> Any:
        mark = self._marker(r)
        return r.redacted_at or (mark[1] if mark else None)

    def redaction_reason(self, r: HistoryVersion) -> str:
        """`r`'s own reason, else the expiry's marker alone on a version an anonymized one
        redacts. The reason a version an expiry stamped stores starts with the marker,
        `expired:anonymize`; what follows it is its write's `expire_reason`, which may be
        copied text, so only a version that stores that reason names it."""
        if r.redaction_reason:
            return str(r.redaction_reason)
        return ANONYMIZED_REASON if self._marker(r) is not None else ""


async def history_guard(
    org: str, namespace: str, memory_key: str, rows: Sequence[HistoryVersion], started_s: int
) -> HistoryGuard:
    """The guards of a read by exact version, for the versions `memory.history` lists:
    the erasure fence and the head check per key under each name (`head_verdict`, the
    test a read by key applies), the retention window per version (`aged_out`,
    likewise), the newest anonymized version, the refusal probe on each text that would
    be returned, when each key's current life began under each name, and the keys with a
    version labelled `high`. A version is judged by its own name's head and bounds
    (`ByName`), which carry the key's facts across its readable names (`key_wide`), and
    every name of a key is hidden where the name of the head a read by key serves is
    (`_history_heads`)."""
    if not rows:
        return HistoryGuard(memory_key, frozenset(), {}, frozenset())
    by_key: dict[KeyId, list[HistoryVersion]] = {}
    for r in rows:
        by_key.setdefault((r.agent, r.user_id, r.session_id, memory_key), []).append(r)
    read = await _history_heads(org, namespace, by_key, max(r.version for r in rows), started_s)
    aged = frozenset(
        (r.memory_id, r.version) for r in rows if aged_out(r.created_at, read.window, read.now)
    )
    # The marker's time is read with the bounds: a page of a period, or one a cursor
    # continues, may start below the anonymized version.
    anonymized = {
        (name, key): (bound.anonymized_through, bound.anonymized_at)
        for key, of_key in read.bounds.items()
        for name, bound in of_key.items()
        if bound.anonymized_through is not None
    }
    began = {
        (name, key): as_aware_utc(head.created_at)
        for key, of_key in read.heads.items()
        for name, head in of_key.items()
    }
    high = frozenset(
        (name, key)
        for key, of_key in read.bounds.items()
        for name, bound in of_key.items()
        if bound.high
    )
    guard = HistoryGuard(memory_key, read.hidden, anonymized, frozenset(), aged, began, high)
    # A version at or below its key's newest delete is retained history of a deleted
    # key: only an erasure's refusal withholds it.
    groups: dict[tuple[str, bool], list[HistoryVersion]] = {}
    for key, versions in by_key.items():
        for r in versions:
            if guard.hides(r) or not r.value or r.redacted_at is not None or guard.withholds(r):
                continue
            held = read.bounds.get(key, {}).get(r.namespace)
            last_delete = None if held is None else held.last_delete
            retained = last_delete is not None and r.version <= last_delete
            groups.setdefault((r.user_id, retained), []).append(r)
    refused: set[tuple[str, int]] = set()
    for (user_id, erasure_only), members in groups.items():
        values = [read_memory_value(r.value) for r in members]
        for i in await refused_texts(org, namespace, user_id, values, erasure_only=erasure_only):
            refused.add((members[i].memory_id, members[i].version))
    return replace(guard, refused_rows=frozenset(refused))


@dataclass(frozen=True, slots=True)
class KeyLife:
    """What `memory.history` lists of a key: the versions written since its current life
    began (its head's `created_at`), with no text at or below the newest version an
    expiry anonymized (None for none); `high` when a version of the key is labelled
    `high`, so the history audits each text it serves of the key. Both hold across the
    key's names whose head the request may read (`key_wide`)."""

    began: datetime
    anonymized_through: int | None
    high: bool


async def served_lives(
    org: str, namespace: str, ids: Sequence[KeyId], started_s: int
) -> dict[KeyId, KeyLife]:
    """The current life of each key of `ids` that `memory.history` lists, under the guards
    `history_guard` applies (`_history_heads`): the head a read by key serves
    (`served_head`), where the erasure fence keeps the key and the head check serves that
    head's name, with the key's facts across its readable names (`key_wide`). A key with
    no such head is absent. No row is read, so the fence judges a key by its identity
    alone, which tells no consolidated version apart: for the extractor's keys, which
    hold none."""
    if not ids:
        return {}
    read = await _history_heads(org, namespace, dict.fromkeys(ids, ()), 0, started_s)
    out: dict[KeyId, KeyLife] = {}
    for key, of_key in read.heads.items():
        picked = served_head(of_key, read.now)
        if picked is None or (picked[0], key) in read.hidden:
            continue
        name, head = picked
        # `serve` holds only for a name the history holds a version under, so its bounds
        # are read.
        bound = read.bounds[key][name]
        out[key] = KeyLife(as_aware_utc(head.created_at), bound.anonymized_through, bound.high)
    return out


@dataclass(frozen=True, slots=True)
class _HistoryHeads:
    """The bounds and heads of a set of keys under each name, the retention window at
    `now`, and the keys under a name no version of which `memory.history` lists there
    (`hidden`)."""

    now: datetime
    bounds: Mapping[KeyId, ByName[KeyBounds]]
    heads: Mapping[KeyId, ByName[Head]]
    window: Window | None
    hidden: frozenset[NamedKey]


async def _history_heads(
    org: str,
    namespace: str,
    rows: Mapping[KeyId, Sequence[HistoryVersion]],
    record_ns: int,
    started_s: int,
) -> _HistoryHeads:
    """The bounds and heads of the keys of `rows` (each with the history rows read of it,
    none when no row is read) at the record bound `record_ns`, read in the request's scope
    with sequential consistency, each name's bounds with the key's facts across its
    readable names (`key_wide`), and the keys under a name hidden from `memory.history`:
    the erasure fence of the read started at `started_s` drops them, or the head check
    does not serve them under that name (`head_verdict`; `pending` too: the version the
    history lacks may withhold those below), a name with no head of the key included.
    Where the head check does not serve the name of the head a read by key serves
    (`served_head`), every name of the key is hidden, as a read by key at a bound answers
    as that name does (`judge_names`)."""
    now = utc_now()
    scope = request_scope()
    with sequential_reads():
        bounds, heads, registration = await bounds_and_heads(
            org, namespace, list(rows), record_ns, scope=scope
        )
    window = _window(registration, now)
    fence = await _fence(org, namespace, started_s)
    hidden: set[NamedKey] = set()
    for key, of_key in rows.items():
        named_heads, named_bounds = heads.get(key, {}), bounds.get(key, {})
        serves = {
            name: head_verdict(named_heads.get(name), named_bounds.get(name), window, now)
            == "serve"
            for name in {*named_bounds, *named_heads, *(r.namespace for r in of_key)}
        }
        # The name of the head a read by key serves decides for every name: where its
        # history is not served, no version of the key under another name is listed.
        gate = served_head(named_heads, now)
        whole = fence.drops(of_key, key) or (gate is not None and not serves[gate[0]])
        hidden |= {(name, key) for name, served in serves.items() if whole or not served}
    return _HistoryHeads(now, bounds, heads, window, frozenset(hidden))


async def refused_texts(
    org: str, namespace: str, user_id: str, values: Sequence[Any], *, erasure_only: bool
) -> set[int]:
    """The positions of `values` that the refusal policy of the user's scope matches, each
    value its own probe and every probe matched in one batch (`refusal_store.refused_each`).
    `erasure_only` matches only what an erasure refused."""
    if not values:
        return set()
    matched = await refusal_store.refused_each(
        get_client(), (org, namespace, user_id), values, erasure_only=erasure_only
    )
    return {at for at, hit in enumerate(matched) if hit}


# -- shared copies ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SharedCopy:
    """A shared copy a read at a record bound may serve, before its text is read."""

    memory_key: str
    # The version that was current at the bound.
    version: int
    # `deleted`: the copy was demoted since. A demote records no request to remove
    # content, so the copy is served and marked.
    since: Since
    superseded_at: datetime | None


@dataclass(frozen=True, slots=True)
class SharedSet:
    """The shared copies of a namespace at a record bound, with no text read, and what
    the history of shared copies cannot answer for there."""

    # By key.
    copies: dict[str, SharedCopy] = field(default_factory=dict)
    # The oldest version stamp the history holds in the namespace; 0 when it holds none.
    oldest: int = 0
    # The time asked is before that version, or the history holds none while the
    # namespace shares a copy: no copy is served.
    before_history: bool = False
    # The live copies written at or before the time asked that the history does not
    # hold: written before the history began and unchanged since.
    predate: int = 0
    # The copies whose current row the history does not hold yet.
    pending: int = 0

    @property
    def retained_from(self) -> datetime | None:
        """When the oldest version the history holds was recorded; None for none."""
        return bound_time(self.oldest) if self.oldest else None

    def kind(self) -> KindCoverage:
        return kind_coverage("shared", retained_from=self.retained_from)

    def gaps(self) -> list[Gap]:
        """`before_retained_history`, for the whole kind or with the number of copies
        that predate the history, and `pending` with its number."""
        gaps: list[Gap] = []
        if self.before_history:
            gaps.append(Gap(kind="shared", reason="before_retained_history"))
        elif self.predate:
            gaps.append(Gap(kind="shared", reason="before_retained_history", count=self.predate))
        if self.pending:
            gaps.append(Gap(kind="shared", reason="pending", count=self.pending))
        return gaps


def judge_shared(
    keys: Sequence[store.SharedKey], heads: Mapping[str, tuple[int, bool]], record_ns: int
) -> SharedSet:
    """The shared copies at `record_ns`, from the history's row of each key (`keys`)
    and the current row of each key (`heads`: its version, and whether it is retired).

    A key is served when the history holds a row of it at or below the bound, that row
    is not a demote's, and the head check passes. The head check serves nothing for a
    key with no current row (the copy was deleted), for a current row that is retired
    where the history's row at that version is not (an erasure stamped it in place), and
    for a current row the history's newest row is not; each is absent and uncounted. A
    current row above the history's newest is counted as `pending`. That count stays
    after an erasure removed a later version of the key: the erased version's current
    row, retired in place, is above the history's newest row as a demote the history has
    not received is, and `heads` cannot tell the two apart. The copy of the bound stays
    unserved and counted, which errs toward an answer that says it may be incomplete;
    telling them apart would need a mark the erasure writes.

    A key the history's rows do not share at the bound is counted as `pending` too when
    its current row is live and above the history's newest, and that newest is at or
    below the bound: the rows the history lacks may hold a promote at or below the
    bound. A history that holds a row of the key above the bound holds every row below
    it. A retired current row of such a key is not counted: an erasure stamps the
    current row in place and deletes its row from the history, which leaves this state
    for good.

    A time before the history's first row in the namespace serves nothing, and so does
    an empty history beside a live copy. After it, a live copy at or below the bound
    that the history holds no row of was written before the history began: it is
    counted and not served, since text is read from the history alone."""
    live = {key: version for key, (version, retired) in heads.items() if not retired}
    if not keys:
        return SharedSet(before_history=bool(live))
    oldest = min(k.first for k in keys)
    if record_ns < oldest:
        return SharedSet(oldest=oldest, before_history=True)
    held = {k.memory_key for k in keys}
    unheld = [version for key, version in live.items() if key not in held]
    predate = sum(version <= record_ns for version in unheld)
    pending = len(unheld) - predate
    copies: dict[str, SharedCopy] = {}
    for k in keys:
        head = heads.get(k.memory_key)
        if head is None:
            continue
        version, retired = head
        if not k.at_k:
            continue
        if k.retired_at_k:
            if not retired and version > k.newest and k.newest == k.at_k:
                pending += 1
        elif version > k.newest:
            pending += 1
        elif version == k.newest and retired == k.retired_now:
            since: Since = (
                "current" if k.at_k == k.newest else "deleted" if k.retired_now else "changed"
            )
            copies[k.memory_key] = SharedCopy(
                k.memory_key,
                k.at_k,
                since,
                version_time(k.next_after) if k.next_after else None,
            )
    return SharedSet(copies, oldest, False, predate, pending)


async def shared_at_each(
    org: str, namespace: str, record_bounds: Sequence[int], prefix: str = ""
) -> list[SharedSet]:
    """The namespace's shared copies at each of `record_bounds` (`judge_shared`), read
    with no text: the history's row of each key at each bound, then the current row of
    each key, which no bound narrows and one statement reads for them all. With
    `prefix`, only the keys that start with it are read and judged, so the gaps count
    no other copy. A shared copy lies under no user, so a caller whose read scope is
    narrowed to a user or a session reads none, as with no time field. A store that
    fails fails the request."""
    if not row_in_read_scope(request_scope(), *_SHARED_IDENTITY):
        return [SharedSet() for _ in record_bounds]
    with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
        keys = [await store.shared_keys(org, namespace, bound, prefix) for bound in record_bounds]
        heads = await store.shared_heads(org, namespace, prefix)
    return [
        judge_shared(found, heads, bound) for found, bound in zip(keys, record_bounds, strict=True)
    ]


async def shared_at(org: str, namespace: str, record_ns: int, prefix: str = "") -> SharedSet:
    """The namespace's shared copies under `prefix` at `record_ns` (`shared_at_each`)."""
    return (await shared_at_each(org, namespace, [record_ns], prefix))[0]


async def shared_fenced(org: str, namespace: str, started_s: int) -> bool:
    """Whether an erasure that was unfinished when the read started, or has finished
    since, may reach the namespace's shared copies. Any that may reach the namespace
    does: a copy is tied to its users through `promoted_from`, and through summaries
    that only the saga resolves, so a user's erasure may remove any copy. A ledger that
    cannot be read fails the request."""
    fence = await _fence(org, namespace, started_s)
    return fence.whole or bool(fence.users)


@dataclass(frozen=True, slots=True)
class SharedServed:
    """A shared copy as a read at a record bound serves it."""

    copy: SharedCopy
    # The row of the history of shared copies, every column.
    row: dict[str, Any]
    # The text matches a deletion and is not served.
    refused: bool = False


async def _shared_refused(
    org: str, namespace: str, rows: Mapping[str, tuple[SharedCopy, dict[str, Any]]]
) -> set[str]:
    """The keys of `rows` whose text is not served: it matches a refusal, by the
    read-only digest probe, or the copy's `promoted_from` proves no source user. A copy
    is probed in the scope of each user its `promoted_from` may name, as a promotion
    is; with no user proved there is no scope to probe, and a refusal recorded under a
    user could match the text, so the copy is withheld, as a write treats a source it
    cannot prove. A copy demoted since is retained history, which only an erasure's
    refusal withholds, as a retirement is judged. A group that matches is probed a copy
    at a time."""
    from server.core.hashing import served_row_value
    from server.memory.domain.promotion_source import promotion_users

    groups: dict[tuple[str, bool], list[str]] = {}
    refused: set[str] = set()
    for key, (copy, row) in rows.items():
        users = promotion_users(list(row.get("promoted_from") or []), org, namespace)
        if users is None:
            refused.add(key)
            continue
        for user in sorted(users):
            groups.setdefault((user or "-", copy.since == "deleted"), []).append(key)
    ch = get_client()

    async def matches(user: str, erasure_only: bool, keys: Sequence[str]) -> bool:
        return await refusal_store.refused_values(
            ch,
            (org, namespace, user),
            [served_row_value(rows[key][1]) for key in keys],
            erasure_only=erasure_only,
        )

    for (user, erasure_only), keys in groups.items():
        left = [key for key in keys if key not in refused]
        if not left or not await matches(user, erasure_only, left):
            continue
        for key in left:
            if len(left) == 1 or await matches(user, erasure_only, [key]):
                refused.add(key)
    return refused


async def serve_shared(
    org: str, namespace: str, copies: Sequence[SharedCopy], started_s: int, *, limit: int
) -> dict[str, SharedServed] | None:
    """The first `limit` of `copies` the history serves, with their text, as the guards
    of a read of the past serve them, by key and in the order given; None when the
    erasure fence hides every shared copy of the namespace.

    The text is read from the history of shared copies alone. A copy the history no
    longer holds, and one whose value a redaction scrubbed, is absent and takes none of
    the `limit` places: the statement that reads the text passes it. The ledger is
    read after the content statement, so an erasure that started during it is seen. A
    text that matches a refusal is served as a marker with no text. Nothing is
    written: no touch, no credit, no stored answer. A store, a ledger or a probe that
    fails fails the request."""
    with sequential_reads(), caller_shaped(narrow=NARROW_SEARCH):
        rows = await store.shared_rows(
            org, namespace, [(c.memory_key, c.version) for c in copies], limit
        )
    if await shared_fenced(org, namespace, started_s):
        return None
    held = {
        c.memory_key: (c, row)
        for c in copies
        if (row := rows.get((c.memory_key, c.version))) is not None
    }
    refused = await _shared_refused(org, namespace, held) if held else set()
    return {key: SharedServed(copy, row, key in refused) for key, (copy, row) in held.items()}


@dataclass(frozen=True, slots=True)
class SharedVersions:
    """What named versions of a namespace's shared copies answer now."""

    # By (key, version): the copies served. A version the guards hide is absent.
    served: dict[tuple[str, int], SharedServed] = field(default_factory=dict)
    # The (key, version) pairs asked that the history of shared copies holds.
    held: frozenset[tuple[str, int]] = frozenset()
    # The current row of each key asked: its version, and whether it is retired.
    heads: dict[str, tuple[int, bool]] = field(default_factory=dict)
    # By key: the lowest version the read names of a key that holds more versions than
    # it names. A version below it may be held and not named.
    cut: dict[str, int] = field(default_factory=dict)


async def shared_versions_served(
    org: str, namespace: str, asked: Sequence[tuple[str, int]], started_s: int
) -> SharedVersions:
    """The shared copies of the namespace at exactly the versions named, each a key and
    a version of its copy, as a read at that record bound serves them: under the head
    check of `judge_shared`, and the fence and the probe of `serve_shared`. A version
    the history of shared copies does not hold, a demote's row, and a copy those
    guards hide are not served, as a version that never existed. A caller whose read
    scope is narrowed to a user or a session reads none. A fence over the shared copies
    serves none and hides the current rows, and still names the versions the history
    holds (`held`): a caller that took a fenced version for one the history never held
    would answer it with another text. Nothing is written. A store, a ledger or a probe
    that fails fails the request."""
    asked = list(dict.fromkeys(asked))
    if not asked or not row_in_read_scope(request_scope(), *_SHARED_IDENTITY):
        return SharedVersions()
    keys = list(dict.fromkeys(key for key, _ in asked))
    with sequential_reads():
        ladder, cut = await store.shared_ladder(org, namespace, keys)
        heads = await store.shared_heads(org, namespace, keys=list(ladder)) if ladder else {}
    held = frozenset(
        (key, version)
        for key, version in asked
        if any(v == version for v, _ in ladder.get(key, []))
    )
    if not held:
        return SharedVersions(cut=cut)
    # One round serves at most one version of a key: the served set is by key.
    rounds: list[dict[str, SharedCopy]] = [{}]
    for key, version in asked:
        if (key, version) not in held:
            continue
        judged = judge_shared(
            [store.shared_key_at(key, ladder[key], version)],
            {key: heads[key]} if key in heads else {},
            version,
        )
        copy = judged.copies.get(key)
        if copy is None:
            continue
        free = next((r for r in rounds if key not in r), None)
        if free is None:
            free = {}
            rounds.append(free)
        free[key] = copy
    out: dict[tuple[str, int], SharedServed] = {}
    for copies in rounds:
        # The first round reads the ledger whatever it serves: a fence hides every
        # copy and the current rows too.
        served = await serve_shared(
            org, namespace, list(copies.values()), started_s, limit=max(len(copies), 1)
        )
        if served is None:
            return SharedVersions(held=held, cut=cut)
        out |= {(key, found.copy.version): found for key, found in served.items()}
    return SharedVersions(out, held, heads, cut)


def _not_searched(kinds: Sequence[Kind]) -> list[KindCoverage]:
    return [KindCoverage(kind=kind, level="none", reason=_NOT_SEARCHED) for kind in kinds]


def shared_coverage(
    instants: Instants,
    namespace: str,
    shared: SharedSet,
    *,
    searched: Sequence[Kind],
    cut: bool,
) -> Coverage:
    """What a search of the namespace's shared copies alone covers: the kind with where
    its history starts and its gaps, `pending` while the time asked is not settled and
    `cut` when candidates may be missing. A shared copy has no validity columns: it is
    judged by the record time alone and counted under no basis."""
    gaps = shared.gaps()
    if not instants.settled and not shared.pending:
        gaps.append(Gap(kind="shared", reason="pending"))
    if cut:
        gaps.append(Gap(kind="shared", reason="cut"))
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[shared.kind(), *_not_searched(searched)],
        gaps=gaps,
        todays=["ranking", "vectors", "access"],
        retention_days=None,
        searched=True,
    )
