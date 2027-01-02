"""What a refused agent asks a person to change on a pinned or protected memory: the
offer a refusal carries (`explain`, `offer`), the request itself (`suggest`), and the cards
a person reads and decides (`list_cards`, `decide`).

A request is stored apart from the memory, which keeps its text, its pin and its
protection until a person decides. An accept writes the suggested text as that person's
own revision; nothing here writes a memory for an agent.

Each ask records the label of what its asker read: the label its own revision of the
memory would take (`_asker_label`). An accept joins the label of the ask whose text it
writes with the person's (`_accept`), and a reader is shown a change, its counts and its
history only when it is served every ask's label (`_served`); a decision on any other
answers as one on a change nobody asked for.

The list, its count and the limit a request meets read the open changes the caller is
served the last asked first, `OPEN_READ_MAX` a read, each grouping them, and judge them
a batch at a time by the memories' current heads, until the limit has counted what
refuses or the list holds more than `LISTED_MAX` cards; a decision reads the one change it
names. A change the memory itself settled (`is_settled`) is left out and closed after the
response, so the read that found it pays for it once; a memory the caller may not read,
and a change it is not served, are left out and never counted."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Callable, Collection, Iterable, Mapping
from contextlib import aclosing, nullcontext, suppress
from dataclasses import replace
from datetime import date
from typing import Any, Final

from server.auth import namespace_labels
from server.auth.authz import row_reach
from server.auth.machines import require_fleet_cached
from server.auth.single_user import single_user_person
from server.code.app.member_writes import admitted_as_code_member
from server.core import audit_label, label_scope, leases, request_work
from server.core.background import create_deferred_task
from server.core.ch import get_client, sequential_reads
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    ChangeRequestLimitError,
    LabelTooWideError,
    MemoryMovedError,
    NotFoundError,
    NotProtectedError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import sha256_value
from server.core.ifc import copied_class
from server.core.instances import fleet_at_cached
from server.core.logging_config import request_id_var
from server.core.naming import SENTINEL, is_shadow, key_names, named, target_of
from server.core.read_envelope import NextCall
from server.core.ttl_cache import TtlCache
from server.identity.app import reviewers
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_change_requests import (
    ChangeRequestCard,
    ChangeRequestDecideInput,
    ChangeRequestDecideOutput,
    ChangeRequestsInput,
    ChangeRequestsOutput,
    ChangeSuggestion,
    CurrentMemory,
    SuggestChangeInput,
    SuggestChangeOutput,
)
from server.memory.app import blacklist_guard
from server.memory.app.provenance import deciding_actor, writer_actor
from server.memory.domain import protection
from server.memory.domain.change_requests import (
    CARD_SUGGESTIONS,
    CHANGE_REQUESTS_MIGRATION,
    LABEL_MIGRATION,
    LABELS,
    LISTED_MAX,
    MAX_ASKS,
    MAX_NEXT_VALUE,
    MAX_OPEN,
    NEEDS_BASE,
    NOT_ASKED,
    UNRECORDED_TEXT,
    Asked,
    AskLabel,
    Card,
    Group,
    History,
    Place,
    State,
    cards,
    encodes,
    fingerprint,
    is_settled,
    moved_since,
    requester,
)
from server.memory.domain.conflicts import refused_advice
from server.memory.domain.labels import LabelSet
from server.memory.domain.proposal_review import row_field
from server.memory.domain.protection import MemoryProtectedError, RefusedChange
from server.memory.domain.provenance import fenced_class
from server.memory.domain.sensitivity import HIGH, value_reads_high
from server.memory.domain.trust import row_content_sha256
from server.memory.domain.worklist import CHANGE_REQUEST, Caller, Entry
from server.memory.store import change_requests as store
from server.memory.store import history, reads, refusals
from server.memory.store.pg_memory import ContendedBeforeCommitError
from server.memory.store.rows import MemoryRow, key_in_namespace
from server.observability import audit, invocation
from server.operations.base import Role

log = logging.getLogger(__name__)

# not a setting: a full queue empties at a person's pace, so a count of one this old still
# holds. A count below the limit is never kept: the next change filed makes it wrong. Kept
# by namespace and what the caller reads (`_shown_total`): each counts what it is shown.
_TOTAL_TTL_S: Final = 10.0
_TOTALS: TtlCache[tuple[str, str, tuple[Any, ...], str | None, str | None], int] = TtlCache(
    _TOTAL_TTL_S, name="memory.change_request_totals"
)

# not a setting: the open changes whose memories one heads read takes
_BATCH: Final = 400

_PERSON_ONLY: Final = "Only a person decides what an agent asked for."


# ---------------------------------------------------------------- the refusal's offer


def next_for(change: RefusedChange) -> dict[str, Any]:
    """The call that asks a person for `change`, bound to the version it was refused on. A
    text past `MAX_NEXT_VALUE` is left out: the agent adds it. The version is decimal text,
    since a JavaScript client rounds a number that large."""
    arguments: dict[str, Any] = {
        "org": change.org,
        "namespace": change.namespace,
        "memory_id": change.memory_id,
        "action": change.action,
        "if_version": str(change.version),
    }
    if change.action == "text" and not _too_long(change):
        arguments["value"] = change.value
    return NextCall(op="memory.suggest_change", arguments=arguments).model_dump()


def _too_long(change: RefusedChange) -> bool:
    return change.action == "text" and len(_as_text(change.value)) > MAX_NEXT_VALUE


def _as_text(value: Any) -> str:
    """A requested value as the blacklist reads it."""
    return value if isinstance(value, str) else json.dumps(value)


async def offer(change: RefusedChange | None) -> tuple[str, dict[str, Any]]:
    """What a refusal of `change` advises, and the fields that go with it: `next`, or the
    day a person rejected the same change (`rejected_on`). ('', {}) where nothing can be
    sent (`_sendable`; no `change` for a memory the caller may not read). A failed read
    leaves the refusal as it is."""
    try:
        if change is None or not await _sendable(change):
            return "", {}
        fp = fingerprint(change.action, change.value)
        past = await _history(change.org, change.namespace, change.memory_id, fp)
        if past.rejected_on is not None:
            advice = refused_advice(change.action, rejected=_day(past.rejected_on))
            return advice, {"rejected_on": past.rejected_on.isoformat()}
        advice = refused_advice(change.action, sendable=True, too_long=_too_long(change))
        return advice, {"next": next_for(change)}
    except Exception as e:  # noqa: BLE001 — the refusal itself must reach the caller
        log.warning("a refused change was not offered for review: %s", type(e).__name__)
        return "", {}


def _agents_call() -> bool:
    """Whether an agent's call is refused: a worker reads no refusal, and a person asks
    nobody."""
    return bool(invocation.call_transport()) and not reviewers.own_call()


async def _sendable(change: RefusedChange) -> bool:
    """Whether the caller can ask a person for `change`: an agent's call that the refusal
    answers (`protection.unanswered`); by a writer, which a member of a code namespace may not
    be; on a fleet that holds requests; for a memory it may read, stored in the namespace
    itself, since the call offered names the namespace the memory is stored under and no
    caller sends a derived shadow's reserved name; and with no text that a request does not
    store: one written from a namespace that the memory's readers may not read
    (`RefusedChange.apart`), one that is `high`, that the blacklist refuses, that was deleted
    or that UTF-8 cannot encode."""
    if not _agents_call() or protection.unanswered_now():
        return False
    if change.apart or is_shadow(change.namespace):
        return False
    if admitted_as_code_member():
        return False
    if not await fleet_at_cached(CHANGE_REQUESTS_MIGRATION):
        return False
    if change.head is not None and not (await _readable(change.org, change.namespace))(change.head):
        return False
    if change.action != "text":
        return True
    if change.high or not encodes(change.value) or value_reads_high(change.value):
        return False
    if await blacklist_guard.find_match(
        org=change.org, namespace=change.namespace, value=_as_text(change.value)
    ):
        return False
    for user_id in change.users:
        key = (change.org, change.namespace, user_id)
        if await refusals.refused_values(get_client(), key, [change.value], erasure_only=False):
            return False
    return True


async def explain(e: MemoryProtectedError) -> None:
    """Add to a refusal of a protected memory what the agent may do about it
    (`protection_gate.use_next`), and take out of it what names a memory the caller may not
    read, or one no read could tell it may: of the refusal of one row of many too, which the
    call reports."""
    change = e.change
    if change is not None and change.head is not None and _agents_call():
        try:
            readable = (await _readable(change.org, change.namespace))(change.head)
        except Exception as error:  # noqa: BLE001 — the refusal itself must reach the caller
            log.warning("a refused change names no memory: %s", type(error).__name__)
            readable = False
        if not readable:
            e.withhold()
            return
        change = replace(change, head=None)  # checked: `offer` does not ask again
    advice, fields = await offer(change)
    if advice:
        e.advise(advice, fields)


def _day(day: date) -> str:
    """`3 December`, with the year when it is not this one."""
    year = "" if day.year == naive_utc_now().year else f" {day.year}"
    return f"{day.day} {day:%B}{year}"


# ---------------------------------------------------------------- the memories named


async def _readable(org: str, namespace: str) -> Callable[[Any], bool]:
    """Whether the caller may read a head of the namespace, or of its derived shadow: in its
    label scope and its token's read scope."""
    label, scope = await label_scope.scope(org, [target_of(namespace)]), request_scope()

    def readable(head: Any) -> bool:
        return label_scope.admits(head, label) and row_in_read_scope(
            scope, row_field(head, "user_id"), row_field(head, "session_id")
        )

    return readable


