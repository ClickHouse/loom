"""A read of memory at a past record time or about a world time.

`read_keys` answers a set of keys of one namespace from their version history
(`server.memory.store.past_time`) with the rule every read of the past applies
(`server.memory.domain.past_time.decide`), and states what the answer covers. Four checks
keep content that is gone from coming back: the head check (`head_verdict`: a key with
no head, an erasure stamped on the head in place, a retention window that has passed,
a `high` key past its expiry) with the window's test of each version (`aged_out`),
the erasure fence (an erasure still running, or just finished), the refusal probe (a
text its writer deleted) and the label check (a key that is `high` in any version is
`high` in every one). `memory.history` applies the same checks to the versions it
lists (`history_guard`). `read_scope` answers one page of a namespace's keys the same
way: one statement names the page's keys in key order, and the keys are then read as
`read_keys` reads them, under the caller-shaped row limit, so a scope too large to read
is refused before it is read.

With ClickHouse alone, a read that serves a key under the identity asked sends three
statements: the versions, the bounds with the heads and the namespace's directory row,
and the erasure ledger with the sizes of the refusal probe; and a fourth, the probe's
digest match, when the refusal scope of the key's user holds a deletion. A read of
keys under more than eight users first asks which of them hold a deletion, in one
statement, and reads the sizes of those users' scopes, eight a statement.
The digest match is one statement while its candidates fit one bound parameter
(`server.core.ch_params.chunks`: 64 KiB, about 780 candidates). Which lengths and
anchors of the refusal scope make candidates, and when an anchor lookup or a passage
lookup follows, is the probe's own rule (`server.memory.store.refusals`): a long served
text in a scope that holds deletions may send more statements. Under the Postgres
memory authority the heads and the refusal probe are the authority's own statements:
the heads are read apart from the bounds, the ledger alone, and the probe matches its
candidates in Postgres.

A read of the past writes nothing: no touch, no recall count, no usage event.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from server.core import pg
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.core.past_time import (
    Coverage,
    Gap,
    GapReason,
    Instants,
    Kind,
    KindCoverage,
    ValidBasis,
    bound_time,
    build_coverage,
    resolve_instants,
)
from server.identity.app.request_scope import request_scope
from server.memory.domain.past_time import Decision, Verdict, decide
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store import history as history_store
from server.memory.store import past_time as store
from server.memory.store import refusals as refusal_store
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import Head, KeyBounds, KeyId, Registration
from server.memory.store.refusals import ReadProbe
from server.memory.store.rows import MemoryRow, parse_memory_value, version_time
from server.settings import settings

Since = Literal["current", "changed", "deleted"]
# The tag a consolidation leaves on the row it writes from several users' rows.
_CONSOLIDATED = "consolidated"
_BASES = ("stated", "anchor", "first_write")


def instants_of(
    op: str,
    *,
    known_as_of: datetime | None,
    as_of: datetime | None,
    version: int | None = None,
    stated_dates_only: bool = False,
    todays: dict[str, Any] | None = None,
) -> Instants | None:
    """The instants a point read is asked at, or None for a read with no time field.
    `todays` names the arguments only today's state answers and their values: any that
    is set beside a time field is refused, and so is `stated_dates_only` without one."""
    instants = resolve_instants(
        known_as_of=known_as_of, as_of=as_of, version=version, now=utc_now()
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

    def drops(self, rows: Sequence[MemoryRow | HistoryVersion], key: KeyId) -> bool:
        if self.whole:
            return True
        if not self.users:
            return False
        return key[1].lower() in self.users or any(
            r.user_id.lower() in self.users or _CONSOLIDATED in r.tags for r in rows
        )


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
    above = [r.version for r in rows if r.version > row.version]
    nxt = min(above) if above else bounds.next_above
    return None if nxt is None else version_time(nxt)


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


# A read by key: any status of the head then, a live one about a world time.
KEY_RULE = ReadRule(None, LIVE_STATUSES, expiry_applies=True)


def judge(
    key: KeyId,
    rows: Sequence[MemoryRow],
    bounds: KeyBounds | None,
    head: Head | None,
    instants: Instants,
    *,
    window: Window | None,
    fence: Fence,
    stated_dates_only: bool,
    now: datetime,
    rule: ReadRule = KEY_RULE,
) -> KeyAnswer:
    """What one key answers: the head check, the fence and the label check, then the
    rule over the versions read. A read by key and a list both ask it, each with the
    `rule` of its own read."""

    def absent(*gaps: str, verdict: Verdict | None = None) -> KeyAnswer:
        # As a key that never existed answers: nothing held, or still pending.
        never: Decision[MemoryRow] = decide(
            [],
            instants.record_ns,
            instants.world,
            served=None,
            ends_apply=False,
            settled=instants.settled,
        )
        decision = never if verdict is None else Decision[MemoryRow](verdict)
        return KeyAnswer(decision, dropped=verdict is None, gaps=frozenset(gaps))

    if bounds is None and head is None:
        return absent()
    if fence.drops(rows, key):
        return absent()
    state = head_verdict(head, bounds, window, now)
    if state == "drop":
        return absent()
    if state == "not_retained":
        return absent("retention_window", verdict="not_retained")
    if state == "pending" or bounds is None or head is None:
        return absent("pending", verdict="pending")
    # A full page may leave versions below it unread: the answer can be cut.
    truncated = len(rows) >= store.VERSIONS_PER_KEY
    # A version of an earlier life of the key that the window has removed. Within a
    # life `created_at` does not rise as the version falls, so when the window has
    # removed the lowest version read it has removed every unread one below it, and
    # the page is not cut. A restored snapshot can carry an older `created_at` at a
    # newer version; the answer there is still `not_retained`, which serves nothing.
    if truncated and aged_out(min(rows, key=lambda r: r.version).created_at, window, now):
        truncated = False
    rows = [r for r in rows if not aged_out(r.created_at, window, now)]
    decision = decide(
        rows,
        instants.record_ns,
        instants.world,
        served=rule.record_served if instants.world is None else rule.world_served,
        ends_apply=False,
        expiry_applies=rule.expiry_applies,
        stated_dates_only=stated_dates_only,
        anonymized_through=bounds.anonymized_through,
        first_write=bounds.first_write,
        settled=instants.settled,
        exact_version=instants.version,
        truncated=truncated,
    )
    gaps = {"cut"} if decision.cut else set()
    row = decision.row
    if row is None:
        return KeyAnswer(decision, high=bounds.high, gaps=frozenset(gaps))
    return KeyAnswer(
        decision,
        recorded_at=version_time(row.version),
        superseded_at=_superseded_at(row, rows, bounds),
        since=_since(row, bounds),
        high=bounds.high,
        gaps=frozenset(gaps),
    )


def _window(registration: Registration | None, now: datetime) -> Window | None:
    """The retention window in force: the namespace's `retention_days` when above zero,
    else `retention_memory_days` when above zero, else none; none under the Postgres
    authority, where no memory window is applied. `registration` is the namespace's
    directory row, which the statement that reads the bounds and the heads carries."""
    if pg.enabled():
        return None
    days = (registration.retention_days if registration else 0) or int(
        settings.retention_memory_days
    )
    if days <= 0:
        return None
    # A namespace with no directory row has no registration time: it is taken as older
    # than the window, so the answer says keys may have left.
    return Window(days, registration is None or _passed(registration.created_at, days, now))


def _fence_of(erasures: Iterable[tuple[str, str]], namespace: str) -> Fence:
    """The fence of the ledger's rows that may reach `namespace`, each a
    `(scope_type, scope_value)`."""
    from server.erasure.domain.scopes import may_cover

    users: set[str] = set()
    for scope_type, value in erasures:
        if scope_type == "user_id":
            users.add(value.lower())
        elif may_cover(scope_type, value, namespace):
            return Fence(whole=True)
    return Fence(users=frozenset(users))


async def _fence(org: str, namespace: str, started_s: int) -> Fence:
    """The erasures that were unfinished when the read started, or have finished since.
    A failed read of the ledger fails the request."""
    from server.erasure.app import ledger_reads

    rows = await ledger_reads.unfinished_reaching(
        org, namespace, None, started_s, ledger_reads.LEDGER_CLOCK_MARGIN_S
    )
    return _fence_of(((str(r["scope_type"]), str(r["scope_value"])) for r in rows), namespace)


# (user_id, erasure_only): the served rows of one user that one refusal scope is probed for.
_ProbeGroup = tuple[str, bool]


def _probe_groups[K](answers: dict[K, KeyAnswer]) -> dict[_ProbeGroup, list[K]]:
    """The keys whose text would be served, by the refusal scope each is probed in. A
    version at or below its key's newest delete is probed with the erasure-only scope,
    as retained history of a deleted key is: a point deletion refuses its own value from
    being written again, which must not hide the history that deletion kept."""
    groups: dict[_ProbeGroup, list[K]] = {}
    for key, answer in answers.items():
        row = answer.row
        if answer.verdict != "value" or row is None:
            continue
        groups.setdefault((row.user_id or "-", answer.since == "deleted"), []).append(key)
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
    are the answers under no fence: one statement reads the ledger and the sizes of up
    to `PROBES_PER_STATEMENT` groups, so a served read sends one statement for the two.
    A page with more groups first asks, in one statement, which of its users hold any
    refusal, and reads sizes for those alone: a page under a hundred users none of
    whom deleted anything sends that statement and the ledger. The ledger is still
    read after the content statements, and its failure fails the request. Under the
    Postgres authority the refusal policy is the authority's, so the ledger is read
    alone."""
    from server.erasure.app import ledger_reads

    if pg.enabled():
        return await _fence(org, namespace, started_s), {}
    step = store.PROBES_PER_STATEMENT
    sized: dict[_ProbeGroup, _Sized] = {}
    for (user_id, erasure_only), keys in _probe_groups(answers).items():
        probe = refusal_store.read_probe(
            (org, namespace, user_id),
            [row.value for k in keys if (row := answers[k].row) is not None],
            erasure_only=erasure_only,
        )
        sized[(user_id, erasure_only)] = _Sized(tuple(keys), probe, ())
    held = list(sized)
    if len(held) > step:
        holders = await refusal_store.scope_holders(
            get_client(), org, namespace, sorted({user_id for user_id, _ in held})
        )
        if "" not in holders:
            held = [group for group in held if group[0] in holders]
    erasures: set[tuple[str, str]] = set()
    # With no group to size the one statement is the ledger alone.
    for start in range(0, max(len(held), 1), step):
        batch = held[start : start + step]
        reaching, sizes = await store.ledger_and_sizes(
            org,
            namespace,
            started_s,
            ledger_reads.LEDGER_CLOCK_MARGIN_S,
            [sized[group].probe for group in batch],
        )
        erasures.update(reaching)
        for group, read in zip(batch, sizes, strict=True):
            sized[group] = replace(sized[group], sizes=tuple(read))
    return _fence_of(erasures, namespace), sized


