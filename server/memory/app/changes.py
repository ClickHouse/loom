"""memory.changes: the keys of a namespace that changed between two record times.

One statement over the version history (`server.memory.store.past_time.changed_keys`)
names the keys whose newest counted version differs between the two times, with the
kind of each change (`server.memory.domain.past_time.change_kind`, as SQL); a second
reads the writer each after version stores for the keys of the page alone (a delete
stores the writer of the version it removed), and a third counts the keys
by kind. The first reads up to the key that ends the page, which a narrow pass finds,
so a page's time follows the page; the counts read the whole window, once a read, or
once a page under a retention window. No entry carries a value, a hash or a label, so
the op probes no refusal. Its one text is the `source_trace` each after version's writer
sent, which makes it a content read (`server.operations.content`): an audience narrows
it, and it writes no read receipt, since it recalls no item (`receipt_census.INSPECT`).

The statements apply the head check a read by key and `memory.history` apply
(`past_time.head_verdict`) to each key's head in ClickHouse (`store._changes`): a key whose
head is gone or one the request may not read, was stamped deleted by an erasure, has passed
the retention window, is `high` and past its own expiry, or is ahead of the history, is on
no page and in no count, as a key that never existed. A writer's own delete passes it, so
a `deleted` change is listed. The page's keys are then judged by `head_verdict` itself,
against the heads and bounds a read by key reads, the Postgres authority's under it
(`_served`). The two agree unless a head changed between the two reads, or the authority's
head is ahead of ClickHouse's: a key the second leaves out then has no entry, and is still
counted. So a page holds fewer entries than `limit` only then, and can hold none while
`truncated` is true; its cursor continues after the last key the statement named. The page
is not read on to fill it: a short page needs the two reads of one key's head to disagree,
and the cursor already reads on from where the page ends.

The answer applies the erasure fence read after its content: when the ledger names a
user, the statements run again without that user's keys and without any key that holds
a version a consolidation wrote, so no page and no count holds them, and the history
is taken to start where it would without those keys; when it names a speaker whose
decisions reach the namespace, they run again without the extractor's keys; when it
names the namespace, the answer is the one an empty namespace gives. A reading that
named a version which was gone before its details were read is dropped and the
statements run again, so a page is cut where the statement that names its keys cut it,
and lists every key that statement names which a read by key serves. A read whose fence
or history changed on each reading is refused with a 503.

A read is paged by a cursor that holds the last key the statement named, the counts of
the first page, how many keys the pages before named and when the first page started,
sealed with the deployment's secret and bound to the request's scope, bounds, kinds and
audience. A later page resolves the request as the first did: it takes the instant the
first page read when `until` was not sent, and the first page's counts unless an erasure
has since reached the namespace or a retention window is in force, when it counts again:
each page judges a key's deadline at its own now, so a key that has passed it since
the first page is in no later page and in no later count. Nothing is kept in a process.

The op writes nothing but the exposure-ledger row of the keys a page lists; the
transport records the namespace among the run's reads, as for every content read.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from server.auth import reach
from server.core.ch import caller_shaped, sequential_reads
from server.core.cursors import (
    decode_bound_cursor,
    encode_bound_cursor,
    not_issued,
    sent_instant,
)
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import BackendUnavailableError, KnownAsOfInFutureError, ValidationError
from server.core.past_time import (
    CLOCK_MARGIN_S,
    Gap,
    Instants,
    bound_time,
    build_coverage,
    kind_coverage,
    record_bound_ns,
    resolve_instants,
)
from server.core.read_envelope import Coverage
from server.core.secrets_at_rest import open_sealed, seal_handle
from server.identity.app.request_scope import request_scope
from server.memory.api.models_temporal import (
    MemoryChange,
    MemoryChangesInput,
    MemoryChangesOutput,
)
from server.memory.app.past_time import (
    _PAGE_READINGS_MAX,
    Fence,
    HistoryStart,
    Window,
    _admit,
    _fence,
    _history_start,
    _window,
    bounds_and_heads,
    head_verdict,
    served_head,
)
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.past_time import CHANGE_KINDS
from server.memory.domain.provenance import fenced_class
from server.memory.store import past_time as store
from server.memory.store.past_time import ChangedKey, ChangedPage, ChangeQuery, Holdings, KeyId

# How a read that passes a ceiling of one request asks for less.
_NARROW = "an agent, a user, a session or a shorter window"
# What the position in a cursor is sealed for.
_POSITION = "memory.changes position"


@dataclass(frozen=True, slots=True)
class _Position:
    """What a cursor carries from the pages before it."""

    # The last key the statement named.
    after: KeyId
    # The counts of the first page, by kind.
    counts: dict[str, int]
    # How many keys the pages before named.
    listed: int
    # When the first page started: every page reads the erasure fence from then.
    started_s: int


def _axis(value: str | None) -> str | None:
    """One identity axis of the request: `*` names every value, as on the other
    memory reads, so a client that always sends its own agent can ask for all of them."""
    return None if value in (None, "*") else value


def _cursor_scope(input: MemoryChangesInput) -> list[str]:
    """What a cursor of this request is bound to: the op, the namespace, the three axes,
    the bounds as sent, the kinds and the audience the request reads for (`reach`): the
    counts a cursor carries were read for that audience. A cursor reads back only under
    them. A read for the caller alone binds no audience, so its cursor is the one a
    build that reads none issues."""
    scope = [
        "memory.changes",
        input.org,
        input.namespace,
        json.dumps([input.agent, input.user_id, input.session_id]),
        sent_instant(input.since),
        sent_instant(input.until),
        ",".join(sorted(set(input.kinds))),
    ]
    bound = reach.current()
    audience = bound.audience.wire() if bound is not None else ""
    return [*scope, f"audience:{audience}"] if audience else scope


def _sealed(position: _Position) -> str:
    """The position as a cursor carries it: sealed, so a cursor names no key and holds
    only counts this deployment issued."""
    return seal_handle(
        _POSITION,
        json.dumps([list(position.after), position.counts, position.listed, position.started_s]),
    )


def _opened(extra: str) -> _Position:
    """The position of a cursor. The cursor's MAC covers the sealed position, so one
    that does not open or parse was not issued here."""
    try:
        after, counts, listed, started_s = json.loads(open_sealed(_POSITION, extra) or "")
        agent, user_id, session_id, memory_key = after
        return _Position(
            (str(agent), str(user_id), str(session_id), str(memory_key)),
            {str(kind): int(n) for kind, n in counts.items()},
            int(listed),
            int(started_s),
        )
    except (ValueError, TypeError, AttributeError):
        raise not_issued() from None


def period_bounds(
    since: datetime, until: datetime | None, now: datetime, read_at: datetime | None = None
) -> tuple[int, Instants]:
    """The record bound of `since` and the instants of `until`, which is now when it is
    not sent. `read_at` is the instant the first page of a paged read used: a later
    page of a read that sent no `until` reads that instant, settled, and not its own
    now. A bound in the future is refused, and so is an `until` at or before `since`."""
    latest = record_bound_ns(now + timedelta(seconds=CLOCK_MARGIN_S))
    for field, at in (("since", since), ("until", until)):
        if at is not None and record_bound_ns(at) > latest:
            raise KnownAsOfInFutureError(
                f"{field} is a record time in the future; send an instant at or before now"
            )
    instants = resolve_instants(known_as_of=until, now=now)
    if instants is None:
        instants = Instants("record", record_bound_ns(read_at or now), record_defaulted=True)
    since_ns = record_bound_ns(since)
    if instants.record_ns <= since_ns:
        raise ValidationError(
            "until is at or before since; send a later until, or an earlier since"
        )
    return since_ns, instants


@dataclass(frozen=True, slots=True)
class _Read:
    """What the statements answered under the fence the ledger held after them."""

    # The page's keys, and whether the statement that names them found one more.
    page: ChangedPage
    # The keys of `page` the head check serves, in key order.
    served: list[ChangedKey]
    counts: dict[str, int]
    # Where the history the fence leaves readable starts, against `since`; that of a
    # namespace that holds no history when an erasure may cover the whole namespace.
    history: HistoryStart


async def _served(
    input: MemoryChangesInput,
    page: ChangedPage,
    query: ChangeQuery,
    window: Window | None,
    now: datetime,
    held: Holdings | None = None,
) -> list[ChangedKey]:
    """The keys of `page` a read by key would serve, by the head check `memory.history`
    applies to each key it lists (`head_verdict`), reading their heads and bounds inside
    the request's read scope and label condition (`past_time.bounds_and_heads`): one
    statement on ClickHouse. Under the Postgres authority the bounds come from
    ClickHouse's history and the heads from the authority in a second statement; a
    request that reads a set of the shadow also reads the shadow's kept heads before the
    bounds, one statement for each 512 keys, whose row keys' heads the bounds statement
    takes from the history, and the shadow's head versions after the heads. Each key is
    judged by the head a read by key serves (`served_head`) and its own name's bounds,
    which carry the key's facts across its readable names (`past_time.key_wide`), less the
    versions `held` says the Postgres authority lost. The statement that named the page
    applied the same check to the same head of ClickHouse's, so this one leaves a key out
    only when the two differ."""
    if not page.keys:
        return []
    bounds, heads, _ = await bounds_and_heads(
        input.org,
        input.namespace,
        [k.key for k in page.keys],
        query.until_ns,
        scope=request_scope(),
        held=held,
    )

    def serves(key: KeyId) -> bool:
        picked = served_head(heads.get(key, {}), now)
        if picked is None:
            return False
        name, head = picked
        return head_verdict(head, bounds.get(key, {}).get(name), window, now) == "serve"

    return [k for k in page.keys if serves(k.key)]


async def _entries(
    input: MemoryChangesInput,
    query: ChangeQuery,
    page: ChangedPage | None,
    position: _Position | None,
) -> tuple[ChangedPage | None, Holdings | None]:
    """The entries of `page`, and what the Postgres authority's journal holds of its keys
    (`store.journal_held`): under the authority, the page's keys read again less the
    versions it lost (`store.changed_keys` through the page's last key), so no entry
    compares or counts a commit a failover lost, and a key whose change that version made
    has no entry; `page` itself elsewhere. None when a version the statements named was
    gone before its details were read."""
    if page is None or not page.keys:
        return page, None
    held = await store.journal_held(input.org, input.namespace, [k.key for k in page.keys])
    if held is None:
        return page, None
    again = await store.changed_keys(
        query,
        scope=request_scope(),
        kinds=sorted(set(input.kinds)),
        after=None if position is None else position.after,
        limit=input.limit,
        held=held,
        through=page.keys[-1].key,
    )
    return again, held


async def _read(
    input: MemoryChangesInput,
    query: ChangeQuery,
    position: _Position | None,
    started_s: int,
    window: Window | None,
    now: datetime,
) -> _Read:
    """The page's keys, those of them the head check serves (`_served`), the window's
    counts and where the history starts, under one erasure fence. The fence is read after
    the statements; when it holds a user or the extractor the statements did not leave
    out, they run again without those keys, so the coverage too is that of a namespace
    that never held a fenced user's. They also run again when a version the page named
    was gone before its details were read (`store.changed_keys`), so the page, its cut
    and the counts are of one history. Under the Postgres authority the page's entries are
    its keys read again less the versions the authority lost (`_entries`), while its cut
    and the counts are the statements' first reading. The counts are the first page's
    unless a fence holds a user or the extractor, when they are counted again without
    those keys, or a retention window is in force, when they are counted again at this
    page's now, without the keys whose deadline has passed since the first page. With
    neither, a `high` key whose own expiry passes after the first page stays in the
    counts, and in the `cut` gap, though no later page lists it: each page's head check
    judges that expiry at its own now."""
    scope = request_scope()
    fence = Fence()
    for _ in range(_PAGE_READINGS_MAX):
        fenced = replace(
            query, fenced_users=tuple(sorted(fence.users)), fenced_extractor=fence.extractor
        )
        with sequential_reads(), caller_shaped(narrow=_NARROW):
            history = await _history_start(
                input.org,
                input.namespace,
                query.since_ns,
                fenced_users=fenced.fenced_users,
            )
            page = await store.changed_keys(
                fenced,
                scope=scope,
                kinds=sorted(set(input.kinds)),
                after=None if position is None else position.after,
                limit=input.limit,
            )
            entries, holdings = await _entries(input, fenced, page, position)
            served = (
                []
                if entries is None
                else await _served(input, entries, fenced, window, now, holdings)
            )
            fenced_any = fence.users or fence.extractor
            if position is not None and not fenced_any and query.retention_days is None:
                # A high key whose own expiry passed since the first page stays counted.
                counts = position.counts
            else:
                counts = await store.change_counts(fenced, scope=scope)
        held = await _fence(input.org, input.namespace, started_s)
        if held.whole:
            return _Read(ChangedPage([], False), [], {}, HistoryStart())
        if page is not None and entries is not None and held == fence:
            return _Read(page, served, counts, history)
        fence = held
    raise BackendUnavailableError(
        f"the history or the erasure ledger changed during each of {_PAGE_READINGS_MAX} "
        "readings of the page; retry shortly",
        operation="memory_changes",
    )


def _coverage(
    instants: Instants,
    namespace: str,
    *,
    history: HistoryStart,
    window: Window | None,
    remaining: int,
) -> Coverage:
    """What the page covers. `remaining` is the number of keys of the asked kinds the
    read has not listed yet; above zero the page was cut."""
    gaps: list[Gap] = []
    if history.after_asked:
        gaps.append(Gap(kind="memory", reason="before_retained_history"))
    if window is not None and window.may_have_removed:
        gaps.append(Gap(kind="memory", reason="retention_window"))
    if not instants.settled:
        gaps.append(Gap(kind="memory", reason="pending"))
    if remaining:
        gaps.append(Gap(kind="memory", reason="cut", count=remaining))
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind_coverage("memory", retained_from=history.retained_from)],
        gaps=gaps,
        todays=["access"],
        retention_days=None if window is None else window.days,
    )


def _change(row: ChangedKey) -> MemoryChange:
    agent, user_id, session_id, memory_key = row.key
    recorded_after = bound_time(row.version_after)
    # A later write of a retired key carries the key's `invalid_at` forward, older than
    # the write's own stamp: the change is then dated by the write. An after version that
    # a version of the other name was picked over until later took effect then
    # (`ChangedKey.took_effect`).
    took = [] if row.retired_at is None else [as_aware_utc(row.retired_at)]
    if row.took_effect is not None:
        took.append(bound_time(row.took_effect))
    return MemoryChange(
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
        kind=row.kind,  # type: ignore[arg-type]
        version_before=row.version_before,
        recorded_before=None if row.version_before is None else bound_time(row.version_before),
        version_after=row.version_after,
        recorded_after=recorded_after,
        changed_at=max([recorded_after, *took]),
        actor=row.actor,
        source_class=fenced_class(row.source_class),
        source_trace=trace_body(row.source_trace),
        text_changed=row.text_changed,
        versions_in_window=row.versions_in_window,
    )


async def handle_memory_changes(input: MemoryChangesInput) -> MemoryChangesOutput:
    """One page of the keys that changed after `since` and by `until`, in key order,
    with the counts by kind for the whole window and what the answer covers.

    Under the Postgres authority the read first waits at the barrier a read by key
    waits at, or answers 503. The statements run under the ceilings of a caller-shaped
    read: a window that passes one is refused, never read in part. A store or a ledger
    that fails fails the request."""
    from server.memory.app.query import _record_read_exposure

    now, started_s = utc_now(), int(time.time())
    cursor_scope = _cursor_scope(input)
    position, read_at = None, None
    if input.cursor is not None:
        read_at, extra = decode_bound_cursor(input.cursor, cursor_scope)
        position = _opened(extra)
        started_s = position.started_s
    since_ns, instants = period_bounds(input.since, input.until, now, read_at)
    await _admit(input.org, input.namespace)
    scope = request_scope()
    # The directory row alone: its window decides what the statements read. The heads of
    # the page's keys are read once the statements named them (`_served`).
    with sequential_reads(), caller_shaped(narrow=_NARROW):
        _, _, registration = await store.bounds_and_heads(
            input.org, input.namespace, [], instants.record_ns, scope=scope
        )
        window = _window(registration, now)
    query = ChangeQuery(
        org=input.org,
        namespace=input.namespace,
        agent=_axis(input.agent),
        user_id=_axis(input.user_id),
        session_id=_axis(input.session_id),
        since_ns=since_ns,
        until_ns=instants.record_ns,
        retention_days=None if window is None else window.days,
        now_s=int(now.timestamp()),
    )
    read = await _read(input, query, position, started_s, window, now)
    rows, truncated = read.page.keys, read.page.more
    counts: dict[str, int] = {kind: int(read.counts.get(kind, 0)) for kind in CHANGE_KINDS}
    listed = (0 if position is None else position.listed) + len(rows)
    next_cursor, remaining = None, 0
    if truncated:
        asked = set(input.kinds) or set(CHANGE_KINDS)
        # At least the key that follows the page: counts taken again under an erasure
        # or a retention window may be below what the pages before listed.
        remaining = max(sum(counts[kind] for kind in asked) - listed, 1)
        next_cursor = encode_bound_cursor(
            cursor_scope,
            bound_time(instants.record_ns),
            _sealed(_Position(rows[-1].key, counts, listed, started_s)),
        )
    listed_keys = list(dict.fromkeys(row.key[3] for row in read.served))
    _record_read_exposure("memory.changes", input, listed_keys)
    return MemoryChangesOutput(
        since=as_aware_utc(input.since),
        until=bound_time(instants.record_ns),
        changes=[_change(row) for row in read.served],
        counts=counts,
        truncated=truncated,
        next_cursor=next_cursor,
        coverage=_coverage(
            instants, input.namespace, history=read.history, window=window, remaining=remaining
        ),
    )