async def _served(org: str, namespace: str, asks: Iterable[AskLabel]) -> bool:
    """Whether the caller is served every ask of `asks`, of a memory of `namespace`
    (`_served_by`, under the caller's label scope)."""
    asks = list(asks)
    if all(_ask_entry(namespace, a) is None for a in asks):
        return True
    return _served_by(await label_scope.scope(org, [target_of(namespace)]), namespace, asks)


def _served_by(scope: label_scope.LabelScope, namespace: str, asks: Iterable[AskLabel]) -> bool:
    """Whether `scope` admits the label of every ask of `asks`, of a memory of `namespace`,
    as it admits a row that carries it (`_ask_entry`). An ask whose label names nothing, as
    one a build that records none filed, is served to every reader of the memory, which
    `_readable` decides."""
    entries = [e for a in asks if (e := _ask_entry(namespace, a)) is not None]
    return all(label_scope.admits(e, scope) for e in entries)


def _ask_entry(namespace: str, label: AskLabel) -> dict[str, Any] | None:
    """The label entry of an ask of a memory of `namespace` (`audit_label.label_of`): its
    label columns under the name a row of them is stored under, the derived shadow for one
    with a label set; None for an ask every reader of the memory reads."""
    return audit_label.label_of({"namespace": namespace, **label.columns})


def _note(org: str, namespace: str, memory_id: str, labels: Iterable[Mapping[str, Any]]) -> None:
    """Note each ask's label, by its label columns, for the request's audit rows that name
    the memory (`audit_label.note`), so a reader its label leaves out is not served them."""
    for columns in labels:
        audit_label.note({"org": org, "namespace": namespace, "memory_id": memory_id, **columns})


async def _head(org: str, namespace: str, memory_id: str) -> MemoryRow | None:
    """The current shared head of `memory_id` the caller reads (`_shown_heads`), None for
    one the caller may not read."""
    return (await _shown_heads(org, namespace, [memory_id])).get(memory_id)