async def _refused[K](
    org: str,
    namespace: str,
    answers: dict[K, KeyAnswer],
    sized: dict[_ProbeGroup, _Sized],
) -> set[K]:
    """The keys whose served text matches a refusal. A group whose sizes were read with
    the ledger, for the keys it still holds, is matched against them, and one whose
    scope holds nothing sends no statement; a group the fence took a key from, every
    group under the Postgres authority, and each key of a group that matched, is
    probed whole."""
    ch = get_client()
    refused: set[K] = set()

    async def matches(user_id: str, erasure_only: bool, keys: list[K]) -> bool:
        values = [row.value for k in keys if (row := answers[k].row) is not None]
        return await refusal_store.refused_values(
            ch, (org, namespace, user_id), values, erasure_only=erasure_only
        )

    for group, keys in _probe_groups(answers).items():
        read = sized.get(group)
        if read is not None and read.keys == tuple(keys):
            matched = await refusal_store.refused_sized(ch, read.probe, read.sizes)
        else:
            matched = await matches(*group, keys)
        if not matched:
            continue
        if len(keys) == 1:
            refused.add(keys[0])
            continue
        for key in keys:
            if await matches(*group, [key]):
                refused.add(key)
    return refused


def _coverage(
    instants: Instants,
    namespace: str,
    answers: Sequence[KeyAnswer],
    *,
    history: HistoryStart,
    window: Window | None,
    counted: bool = False,
) -> Coverage:
    """The coverage of `answers`. `counted` (a list) puts on each gap the number of
    answers it applies to."""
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
    if "cut" in tally.gaps:
        gap("cut")
    if "below_precision" in tally.gaps:
        gap("below_precision")
    if tally.undated:
        gaps.append(Gap(kind=kind, reason="date_not_stated", count=tally.undated))
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[
            KindCoverage(
                kind=kind,
                level="exact",
                retained_from=bound_time(history.oldest) if history.oldest else None,
            )
        ],
        gaps=gaps,
        todays=["access"],
        retention_days=None if window is None else window.days,
        valid_basis=None if instants.world is None else ValidBasis(**tally.basis),
    )