async def _shown_heads(org: str, namespace: str, ids: Collection[str]) -> dict[str, MemoryRow]:
    """The shared head of each of `ids` the caller reads (`_newest_readable`), read with
    sequential consistency: the version a change is filed and decided against."""
    found = await reads.settling_heads_by_ids(org, namespace, sorted(set(ids)), strong=True)
    return _newest_readable(found, await _readable(org, namespace))


def _newest_readable(
    found: Mapping[str, list[MemoryRow]], readable: Callable[[Any], bool]
) -> dict[str, MemoryRow]:
    """The newest of each memory's shared heads (`reads.settling_heads_by_ids`) that
    `readable` keeps, each noted for the request's audit rows (`audit_label.note`). A change
    request is filed, shown and decided on the version every reader is served, never on a
    person's kept version, and an older shared head under the other name of the
    namespace's key stands in for a newer one the caller does not read."""
    shown: dict[str, MemoryRow] = {}
    for mid, heads in found.items():
        head = next((h for h in heads if readable(h)), None)
        if head is not None:
            audit_label.note(head)
            shown[mid] = head
    return shown


async def _head_at_key(org: str, namespace: str, memory_key: str) -> MemoryRow | None:
    """The head the caller may read at `memory_key`: of several, the one that is pinned or
    protected. 409 AMBIGUOUS_KEY when more than one is."""
    from server.memory.api.models_crud import MemoryUpdateInput
    from server.memory.app.update import ambiguous_key, candidate_key, live_rows_for_key

    asked = MemoryUpdateInput(org=org, namespace=namespace, memory_key=memory_key)
    rows = await live_rows_for_key(asked, get_client())
    ids = [str(r["memory_id"]) for r in rows]
    shown = await _shown_heads(org, namespace, ids)
    # A request follows the ID. Do not file it for another copy after a restore.
    candidates = {
        (str(row["memory_id"]), row["namespace"], candidate_key(row, memory_key)) for row in rows
    }
    held = [
        head
        for mid, head in shown.items()
        if (mid, head.namespace, key_in_namespace(head)) in candidates
    ]
    guarded = [head for head in held if _guarded(head)]
    if len(guarded) > 1:
        raise ambiguous_key(
            memory_key,
            namespace,
            [r for r in rows if str(r["memory_id"]) in {str(h.memory_id) for h in guarded}],
            narrow="send the memory_id of one of them",
            other="",
        )
    return next(iter(guarded or held), None)


def _guarded(head: MemoryRow) -> bool:
    """Whether an agent's change of `head` may be refused, whatever the namespace's rule."""
    return bool(head.pinned) or protection.is_protected(head)


async def _bases(
    org: str, namespace: str, wanted: Collection[tuple[str, int]]
) -> dict[tuple[str, int], MemoryRow]:
    """The stored shared versions of each (key, version) of `wanted`, by memory id and
    version, under each name of the namespace's key (`naming.key_names`): a version written
    before a labelled write moved the memory is stored under the name it held then. A kept
    version (`label_scope.holds_kept`) is left out: a change is judged on the shared side."""
    held = sorted(set(wanted))
    found = await asyncio.gather(
        *(history.fetch_version_rows(org, name, held) for name in key_names(namespace))
    )
    return {
        (str(r.memory_id), int(r.version)): r
        for rows in found
        for r in rows
        if not label_scope.holds_kept(r.input_namespaces)
    }


# ---------------------------------------------------------------- the open changes


async def _batches(
    org: str, namespace: str, *, memory_ids: Collection[str] = (), below: Place | None = None
) -> AsyncGenerator[list[Group]]:
    """The open changes asked of a memory in the caller's read scope, so a caller bound to
    one user or session reads its own (`store.open_changes`), the last asked first, of those
    the caller is served every ask of, `_BATCH` at a time: the changes whose memories one
    heads read takes. The read leaves out a change with an ask the caller's label scope does
    not admit, so it takes no place in a read and its memory costs no heads read, and each
    change read is judged again (`_served_by`), so one the read let in and the scope does
    not admit is left out. Settled ones are still in: `_unsettled` judges them. A read
    returns `OPEN_READ_MAX`, and while one judged that many the next reads those below the
    place of its last. What each read costs, and how many statements it sends, still grows
    with the changes the caller is not shown, which it groups: each caller holds the store
    figures of its request back. A caller that has what it needs stops reading."""
    label = await label_scope.scope(org, [target_of(namespace)])
    while True:
        window = await store.open_changes(
            org, namespace, memory_ids=memory_ids, read=request_scope(), label=label, below=below
        )
        served = [g for g in window.changes if _served_by(label, namespace, g.labels)]
        for start in range(0, len(served), _BATCH):
            yield served[start : start + _BATCH]
        if window.below is None:
            return
        below = window.below


async def _unsettled(
    org: str, namespace: str, groups: list[Group], heads: dict[str, list[MemoryRow]]
) -> list[Group]:
    """`groups` less those their memories settled (`_settled`), which are closed after the
    response; `heads` gains the heads of their memories."""
    settled = await _settled(org, namespace, groups, heads)
    if settled:
        create_deferred_task(_close(org, namespace, settled), name="change_requests.close")
    return [g for g in groups if g not in settled]