async def audit_high_reads(
    org: str, namespace: str, agent: str, served: Sequence[tuple[str, MemoryRow]]
) -> None:
    """One `memory.sensitive_read` audit row per served value of a key that is `high`
    in any version: `served` holds each such key with the version served. Never raises."""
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
            {"memory_key": key, "memory_id": str(row.memory_id), "version": row.version}
            for key, row in served
        ],
    )


def unresolved(instants: Instants) -> PastRead:
    """The answer for an id that resolves to no namespace the caller reaches: a coverage
    that names no namespace and no retained history, the same for a foreign id and one
    that never existed."""
    return PastRead({}, _coverage(instants, "", [], history=HistoryStart(), window=None))


@dataclass(frozen=True, slots=True)
class HistoryStart:
    """Where the namespace's retained history starts, against the time asked."""

    # The time asked is before every version the history holds.
    after_asked: bool = False
    # The oldest version stamp held; 0 when it was not read (`past_time_retained_from`
    # off) or the history holds none.
    oldest: int = 0


async def _history_start(org: str, namespace: str, record_ns: int, *, held: bool) -> HistoryStart:
    """Whether the time asked is before retained history. `held` says the read found a
    version at or below the time asked inside the caller's scope: the answer is then no,
    with no statement. Otherwise one statement asks. With `past_time_retained_from` on,
    the oldest version too, from an aggregate over the namespace's whole version range."""
    scope = request_scope()
    if settings.past_time_retained_from:
        oldest = await history_store.earliest_version_in_namespace(org, namespace, scope=scope)
        return HistoryStart(after_asked=bool(oldest) and record_ns < oldest, oldest=oldest)
    if held:
        return HistoryStart()
    before = await store.before_retained_history(org, namespace, record_ns, scope=scope)
    return HistoryStart(after_asked=before)