async def _settled(
    org: str, namespace: str, groups: Collection[Group], heads: dict[str, list[MemoryRow]]
) -> set[Group]:
    """The changes of `groups` that their memories settled, each judged by its memory's
    one shared head under the names of the namespace's key, whoever may read it, so a
    change is closed for every caller at once and a person's kept version settles none. A
    memory with a shared head under each name (a labelled write whose retirement of the
    other version failed) settles none of its changes: the caller who does not read the
    newer head is served the older one, which the change may still be asked of. `heads`
    holds the heads read so far, and gains those of `groups`."""
    ids = {g.memory_id for g in groups}
    heads |= await reads.settling_heads_by_ids(org, namespace, sorted(ids - heads.keys()))
    split = {mid for mid, found in heads.items() if len(found) > 1}
    newest = {mid: found[0] for mid, found in heads.items() if mid not in split}
    based = {
        (newest[g.memory_id].memory_key, g.base_version)
        for g in groups
        if g.action in NEEDS_BASE and g.memory_id in newest
    }
    bases = await _bases(org, namespace, based) if based else {}
    return {
        g
        for g in groups
        if g.memory_id not in split
        and is_settled(
            g.action,
            g.value_sha256,
            newest.get(g.memory_id),
            bases.get((g.memory_id, g.base_version)),
        )
    }


async def _close(org: str, namespace: str, groups: Collection[Group]) -> None:
    """Close the changes of `groups` that are settled on a current read: the replica that
    served the list may hold a request and not yet the version it was refused on."""
    try:
        with sequential_reads():
            settled = await _settled(org, namespace, groups, {})
        await store.put([store.decision_row(org, namespace, g, "closed") for g in settled])
    except Exception as e:  # noqa: BLE001 — the next read finds the changes settled again
        log.warning("settled change requests were not closed: %s", type(e).__name__)


async def _shown_total(org: str, namespace: str) -> int:
    """How many changes of the namespace wait of those the caller is shown, counted until
    the count reaches `MAX_OPEN`: of the memories it may read, with every ask served to it,
    as `_cards` shows them, so a refusal at the limit tells it nothing of a change it
    cannot list. It judges a batch at a time and stops after the batch that reaches
    `MAX_OPEN`, which refuses whatever the rest holds, so a count at the limit may pass it
    by less than a batch. It serves none of their memories, so it notes none for the
    request's audit rows (`audit_label.unnoted`). A count at the limit is kept by what
    decides the changes the caller is shown: its label scope (`LabelScope.cache_key`) and
    the user and session its read scope keeps rows to (`row_in_read_scope`), for its time
    from the count's start; one a decision dropped while it was counted is not kept
    (`TtlCache.generation`)."""
    label, read = await label_scope.scope(org, [target_of(namespace)]), request_scope()
    user = read.user_id if read.narrowed else None
    session = read.session_id if read.scope == "own_session" else None
    key = (org, namespace, label.cache_key, user, session)
    if (held := _TOTALS.get(key)) is not None:
        return held
    generation, started, total = _TOTALS.generation, time.monotonic(), 0
    readable = await _readable(org, namespace)
    heads: dict[str, list[MemoryRow]] = {}
    with audit_label.unnoted():
        async with aclosing(_batches(org, namespace)) as batches:
            async for batch in batches:
                waiting = await _unsettled(org, namespace, batch, heads)
                shown = _newest_readable(_heads_of(waiting, heads), readable)
                total += sum(1 for g in waiting if g.memory_id in shown)
                if total >= MAX_OPEN:
                    _TOTALS.put(key, total, generation=generation, started=started)
                    break
    return total


def _heads_of(
    groups: Iterable[Group], heads: Mapping[str, list[MemoryRow]]
) -> dict[str, list[MemoryRow]]:
    """The heads of `heads` of the memories `groups` names."""
    return {g.memory_id: heads[g.memory_id] for g in groups if g.memory_id in heads}


async def _cards(org: str, namespace: str) -> tuple[list[Card], bool]:
    """The first `LISTED_MAX` cards of the memories the caller may read, the one asked
    about last first, each shown by its newest shared head the caller reads
    (`_newest_readable`), of the changes the caller is served every ask of (`_batches`),
    and whether more follow. The changes are judged a batch at a time, newest first, until
    more than `LISTED_MAX` memories have a card: a memory first found after that sorts
    after them. The older changes of the memories listed are read and judged then, below
    the last change judged, with the heads already read, so a card holds every change of
    its memory."""
    readable = await _readable(org, namespace)
    heads: dict[str, list[MemoryRow]] = {}
    shown: dict[str, MemoryRow] = {}
    served: list[Group] = []
    stopped: Place | None = None
    async with aclosing(_batches(org, namespace)) as batches:
        async for batch in batches:
            waiting = await _unsettled(org, namespace, batch, heads)
            new = [g for g in waiting if g.memory_id not in shown]
            shown |= _newest_readable(_heads_of(new, heads), readable)
            served += [g for g in waiting if g.memory_id in shown]
            if len({g.memory_id for g in served}) > LISTED_MAX:
                stopped = batch[-1].place
                break
    made = cards(served, shown)
    if stopped is not None:
        listed = {c.groups[0].memory_id for c in made[:LISTED_MAX]}
        async with aclosing(_batches(org, namespace, memory_ids=listed, below=stopped)) as rest:
            async for batch in rest:
                served += await _unsettled(org, namespace, batch, heads)
        made = cards(served, shown)
    return made[:LISTED_MAX], len(made) > LISTED_MAX


async def _history(org: str, namespace: str, memory_id: str, fingerprint: str) -> History:
    """What was asked and decided of one change, as the caller may know it (`_told`)."""
    return (await _told(org, namespace, memory_id, fingerprint))[0]


async def _told(
    org: str, namespace: str, memory_id: str, fingerprint: str, own: str = ""
) -> tuple[History, store.ChangeRows]:
    """What was asked and decided of one change, as the caller may know it: its asks in the
    caller's read scope and a decision of them (`store.for_change`), and none of it when
    the caller is not served every ask of the change, one under another copy of the memory
    included (`_served`). So a change asked by a reader of what the caller may not read,
    or only of a copy of the memory its read scope does not keep, answers as one nobody
    asked for. A decision apart from the caller's asks (`apart`) is not told, and still
    decides whether the change waits, as the list judges it: a rejected change stays
    rejected for every copy. Then the rows read, whose count of asks in the caller's read
    scope, whatever their labels, and whether the asker `own` holds a row only decide the
    key a new ask is filed under (`_filed_as`)."""
    read = request_scope()
    change = await store.for_change(org, namespace, memory_id, fingerprint, read=read, own=own)
    if not await _served(org, namespace, change.labels):
        return History.of([]), change
    past = History.of(change.rows)
    if change.apart is None:
        return past, change
    return replace(past, open=History.of([*change.rows, change.apart]).open), change


def _filed_as(actor: str, own: str, change: store.ChangeRows) -> str:
    """The key a new ask of `change` is filed under: its session's or run's, `own`, while
    the caller's read scope holds fewer than `MAX_ASKS` asks of the change or `own` holds a
    row of it already, and past them its principal's ask that names neither, which
    replaces that one, so the change's rows stop growing with the sessions that ask it.
    The answer counts a caller not served every ask of the change as its one asker,
    whichever key its ask is filed under, and the statements sent are the same either way,
    so neither turns on an ask hidden from the caller. The key does: `change.stored` counts
    asks the caller is not served, so when those are erased later, the caller's asks folded
    into its principal's row show as one where they would show as several."""
    if change.stored < MAX_ASKS or change.mine:
        return own
    return requester(actor)


# ---------------------------------------------------------------- memory.suggest_change


async def suggest(input: SuggestChangeInput) -> SuggestChangeOutput:
    """File an agent's request for a person. The memory is not changed. Its statements
    read asks the caller may not be served (`_history`, `_shown_total`), so the answer
    leaves out what they cost (`request_work.withhold_store_parts`). The head is read again
    once the ask's write holds its place (`_head_stands`), so an ask whose memory a
    decision move purged from the namespace meanwhile answers 404 and stores nothing."""
    request_work.withhold_store_parts()
    await require_fleet_cached(CHANGE_REQUESTS_MIGRATION)
    if input.memory_id:
        head = await _head(input.org, input.namespace, input.memory_id)
    else:
        head = await _head_at_key(input.org, input.namespace, input.memory_key)
    if head is None:
        raise NotFoundError("no live memory has that id or key in the namespace")
    if not _guarded(head):
        raise NotProtectedError(head.memory_key)
    base = await _base_read(input, head)
    value_sha256 = sha256_value(input.value) if input.action == "text" else ""
    if is_settled(input.action, value_sha256, head, base):
        return SuggestChangeOutput(recorded=False)
    await _refuse_text(input, head)

    fp = fingerprint(input.action, input.value)
    actor, agent = writer_actor(), named(input.agent) or ""
    own = requester(actor, input.session_id, input.run_id)
    with sequential_reads():
        past, change = await _told(input.org, input.namespace, str(head.memory_id), fp, own)
        if past.rejected_on is not None:
            return SuggestChangeOutput(recorded=False, rejected_on=past.rejected_on)
        # Requests under way at once do not count each other and may pass the limit together.
        if not past.open and await _shown_total(input.org, input.namespace) >= MAX_OPEN:
            raise ChangeRequestLimitError(f"{MAX_OPEN} changes wait for a person already.")
    label = await _asker_label(input.org, head, actor)
    await _refuse_unserved(input.org, input.namespace, label)
    asker = _filed_as(actor, own, change)
    await store.put(
        [
            store.ask_row(
                RefusedChange(
                    org=input.org,
                    namespace=input.namespace,
                    memory_id=str(head.memory_id),
                    memory_key=head.memory_key,
                    version=int(input.if_version or head.version),
                    action=input.action,
                    value=input.value,
                ),
                fingerprint=fp,
                requester=asker,
                identity={
                    "agent": head.agent,
                    "user_id": head.user_id,
                    "session_id": head.session_id,
                },
                reason=input.reason,
                # "" for a version no longer stored: nobody knows what the asker read.
                base_sha256=row_content_sha256(base) if base is not None else "",
                asked_by=actor,
                asked_agent=agent,
                asked_session=named(input.session_id) or "",
                now=naive_utc_now(),
                label=label,
            )
        ],
        # Once the write holds its place, before `put` versions the row.
        admit=lambda: _head_stands(input.org, input.namespace, str(head.memory_id)),
    )
    _note(input.org, input.namespace, str(head.memory_id), [store.label_columns(label)])
    askers = {**past.askers, asker: agent}
    return SuggestChangeOutput(recorded=True, asked=len(askers), agents=len(set(askers.values())))


async def _head_stands(org: str, namespace: str, memory_id: str) -> None:
    """404 once the namespace holds no head of `memory_id` under either name of its key,
    read with sequential consistency, as `_head` reads it. Run once the write of an ask or
    a person's decision holds its place: a decision move's purge deletes the head inside
    the fence whose stripe the write takes under ClickHouse alone, and under Postgres
    before it waits for the content sends whose row committed, so a write admitted after
    either finds no head and lands in no store the decision left, where nobody would see
    it."""
    if not await reads.settling_heads_by_ids(org, namespace, [memory_id], strong=True):
        raise NotFoundError("no live memory has that id or key in the namespace")