@dataclass(frozen=True, slots=True)
class _Content[K]:
    # The identity each asked key is read under.
    ids: dict[K, KeyId]
    versions: dict[KeyId, list[MemoryRow]]
    bounds: dict[KeyId, KeyBounds]
    heads: dict[KeyId, Head]
    # The namespace's directory row; None when it was never registered.
    registration: Registration | None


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
    head, and the namespace's directory row. The exact identity answers when it holds a
    version of the key at or below the record bound; otherwise, with `widen`, the identity
    of the same user that holds the key's newest version then, as a read with no time
    field widens. The `*` agent takes the newest holder in the caller's scope at once.
    The bounds and the heads are read once, for the identities settled on. The statements
    run one after another: a read holds one ClickHouse connection at a time, as a read
    with no time field does."""
    scope = request_scope()
    agent, user_id, session_id = identity
    ids = {k: (agent, user_id, session_id, k) for k in memory_keys}
    record_ns = instants.record_ns

    async def versions_of(held: Iterable[KeyId]) -> dict[KeyId, list[MemoryRow]]:
        return await store.versions_at(org, namespace, list(held), record_ns, scope=scope)

    if agent == "*":
        user = None if user_id in ("-", "*") else user_id
        ids |= await store.holders_at(
            org, namespace, list(ids), record_ns, user_id=user, scope=scope
        )
        versions = await versions_of(ids.values())
    else:
        versions = await versions_of(ids.values())
        missing = [k for k, key_id in ids.items() if key_id not in versions] if widen else []
        wider = (
            await store.holders_at(org, namespace, missing, record_ns, user_id=user_id, scope=scope)
            if missing
            else {}
        )
        if wider:
            ids |= wider
            versions |= await versions_of(wider.values())
    bounds, heads, registration = await store.bounds_and_heads(
        org, namespace, list(ids.values()), record_ns, scope=scope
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
) -> PastRead:
    """What each of `memory_keys` under `identity` (agent, user_id, session_id) answers
    at `instants`, and what the answers cover.

    Under the Postgres authority the read first waits until ClickHouse holds the
    namespace's committed revisions, or answers 503 PROJECTION_BEHIND. A store that
    fails fails the request: there is no partial answer."""
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    started_s = int(time.time())
    now = utc_now()
    memory_keys = list(dict.fromkeys(memory_keys))
    await pg_validation.admit(org, [namespace], owed=pg_memory.MEMORY_ROW)
    with sequential_reads():
        content = await _content(org, namespace, identity, memory_keys, instants, widen=widen)
        history = await _history_start(
            org, namespace, instants.record_ns, held=bool(content.versions)
        )
    answers, window = await _guarded(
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
        instants, namespace, list(answers.values()), history=history, window=window
    )
    return PastRead(answers, coverage)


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
        content.versions[key_id] = [
            row if r.version == version else r for r in content.versions[key_id]
        ]
        out[key] = replace(answers[key], decision=replace(answers[key].decision, row=row))
    return out, gone


async def _guarded[K](
    org: str,
    namespace: str,
    content: _Content[K],
    instants: Instants,
    *,
    stated_dates_only: bool,
    started_s: int,
    now: datetime,
    rule: ReadRule,
    read_text: _ReadText | None = None,
) -> tuple[dict[K, KeyAnswer], Window | None]:
    """What each key of `content` answers under the head check, the erasure fence, the
    rule and the refusal probe, and the retention window in force. A read by key and a
    list both end here, each with its own `rule`, so neither serves what these guards
    withhold. `read_text` is sent by a caller whose `content` holds versions with no
    text: it reads the versions the answers serve, whole, before the probe inspects
    them."""
    window = _window(content.registration, now)

    def judged(fence: Fence) -> dict[K, KeyAnswer]:
        return {
            key: judge(
                key_id,
                content.versions.get(key_id, []),
                content.bounds.get(key_id),
                content.heads.get(key_id),
                instants,
                window=window,
                fence=fence,
                stated_dates_only=stated_dates_only,
                now=now,
                rule=rule,
            )
            for key, key_id in content.ids.items()
        }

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
    if fence.whole or fence.users:
        answers = judged(fence)
    for key in await _refused(org, namespace, answers, sized):
        answers[key] = replace(answers[key], refused=True)
    return answers, window


# How a list that passes a ceiling of one request asks for less.
_NARROW_LIST = "a prefix, an agent, a user or a session"


@dataclass(frozen=True, slots=True)
class PastPage:
    """One page of a list at another time."""

    # In key order: every key the page reduced, with what it answers.
    answers: dict[KeyId, KeyAnswer]
    # More keys follow the last one reduced.
    more: bool
    history: HistoryStart
    window: Window | None

    def coverage(self, instants: Instants, namespace: str, listed: Collection[KeyId]) -> Coverage:
        """What the page covers when it lists `listed`: its counts are of the entries
        listed and of the keys a gap left out."""
        counted = [
            answer
            for key, answer in self.answers.items()
            if key in listed or answer.gaps or answer.decision.date_not_stated
        ]
        return _coverage(
            instants, namespace, counted, history=self.history, window=self.window, counted=True
        )


async def read_scope(
    query: store.ScopeQuery,
    instants: Instants,
    *,
    after: KeyId | None,
    limit: int,
    stated_dates_only: bool,
    rule: ReadRule,
) -> PastPage:
    """One page of the keys `query` held at `instants`, in key order after `after`: at
    most `limit` keys are reduced and each passes the guards of a read of that key
    (`_guarded`), under the caller's `rule`. A page about a world time holds every key
    whose head then was not a delete, so its answers may be fewer than the keys it
    lists. The versions are walked without their text, and the text is read only for
    the version each key serves.

    The statements run under the ceilings of a caller-shaped read: a scope that passes
    one is refused, never read in part. A store that fails fails the request."""
    from server.core.ch import caller_shaped

    started_s = int(time.time())
    now = utc_now()
    scope = request_scope()
    org, namespace, record_ns = query.org, query.namespace, instants.record_ns

    async def read_text(
        served: Sequence[tuple[KeyId, int]],
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        with sequential_reads(), caller_shaped(narrow=_NARROW_LIST):
            return await store.version_rows(org, namespace, served, scope=scope)

    with sequential_reads(), caller_shaped(narrow=_NARROW_LIST):
        reduced = await store.keys_at(query, record_ns, scope=scope, after=after, limit=limit + 1)
        ids = [r.key for r in reduced[:limit]]
        # The walk reads no text: a page of keys with long histories would hold every
        # version's whole value in this process.
        versions = await store.versions_at(org, namespace, ids, record_ns, scope=scope, text=False)
        bounds, heads, registration = await store.bounds_and_heads(
            org, namespace, ids, record_ns, scope=scope
        )
        history = await _history_start(org, namespace, record_ns, held=bool(versions))
    content = _Content({key: key for key in ids}, versions, bounds, heads, registration)
    answers, window = await _guarded(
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
    for r in reduced[:limit]:
        answer = answers[r.key]
        if r.head_differs and not answer.dropped:
            # Judged over the versions read, not by the reduction: the page says so. A
            # key the guards dropped says nothing, as a key that never existed.
            answers[r.key] = replace(answer, gaps=answer.gaps | {"below_precision"})
    return PastPage(answers, len(reduced) > limit, history, window)


@dataclass(frozen=True, slots=True)
class HistoryGuard:
    """What `memory.history` withholds, so that it lists a revision, a delete aside,
    only where a read of that exact version would serve it or answer with its marker,
    and returns its text only where that read would."""

    memory_key: str
    # Keys no version of which is listed: the erasure fence drops the key, or `head_verdict` answers
    # anything but `serve` (`pending` too: the version the history lacks may withhold those below).
    hidden: frozenset[KeyId]
    # Per key, the newest version an expiry anonymized, with its redaction time and reason.
    anonymized: dict[KeyId, tuple[int, datetime | None, str]]
    # The (memory_id, version) of each revision whose text matches a deletion.
    refused_rows: frozenset[tuple[str, int]]
    # The (memory_id, version) of each revision the retention window has removed
    # (`aged_out`): an earlier life of a key whose current life the window keeps.
    aged: frozenset[tuple[str, int]] = frozenset()

    def _key(self, r: HistoryVersion) -> KeyId:
        return (r.agent, r.user_id, r.session_id, self.memory_key)

    def _marker(self, r: HistoryVersion) -> tuple[int, datetime | None, str] | None:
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
        mark = self._marker(r)
        return str(r.redaction_reason or (mark[2] if mark else ""))


async def history_guard(
    org: str, namespace: str, memory_key: str, rows: Sequence[HistoryVersion], started_s: int
) -> HistoryGuard:
    """The guards of a read by exact version, for the versions `memory.history` lists:
    the erasure fence and the head check per key (`head_verdict`, the test a read by
    key applies), the retention window per version (`aged_out`, likewise), the newest
    anonymized version, and the refusal probe on each text that would be returned."""
    if not rows:
        return HistoryGuard(memory_key, frozenset(), {}, frozenset())
    now = utc_now()
    scope = request_scope()
    by_key: dict[KeyId, list[HistoryVersion]] = {}
    for r in rows:
        by_key.setdefault((r.agent, r.user_id, r.session_id, memory_key), []).append(r)
    ids = list(by_key)
    with sequential_reads():
        bounds, heads, registration = await store.bounds_and_heads(
            org, namespace, ids, max(r.version for r in rows), scope=scope
        )
    window = _window(registration, now)
    fence = await _fence(org, namespace, started_s)
    hidden = frozenset(
        key
        for key, versions in by_key.items()
        if fence.drops(versions, key)
        or head_verdict(heads.get(key), bounds.get(key), window, now) != "serve"
    )
    aged = frozenset((r.memory_id, r.version) for r in rows if aged_out(r.created_at, window, now))
    anonymized: dict[KeyId, tuple[int, datetime | None, str]] = {}
    for key, bound in bounds.items():
        through = bound.anonymized_through
        if through is None:
            continue
        at = next((r for r in by_key[key] if r.version == through), None)
        anonymized[key] = (
            through,
            None if at is None else at.redacted_at,
            str(at.redaction_reason) if at is not None else "expired:anonymize",
        )
    guard = HistoryGuard(memory_key, hidden, anonymized, frozenset(), aged)
    # A version at or below its key's newest delete is retained history of a deleted
    # key: only an erasure's refusal withholds it.
    groups: dict[tuple[str, bool], list[HistoryVersion]] = {}
    for key, versions in by_key.items():
        held = bounds.get(key)
        last_delete = None if held is None else held.last_delete
        for r in versions:
            if guard.hides(r) or not r.value or r.redacted_at is not None or guard.withholds(r):
                continue
            retained = last_delete is not None and r.version <= last_delete
            groups.setdefault((r.user_id, retained), []).append(r)
    ch = get_client()
    refused: set[tuple[str, int]] = set()

    async def matches(user_id: str, erasure_only: bool, members: list[HistoryVersion]) -> bool:
        return await refusal_store.refused_values(
            ch,
            (org, namespace, user_id),
            [parse_memory_value(r.value) for r in members],
            erasure_only=erasure_only,
        )

    for (user_id, erasure_only), members in groups.items():
        if not await matches(user_id, erasure_only, members):
            continue
        for r in members:
            if len(members) == 1 or await matches(user_id, erasure_only, [r]):
                refused.add((r.memory_id, r.version))
    return replace(guard, refused_rows=frozenset(refused))