async def _asker_label(org: str, head: MemoryRow, actor: str) -> LabelSet:
    """The label the caller's own revision of `head` would take from what its runs read
    (`write.revision_label`), refused as that revision is: 503 `derivation_pending` when a
    run record or the label state cannot be read, 422 `label_too_wide` or
    `per_item_label_over_limit`, and what its join with the row's label refuses
    (`write.revised_label`): a kind row of the namespace stored apart, `renamed_readers`,
    `person_entry_user` and the width limit. A join that only a row of the derived shadow
    carries is accepted, as memory.update_by_id hands such a revision to memory.set. One
    that names a namespace, a removal or an item waits for every live build to record
    labels (`LABEL_MIGRATION`, 503 `rollout_incomplete`), and is stored before the request
    as memory.set stores a label before its row (`labels.record_write`), so a reader's
    label scope holds its set and an accept reads its items."""
    from server.memory.app import labels
    from server.memory.app.write import StoredApart, revised_label, revision_label

    label = await revision_label(org, head)
    with suppress(StoredApart):
        # The accept writes the text alone, so its revision keeps the row's tags.
        await revised_label(org, label, head, tags=head.tags or ())
    if label.stored_apart or label.reach_removed:
        await require_fleet_cached(LABEL_MIGRATION)
        await labels.record_write(org, target_of(head.namespace), label, actor=actor)
    return label


async def _refuse_unserved(org: str, namespace: str, label: LabelSet) -> None:
    """Refuse an ask of `label` that its asker is not served: what its runs read names a
    namespace, a removal or an item its labels do not read now, as after a grant removed
    since the read. Its own list would not show the change, nor its limit count it, so it
    is refused, 422 `label_too_wide` with cause `unheld`. The ask's label is judged as a
    write judges a row it cites (`namespace_labels.citing`), by a scope built apart from
    the request's, which was built before `_asker_label` stored the label's set: a set this
    process's copy of the shadow's sets lacks, one another replica stored since the copy
    was loaded, is read by its id. 503 `label_state_unavailable`, which says nothing of a
    grant, where that scope could not read the label state, a read again may clear, or left
    the set out past a bound, which refuses the same ask again and carries no retry hint
    (as `namespace_labels.judged_at`)."""
    entry = _ask_entry(namespace, AskLabel.of(store.label_columns(label)))
    if entry is None:
        return
    try:
        async with namespace_labels.citing(org, target_of(namespace), [entry]) as scope:
            served = label_scope.admits(entry, scope)
    except namespace_labels.LabelSetsPastBound as e:
        raise namespace_labels.LabelSetsPastBound(_LABEL_PAST_BOUND, retryable=False) from e
    except namespace_labels.LabelStateUnavailable as e:
        raise namespace_labels.LabelStateUnavailable(_LABEL_STATE_UNREAD, retryable=True) from e
    if not served:
        raise LabelTooWideError(_UNHELD, namespaces=[], limit=0, cause="unheld")


_UNHELD: Final = (
    "This run read something your labels do not let you read now, so your own list of "
    "change requests would not show this one; nothing was filed. Ask from a run that read "
    "only what you can read."
)
_LABEL_STATE_UNREAD: Final = (
    "Whether you can read what this run read could not be checked; nothing was filed. Retry."
)
_LABEL_PAST_BOUND: Final = (
    "What this run read carries more label sets or item rows than one check reads, so "
    "whether you can read it was not checked; nothing was filed."
)


async def _base_read(input: SuggestChangeInput, head: MemoryRow) -> MemoryRow | None:
    """The version the caller read, `head` when it names none or that one. None when Loom no
    longer stores it."""
    version = int(input.if_version or 0)
    if version in (0, int(head.version)):
        return head
    mid = str(head.memory_id)
    bases = await _bases(input.org, input.namespace, [(head.memory_key, version)])
    return bases.get((mid, version))


async def _refuse_text(input: SuggestChangeInput, head: MemoryRow) -> None:
    """Refuse a request whose text the namespace blocks, that rewrites a `high` memory or
    that reads as a secret, which a queue every reader of the namespace opens never holds.
    One that was deleted is refused at the insert (`store.put`)."""
    if input.action == "text" and head.sensitivity == HIGH:
        raise ValidationError(
            f"`{head.memory_key}` is highly sensitive, and a request stores no text for it. "
            "Tell the user what you would change.",
            reason="high_sensitivity",
        )
    sent = [input.value] if input.action == "text" else []
    for value in [*sent, *([input.reason] if input.reason else [])]:
        if value_reads_high(value):
            raise ValidationError(
                "The request reads as a secret, and a request stores none. Tell the user.",
                reason="high_sensitivity",
            )
        await blacklist_guard.enforce_on_insert(
            org=input.org, namespace=input.namespace, value=_as_text(value)
        )


# ---------------------------------------------------------------- memory.change_requests


async def list_cards(input: ChangeRequestsInput) -> ChangeRequestsOutput:
    """The cards the caller may read, a page of them with their texts, of the first
    `LISTED_MAX` (`truncated` past them). Its statements read asks the caller may not be
    served, so the answer leaves out what they cost (`request_work.withhold_store_parts`)."""
    request_work.withhold_store_parts()
    org, namespace = input.org, input.namespace
    scope = request_scope()
    bound = ("memory.change_requests", org, namespace, scope.user_id or "", scope.session_id or "")
    after = decode_bound_cursor(input.cursor, bound) if input.cursor else None
    with sequential_reads() if input.fresh else nullcontext():
        waiting, truncated = await _cards(org, namespace)
        rest = [
            c for c in waiting if after is None or (c.last_asked, c.groups[0].memory_id) < after
        ]
        page = rest[: input.limit]
        shown = {(g.memory_id, g.fingerprint) for c in page for g in c.groups[:CARD_SUGGESTIONS]}
        # An ask filed since the page was read is shown only when it is served too.
        texts = {
            pair: asked
            for pair, asked in (await store.texts(org, namespace, shown, read=scope)).items()
            if await _served(org, namespace, [asked.label])
        }
    may_decide = bool(page) and _decides() and await row_reach(org, namespace, Role.WRITER) is True
    last = page[-1] if len(rest) > len(page) else None
    return ChangeRequestsOutput(
        cards=[_card(c, texts, may_decide=may_decide) for c in page],
        total=len(waiting),
        truncated=truncated,
        next_cursor=encode_bound_cursor(bound, last.last_asked, last.groups[0].memory_id)
        if last
        else "",
    )


def _card(
    card: Card, texts: Mapping[tuple[str, str], Asked], *, may_decide: bool
) -> ChangeRequestCard:
    head = card.head
    current = _current(head)
    suggestions = []
    for g in card.groups[:CARD_SUGGESTIONS]:
        text, reason, _ = texts.get((g.memory_id, g.fingerprint), NOT_ASKED)
        if current.withheld:  # labelled `high` after the ask, whose words are about its text
            text = reason = ""
        moved = moved_since(g, head)
        suggestions.append(
            ChangeSuggestion(
                fingerprint=g.fingerprint,
                action=g.action,
                value=json.loads(text) if text else None,
                reason=reason,
                asked=g.asked,
                agents=g.agents,
                asked_agent=g.asked_agent,
                asked_at=g.last_asked,
                changed_by=current.changed_by if moved else "",
                changed_at=current.changed_at if moved else None,
            )
        )
    return ChangeRequestCard(
        memory_id=str(head.memory_id),
        memory_key=head.memory_key,
        current=current,
        suggestions=suggestions,
        more_suggestions=len(card.groups) - len(suggestions),
        may_decide=may_decide,
    )


def _current(head: MemoryRow) -> CurrentMemory:
    """The memory as it is now; a `high` one without its text, whose reads are audited."""
    withheld = head.sensitivity == HIGH
    return CurrentMemory(
        value=None if withheld else head.value,
        withheld=withheld,
        version=int(head.version),
        version_text=str(int(head.version)),
        changed_by=str(head.actor or ""),
        changed_at=head.updated_at,
        source_class=copied_class(fenced_class(str(head.source_class or ""))),
    )


async def waiting_for_worklist(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The `change_request` kind of `namespace.worklist`: the cards as
    `memory.change_requests` counts them, capped past `LISTED_MAX`, and the first `limit`
    in its order. An entry names the memory, the newest change asked for and when, and none
    of its text. The answer leaves out what its statements cost where the org may hold a
    labelled row: the worklist refuses a token narrowed below the namespace, so only a
    label can hide an ask from its caller."""
    await request_work.withhold_store_parts_in(org)
    waiting, truncated = await _cards(org, namespace)
    return len(waiting), truncated, [_entry(c) for c in waiting[:limit]]


def _entry(card: Card) -> Entry:
    newest = card.groups[0]
    return Entry(
        kind=CHANGE_REQUEST,
        target_kind="memory",
        target_key=card.head.memory_key,
        agent=str(card.head.agent) or SENTINEL,
        ref=newest.memory_id,
        revision=None,
        state="open",
        label=f"An agent asks to {LABELS[newest.action]}",
        waiting_since=newest.last_asked,
    )


# ---------------------------------------------------------------- memory.change_request_decide


def _decides() -> bool:
    """Whether the request may decide: a person's own call, or the one user of a server
    only their machine reaches."""
    return reviewers.own_call() or bool(single_user_person())


async def decide(input: ChangeRequestDecideInput) -> ChangeRequestDecideOutput:
    """A person's decision on one asked change. An accept revises the memory as that person;
    a memory that moved since they read it is left as it is (409 MEMORY_MOVED). A change
    that does not wait answers its state whichever version the call names, so a decision
    sent again after it landed, an accept that revised the memory included, answers what
    the first call left, and so does a reject in flight beside another one. Its statements
    read a change the caller may not be served as they read one it is, so the answer
    leaves out what they cost (`request_work.withhold_store_parts`)."""
    request_work.withhold_store_parts()
    if not _decides():
        raise AuthInsufficientError(_PERSON_ONLY, reason="person_only")
    await require_fleet_cached(CHANGE_REQUESTS_MIGRATION)
    org, namespace = input.org, input.namespace
    with sequential_reads():
        head = await _head(org, namespace, input.memory_id)
        if head is None:
            raise NotFoundError("no live memory has that id in the namespace")
        group, asked = await _asked_change(input)
        if group is None:
            return await _not_waiting(input)
        if int(head.version) != input.if_version:
            raise _moved(head)
    if input.decision == "reject":
        # Rejects of one change record one at a time: the one that waited reads the change
        # again, and answers the state the other left. An accept takes no claim: the key's
        # write lock serialises the revision it writes with another accept's, and with
        # nothing of a reject, so one in flight beside a reject can record with it.
        async with leases.holding(_reject_claim(input, group), ttl_s=30, wait_s=5) as held:
            if not held:
                raise OverloadedError(_REJECT_BUSY, retry_after_s=1, reason="change_request_busy")
            with sequential_reads():
                group, _ = await _asked_change(input)
                if group is None:
                    return await _not_waiting(input)
            await _record(input, group, "rejected")
    else:
        await _accept(input, group, head, asked)
        try:
            await _record(input, group, "accepted")
        except Exception as e:  # noqa: BLE001 — the text is written, which settles the change
            log.warning("an accepted change request was not recorded: %s", type(e).__name__)
    _TOTALS.pop_where(lambda key, _: key[:2] == (org, namespace))
    _note(org, namespace, group.memory_id, [a.columns for a in group.labels])
    await audit.emit(
        "memory.change_request",
        org=org,
        namespace=namespace,
        actor=deciding_actor(),
        subject={
            "memory_id": group.memory_id,
            "decision": input.decision,
            "action": group.action,
            "fingerprint": group.fingerprint,
            "asked_by": group.asked_by,
            "asked_agent": group.asked_agent,
        },
        request_id=request_id_var.get() or "",
    )
    return ChangeRequestDecideOutput(
        decided=True, state="accepted" if input.decision == "accept" else "rejected"
    )


_REJECT_BUSY: Final = "another reject of this change is being recorded; retry shortly"


def _reject_claim(input: ChangeRequestDecideInput, group: Group) -> str:
    """The claim a reject of a waiting change holds while it reads the change again and
    records. It names the memory as the stored change does, so rejects that spell the
    memory's id in two ways take one claim."""
    change = f"{group.memory_id}/{group.fingerprint}"
    return f"memory.change_request/{input.org}/{input.namespace}/{change}"


async def _not_waiting(input: ChangeRequestDecideInput) -> ChangeRequestDecideOutput:
    """The answer for a change that does not wait: the state its decision left, or `closed`
    for an open one the memory settled, which `_close` has yet to record."""
    past = await _history(input.org, input.namespace, input.memory_id, input.fingerprint)
    return ChangeRequestDecideOutput(decided=False, state="closed" if past.open else past.state)


async def _asked_change(input: ChangeRequestDecideInput) -> tuple[Group | None, Asked]:
    """The change a decision names, None when it does not wait or the caller is not served
    every ask of it (`_served`), and for an accept of a new text its last ask, whose text
    (JSON) and label the accept writes; `NOT_ASKED` for any other decision. It waits as the
    list shows it, by its asks in the caller's read scope (`store.open_change`), and the
    label of every ask of it is judged, one under another copy of the memory than that
    scope keeps too: the decision decides the change for each asker."""
    org, namespace = input.org, input.namespace
    group = await _open_change(org, namespace, input.memory_id, input.fingerprint)
    if group is None or not await _served(org, namespace, group.labels):
        return None, NOT_ASKED
    if input.decision == "reject" or group.action != "text":
        return group, NOT_ASKED
    pair = (group.memory_id, group.fingerprint)
    texts = await store.texts(org, namespace, [pair], read=request_scope())
    asked = texts.get(pair, NOT_ASKED)
    # None: the request was erased since it was listed, or asked again since by a caller
    # whose label this one is not served.
    if not asked.text or not await _served(org, namespace, [asked.label]):
        return None, NOT_ASKED
    return group, asked


async def _open_change(org: str, namespace: str, memory_id: str, fingerprint: str) -> Group | None:
    """The change `fingerprint` of `memory_id` when it waits by its asks in the caller's
    read scope and its memory has not settled it (`_unsettled`)."""
    found = await store.open_change(org, namespace, memory_id, fingerprint, read=request_scope())
    if found is None:
        return None
    return next(iter(await _unsettled(org, namespace, [found], {})), None)


async def _record(input: ChangeRequestDecideInput, group: Group, state: State) -> None:
    """Write the person's decision on `group`, read again and versioned as an ask is once
    its write holds its place (`suggest`): a memory gone from the namespace meanwhile
    answers 404 and stores nothing."""
    now = naive_utc_now()
    await store.put(
        [
            store.decision_row(
                input.org,
                input.namespace,
                group,
                state,
                decided_by=deciding_actor(),
                # An ask of this very millisecond was read, and is decided with the rest.
                decided_at=max(now, group.last_asked),
            )
        ],
        admit=lambda: _head_stands(input.org, input.namespace, group.memory_id),
    )


async def _accept(
    input: ChangeRequestDecideInput, group: Group, head: MemoryRow, asked: Asked
) -> None:
    """Write the text (JSON) of the change's last ask, `asked`, over `head` as the person's
    own revision, which keeps the pin and the protection and takes their label joined with
    the ask's and the row's (`update.revise_fetched_row`). A pin on another row of the key,
    a lock or a label the row cannot carry refuses it as it refuses any edit of theirs, and
    the change keeps waiting. A memory changed since the person read it answers
    `MEMORY_MOVED` (not found for one deleted since), whether the revision in place found it
    (409) or `memory.set`, writing a revision whose label only the derived shadow carries,
    did (503 `ADMISSION_CONTENDED`, `write._refuse_moved_revision`); a 503 over the version
    they read is left as it is, for a resend to read again. An ask whose build recorded no
    label is refused, 422 `label_not_recorded`: its text may hold what the memory's readers
    may not read."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app.update import revise_fetched_row

    if group.action != "text":
        raise ValidationError(
            "Only a new text is accepted here. Open the memory to make this change.",
            reason="no_text",
        )
    if head.sensitivity == HIGH:
        raise ValidationError(
            "The memory is highly sensitive, so the suggested text is withheld. Reject the "
            "request, or edit the memory.",
            reason="high_sensitivity",
        )
    if not asked.label.recorded:
        raise ValidationError(UNRECORDED_TEXT, reason="label_not_recorded")
    drawn = _ask_entry(input.namespace, asked.label)
    try:
        out = await revise_fetched_row(
            MemoryUpdateByIdInput(
                org=input.org,
                memory_id=group.memory_id,
                value=json.loads(asked.text),
                char_limit=head.char_limit,  # None would drop the row's cap
            ),
            head,
            op="memory.change_request_decide",
            labelled=True,
            drawn_from=drawn,
        )
    except PreconditionFailedError as e:
        raise await _moved_now(input) from e
    except ContendedBeforeCommitError as e:
        now = await _head(input.org, input.namespace, input.memory_id)
        if now is None:
            raise NotFoundError("no live memory has that id in the namespace") from e
        if int(now.version) == input.if_version:
            raise
        raise _moved(now) from e
    if not out.updated:
        raise NotFoundError("no live memory has that id in the namespace")


async def _moved_now(input: ChangeRequestDecideInput) -> Exception:
    head = await _head(input.org, input.namespace, input.memory_id)
    if head is None:
        return NotFoundError("no live memory has that id in the namespace")
    return _moved(head)


def _moved(head: MemoryRow) -> MemoryMovedError:
    return MemoryMovedError(head.memory_key, _current(head).model_dump(mode="json"))
