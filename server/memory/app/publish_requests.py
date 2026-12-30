"""Publication requests: a person whose row was kept asks the people who could disclose it
to a target to publish it there (docs/architecture/labels.md, "Publication requests").

`memory.publish_request` comes from the row's person alone, on their own call (a person's
own token over HTTP, never an agent or a bot acting for them); any other caller's row is
answered as for a missing row. It names the holders (`holders_for`): the people with the
declassify role on every item's collection whom every item's list admits, who write the
target and whom every other namespace entry of the row's label admits. With none, only
a preview of an earlier request to that destination can answer. A new request is
refused 409 `no_publisher`. A row carrying a person entry an audience read put there is
refused 422 `audience_person_entry` before any holder is chosen, and a decision's or
another kind's row whose copy would be stored apart 422 `label_too_wide`, since every
disclosure of it is refused (`disclosure.kind_disclosure_refusal`). One request is open per
row and target, on the row's version as it was opened (its `label_set_id` and
`content_sha256`) and naming the holders it was opened for: asked again of other holders,
it is opened anew. Two calls that read the same last request open the same one
(`_request_id`). None is opened until every live replica withdraws requests on a revision
(`PUBLICATION_REQUESTS_MIGRATION`).

A holder reads that version of that row alone while the request is open, and every read
checks the holder again (`still_holds`, installed as `namespace_labels`' request check):
`namespace_labels.requested` admits only the requests the caller still passes. Opening a
request moves the `PUBLICATION_REQUESTS` watermark, never the grants', so every process
counts it at the holder's next read. A holder publishes through the disclosure of the row
(`disclose_row`), which closes the request (`close_on_disclosure`), or declines it on their
own call (`memory.publish_decline`); a new version of the row withdraws it
(`withdraw_on_revision`), and the row's removal closes it as gone (`close_on_removal`). These
three close it once what they follow has landed, and a close that fails is logged and left,
since the request then names a version that is published or is no longer the row's. A list
that finds an open request whose row moved on, by such a failure or by a path that closes
none, closes it (`_close_moved_on`), so its holders stop counting it. The person's call
answers such a request of the row as withdrawn, and closes it only when it opens the next
(`_moved_on`): a dry run stores nothing.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final, cast

import server.memory.store as memory_repo
from server.auth import fail_closed, machines, namespace_labels, sharing
from server.auth.context import current_auth
from server.auth.namespace_labels import OpenRequest
from server.core import audit_label, ch, grant_cache, label_scope, naming, request_work
from server.core.background import bounded_gather
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import (
    NO_PUBLISHER_TEXT,
    AudiencePersonEntryError,
    AuthInsufficientError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import hash_text, sha256_text
from server.core.label_scope import ItemRef
from server.identity.app import readers, reviewers
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.knowledge.app import item_check
from server.memory.api.models_declassify import PublicationRequestRow
from server.memory.api.models_publish import (
    MemoryPublishDeclineInput,
    MemoryPublishDeclineOutput,
    MemoryPublishRequestInput,
    MemoryPublishRequestOutput,
    PublicationRequestView,
    RequestState,
)
from server.memory.app import disclosure, id_namespace, labels
from server.memory.app.declassify import is_bot
from server.memory.app.id_namespace import checking_id, namespace_for_id
from server.memory.domain import labels as label_rules
from server.memory.domain.worklist import (
    PUBLICATION_DECLINED,
    PUBLICATION_REQUESTED,
    Caller,
    Entry,
)
from server.memory.store import publication_requests as store
from server.memory.store.publication_requests import Request
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

# The declined requests of one person the worklist reads; past it the count is a floor.
# not a setting: a bound on one person's worklist read
DECLINED_READ_MAX: Final = 200

REQUEST_OP: Final = "memory.publish_request"
DECLINE_OP: Final = "memory.publish_decline"
# schemas/migrations/493_publication_requests.sql: once every live replica runs it, every
# revision of a kept row withdraws its requests, so a request is opened only then.
PUBLICATION_REQUESTS_MIGRATION: Final = 493
TARGET_TEXT: Final = (
    "Publish to a namespace by its own name: {target} is a reserved name no row is published to."
)
OWN_CALL_TEXT: Final = (
    "Request publication signed in as yourself, in the dashboard or with the CLI: who is asked "
    "is your decision, which an agent or a bot acting for you does not make."
)
DECLINE_OWN_CALL_TEXT: Final = (
    "Decline a publication request signed in as yourself, in the dashboard or with the CLI: "
    "the answer is your decision, which an agent or a bot acting for you does not make."
)
# A request for a kind's row whose disclosure would store it apart
# (`disclosure.kind_disclosure_refusal`).
KIND_ROW_REQUEST_TEXT: Final = (
    labels.KIND_ROW_STORED + " Published, this row would be stored under its label, which "
    "names namespaces not every reader of the target reads: {names}. No request was opened. "
    "Save the text with memory.set under a type of no kind and without the `decision` tag to "
    "publish it."
)
# The fan-out of one list's reads of the requests' rows and label scopes.
_READS_AT_ONCE: Final = namespace_labels.REQUEST_CHECKS_AT_ONCE


# --- Who could publish a row -------------------------------------------------------------


async def holders_for(
    org: str, entries: Sequence[str], items: Sequence[ItemRef], target: str
) -> tuple[str, ...]:
    """The people who could disclose a row with the label `entries` and the items `items`
    to `target`, sorted: the declassify role on every item's collection, writer on
    `target`, a place on every other namespace entry of the label and on every item's list,
    with every item's source allowing disclosure. The row's person is among them when it
    passes. () when an item's collection or source cannot be read, when a collection's
    holders cannot all be named (a grant to everyone, a group in a group), or when no one
    passes; a failed grant read raises."""
    wanted = list(dict.fromkeys(items))
    if not wanted:
        return ()
    owners = await item_check.collections_of(org, {i.mirror for i in wanted}, decision=True)
    if any(i.mirror not in owners for i in wanted):
        return ()
    if len(await item_check.disclosable(org, wanted, decision=True)) != len(wanted):
        return ()
    first, *rest = sorted(set(owners.values()))
    people = await _role_holders(org, first)
    for collection in rest:
        if not people:
            return ()
        people &= await _role_holders(org, collection)
    people = await readers.holding(org, target, "writer", people)
    for entry in entries:
        if not people:
            return ()
        if not label_scope.is_person_entry(entry):
            people = await readers.holding(
                org, label_scope.entry_namespace(entry), "viewer", people
            )
    if not people:
        return ()
    admitted = await item_check.check_for_readers(org, wanted, sorted(people))
    return tuple(sorted(admitted or ()))


async def _role_holders(org: str, collection: str) -> frozenset[str]:
    """The people who hold `collection`'s declassify role and read it: its admins
    (`admin`), or the members of the group the role names who read it."""
    role = (await namespace_labels.facts(org, [collection]))[collection].declassify_role
    if role == "admin":
        admins = await readers.people_holding(org, collection, "admin")
        if admins is None:
            log.info("declassify role holders of a collection cannot all be named")
        return admins or frozenset()
    members = (await sharing.members_by_group(org, [role])).get(role, [])
    return await readers.holding(org, collection, "viewer", members)


async def still_holds(org: str, request: OpenRequest) -> bool:
    """Whether the current request still passes the test that named it a holder of
    `request`: writer on its target, the declassify role on each item's collection, a
    place on every item's list with sources that allow disclosure (`disclosure.
    may_disclose`), and a place on every entry of the row's label but the kept one. False
    when a fact cannot be read, which marks the reply the server's."""
    try:
        if not await disclosure.writes_target(org, request.target):
            return False
        entries = await _entries(org, request.namespace, request.label_set_id)
        if entries is None:
            return False
        _, items = await labels.items_of_set(org, request.namespace, request.label_set_id)
        rights = await disclosure.may_disclose(org, items)
        if rights is None:
            # `may_disclose` answers None for a right it could not read: the server's answer.
            fail_closed.note_answered_unverified()
        if not rights:
            return False
        others = [e for e in entries if not label_scope.is_kept_entry(e)]
        return await namespace_labels.entries_admitted(org, others)
    except Exception as e:  # noqa: BLE001 — a holder whose place cannot be read is not one
        log.info("publication request check unread: %s", type(e).__name__)
        # A row hidden because the check could not be made is the server's answer.
        fail_closed.note_answered_unverified()
        return False


async def _entries(org: str, shadow: str, label_set_id: int) -> tuple[str, ...] | None:
    """The entries of the label set `label_set_id` of `shadow`: from the shadow's loaded
    sets, else by its id. None when no set holds it."""
    held = (await namespace_labels.shadow_sets(org, [shadow]))[shadow]
    for s in held.sets:
        if s.label_set_id == label_set_id:
            return s.entries
    return (await namespace_labels.sets_by_id(org, shadow, [label_set_id])).get(label_set_id)


async def named_requests(org: str) -> tuple[OpenRequest, ...]:
    """The open requests naming the caller that it still passes the test of, the newest
    first: those `namespace_labels.requested` admits, read once per request."""
    return (await namespace_labels.requested(org)).requests


async def _heads_by_shadow(
    org: str, requests: Iterable[OpenRequest], *, strong: bool = False
) -> dict[str, MemoryRow]:
    """The live head of each of `requests`' rows in the shadow it was requested in, by
    memory id: one read of the heads per shadow, `_READS_AT_ONCE` side by side, with
    sequential consistency for `strong`."""
    wanted: dict[str, list[str]] = defaultdict(list)
    for r in requests:
        wanted[r.namespace].append(r.memory_id)
    found = await bounded_gather(
        _READS_AT_ONCE,
        (
            memory_repo.heads_by_ids_for_write(org, shadow, ids, strong=strong)
            for shadow, ids in wanted.items()
        ),
    )
    return {mid: head for heads in found for mid, head in heads.items()}


def _names_head(request: OpenRequest, heads: Mapping[str, MemoryRow]) -> bool:
    """Whether the live head of `request`'s row in `heads` is the version it names."""
    head = heads.get(request.memory_id)
    return head is not None and label_scope.row_version(head) == request.row.version


async def _served(org: str, requests: Sequence[OpenRequest]) -> list[tuple[OpenRequest, MemoryRow]]:
    """Each of `requests` with its row's live head, kept when that head is the version the
    request names and the caller is served it: the caller's label scope of the request's
    target admits it (the requested version is admitted by its label set and content) and
    the request's read scope holds its user and session, each target's scope built once,
    `_READS_AT_ONCE` side by side. A request whose row moved on is listed nowhere, and closed
    (`_close_moved_on`); one the plain read only shows moved on is listed with the head the
    sequentially consistent read found."""
    if not requests:
        return []
    heads = await _heads_by_shadow(org, requests)
    if lagging := [r for r in requests if not _names_head(r, heads)]:
        heads |= await _close_moved_on(org, lagging)
    current = [r for r in requests if _names_head(r, heads)]
    scope = request_scope()
    shadows = sorted({r.namespace for r in current})
    built = await bounded_gather(
        _READS_AT_ONCE, (label_scope.scope(org, [naming.target_of(s)]) for s in shadows)
    )
    labels_of = dict(zip(shadows, built, strict=True))
    served: list[tuple[OpenRequest, MemoryRow]] = []
    for r in current:
        head = heads[r.memory_id]
        if label_scope.admits(head, labels_of[r.namespace], table="loom.memory") and (
            row_in_read_scope(scope, head.user_id, head.session_id)
        ):
            audit_label.note(head)
            served.append((r, head))
    return served


async def _close_moved_on(org: str, requests: Sequence[OpenRequest]) -> dict[str, MemoryRow]:
    """Close each of `requests` whose row's live head, read again with sequential
    consistency (a plain read may lag a version just written), is another version, as
    withdrawn, or none, as gone, in one close, and answer the heads that read found, by
    memory id, so a request whose version it finds current is listed. A path that revised
    or removed the row and left the request open (`memory.clear`, a blacklist sweep, a close
    that failed) would leave it counted for holders who can act on no version of it. The
    lists that call this, `governance.labelled_list` and `namespace.worklist`, are read ops,
    which write this repair. A read that fails answers no head, so the list leaves out
    every request a plain read showed moved on, one that read lagged included, and says so
    in `degraded`; a close that fails is logged and left for a later list."""
    try:
        heads = await _heads_by_shadow(org, requests, strong=True)
    except Exception as e:  # noqa: BLE001 — the list answers the requests a plain read shows current
        log.warning("rows of publication requests unread: %s", error_summary(e))
        degradations.partial("publication_requests", "moved_on_unconfirmed", e)
        return {}
    try:
        await _close(
            org,
            {
                r.request_id: store.WITHDRAWN if r.memory_id in heads else store.GONE
                for r in requests
                if not _names_head(r, heads)
            },
        )
    except Exception as e:  # noqa: BLE001 — the list stands; a later one closes them
        log.warning("publication requests of a row that moved on left open: %s", error_summary(e))
    return heads


async def requests_view(org: str) -> list[PublicationRequestRow]:
    """`governance.labelled_list`'s `requests`: every open request naming the caller that it
    still passes the test of (`named_requests`, at most `namespace_labels.
    REQUESTS_PER_HOLDER_MAX`, as many as whoami counts), the newest first, so the view needs
    no page. Each comes with the row's key, items and the namespaces its label keeps, read
    as the caller reads the requested version (`_served`): the rows in one read per shadow,
    their items in one read."""
    shown = await _served(org, await named_requests(org))
    if not shown:
        return []
    sets = await labels.items_of_sets(org, {(r.namespace, r.label_set_id) for r, _ in shown})
    out: list[PublicationRequestRow] = []
    for r, row in shown:
        _, items = sets[(r.namespace, r.label_set_id)]
        keeps, _ = label_scope.label_names([str(e) for e in row.input_namespaces or ()])
        out.append(
            PublicationRequestRow(
                request_id=r.request_id,
                memory_id=r.memory_id,
                title=str(row.memory_key),
                target=r.target,
                requester=r.requester,
                opened_at=r.opened_at,
                items=[disclosure.item_id(i) for i in items],
                keeps=keeps,
            )
        )
    return out


# --- The worklist -----------------------------------------------------------------------


async def requested_waiting(
    org: str, namespace: str, limit: int, caller: Caller | None
) -> tuple[int, bool, list[Entry]]:
    """The `publication_requested` entries of `namespace`: the open requests naming the
    caller to publish a row there that it still passes the test of, the oldest first, each
    while the caller is served the version it names, as the Requests view lists it
    (`_served`). Nothing under the bot rules, which publish nothing."""
    del caller  # the requests read the request's caller
    if is_bot():
        return 0, False, []
    # The cap is on the requests naming the caller across every target, not on this one's.
    named = await namespace_labels.requested(org)
    asked = [r for r in named.requests if r.target == namespace]
    found = [r for r, _ in await _served(org, asked)]
    entries = sorted(
        (
            _entry(PUBLICATION_REQUESTED, r.memory_id, r.request_id, r.requester, r.opened_at)
            for r in found
        ),
        key=lambda e: (e.waiting_since, e.ref),
    )
    return len(entries), named.capped, entries[: max(0, limit)]


async def declined_waiting(
    org: str, namespace: str, limit: int, caller: Caller | None
) -> tuple[int, bool, list[Entry]]:
    """The `publication_declined` entries of `namespace`: the caller's requests of rows
    kept there that were declined and not asked again, the newest close first. A request
    whose row `memory.publish_request` does not find there for the caller is not listed
    (`_with_kept_row`): no new request can settle it. The second value says the read of the
    declined requests stopped at `DECLINED_READ_MAX`, whatever namespace they name: the
    count is then a floor."""
    del caller  # the requests read the request's caller
    person = labels.request_person()
    if is_bot() or not person:
        return 0, False, []
    found = await store.declined_for(org, [person], DECLINED_READ_MAX)
    asked = [r for r in found if naming.target_of(r.namespace) == namespace]
    mine = await _with_kept_row(org, namespace, asked, person)
    entries = [
        _entry(
            PUBLICATION_DECLINED, r.memory_id, r.request_id, r.target, r.closed_at or r.opened_at
        )
        for r in mine
    ]
    return len(entries), len(found) >= DECLINED_READ_MAX, entries[: max(0, limit)]


async def _with_kept_row(
    org: str, namespace: str, requests: Sequence[Request], person: str
) -> list[Request]:
    """Those of `requests`, each of a row kept in `namespace`'s shadow, whose row a new
    request finds there (`_own_kept_row`, a read by id, which answers the newest row of the
    id under the namespace and its shadow that the caller's label scope admits): the row's
    live head in the shadow is kept for `person`, the caller's label scope of `namespace`
    admits it, and any live head that carries its id in `namespace` itself and that the
    scope admits is older. `memory_repo.served_heads_by_ids` states that rule, a tie going
    to the namespace's own head, for a read that serves the heads and notes each for audit:
    this list serves no row and notes none. A share, or a disclosure's copy stored in the
    shadow, is the row's next version under its id, without the kept entry. A copy stored in
    `namespace` under the row's id, as the person's own disclosure of a label that names no
    namespace stores it, stands beside the kept row, and the read by id answers the copy.
    None of a soft-deleted `namespace`, whose ids no op addressed by an id finds
    (`id_namespace.without_soft_deleted`), and BackendUnavailableError while the directory
    that says so cannot be read, which the worklist answers as a kind it could not read. A
    request whose id a second namespace the caller reaches holds live is listed, though the
    op finds no one row of it (`id_namespace.namespace_for_id`): this list reads `namespace`
    alone. Nor one of a decision's or another kind's row whose disclosure would store it
    apart (`disclosure.kind_disclosure_refusal`), which `memory.publish_request` refuses.

    One read of the shadow's heads, then, for the heads kept for `person`, the scope, and
    one read of the namespace's own heads for those the scope admits and whose disclosure
    is not refused, with no second read when every one is refused."""
    if not requests or namespace in await id_namespace.soft_deleted(org):
        return []
    shadow = naming.shadow_of(namespace)
    live = await memory_repo.heads_by_ids_for_write(org, shadow, [r.memory_id for r in requests])
    kept = {
        mid: head
        for mid, head in live.items()
        if label_rules.kept_person(label_rules.row_label(head)[0]) == person
    }
    if not kept:
        return []
    scope = await label_scope.scope(org, [namespace])

    def admitted(head: MemoryRow) -> bool:
        return label_scope.admits(head, scope, table="loom.memory")

    # A kind's row whose disclosure would store it apart: `memory.publish_request` refuses
    # every new request on it, judged on the head read, a row the scope admits.
    read = {
        mid: head
        for mid, head in kept.items()
        if admitted(head)
        and disclosure.kind_disclosure_refusal(head.memory_type, head.tags, head.input_namespaces)
        is None
    }
    copies = await memory_repo.heads_by_ids_for_write(org, namespace, list(read)) if read else {}
    return [
        r
        for r in requests
        if (head := read.get(r.memory_id)) is not None
        and (
            (copy := copies.get(r.memory_id)) is None
            or copy.version < head.version
            or not admitted(copy)
        )
    ]


def _entry(kind: str, memory_id: str, request_id: str, label: str, since: Any) -> Entry:
    return Entry(
        kind=kind,
        target_kind="publication_request",
        target_key=memory_id,
        agent="-",
        ref=request_id,
        revision=None,
        state="declined" if kind == PUBLICATION_DECLINED else "open",
        label=label,
        waiting_since=to_naive_utc(since),
    )


# --- memory.publish_request --------------------------------------------------------------


def view(request: Request) -> PublicationRequestView:
    return PublicationRequestView(
        request_id=request.request_id,
        state=cast(RequestState, request.state),
        target=request.target,
        opened_at=request.opened_at,
        closed_at=request.closed_at,
        holders=list(request.holders),
    )


def state_of(requests: Sequence[Request], target: str | None) -> Request | None:
    """The open or else the newest of `requests` (newest first) to `target`, or to any
    target for None."""
    mine = [r for r in requests if target is None or r.target == target]
    return next((r for r in mine if r.state == store.OPEN), mine[0] if mine else None)


async def _own_kept_row(org: str, memory_id: str) -> MemoryRow | None:
    """The row `memory_id` as the caller reads it, when it is kept for the caller; None for
    any other."""
    namespace = await namespace_for_id(org, memory_id, Role.VIEWER, strong=True)
    if namespace is None:
        return None
    row = await memory_repo.get_by_id(
        memory_id, org=org, namespace=namespace, fresh=True, strong=True, scope=request_scope()
    )
    if row is None or not naming.is_shadow(str(row.namespace)) or not row.label_set_id:
        return None
    entries = list(row.input_namespaces)
    if not any(label_scope.is_kept_entry(e) for e in entries):
        return None
    if label_rules.kept_person(entries) != labels.request_person():
        return None
    return row


def _request_id(
    memory_id: str, target: str, label_set_id: int, content_sha256: str, last: Request | None
) -> str:
    """The id of the request to publish this version of the row `memory_id` to `target`
    that follows `last`, the row's last request there (None for the first): two calls that
    read the same last request store the same request, which each store keeps once, and a
    request asked again after a close is a new one."""
    after = last.request_id if last is not None else ""
    key = "\n".join((memory_id, target, str(label_set_id), content_sha256, after))
    return sha256_text(key)[:32]


def _refuse_reserved(target: str) -> None:
    if naming.is_reserved_name(target) or naming.is_shadow(target):
        raise ValidationError(TARGET_TEXT.format(target=target), field="target")


def _own_call() -> bool:
    """Whether the request is the person's own: with auth off, the one person's; else a
    person's own token over the HTTP op transport (`reviewers.own_call`), never an agent's
    tool connection, a bot reading as the person or a token made for one."""
    return current_auth() is None or reviewers.own_call()


async def handle_publish_request(input: MemoryPublishRequestInput) -> MemoryPublishRequestOutput:
    """`memory.publish_request` (module docstring): with `dry_run`, the holders and the
    row's request, storing nothing; with no target, those of the row's open request's
    target. Any call but the person's own is refused 403 before anything is read."""
    if not _own_call():
        raise AuthInsufficientError(OWN_CALL_TEXT, reason="person_only")
    target = input.target
    if target is not None:
        _refuse_reserved(target)
    with checking_id():
        row = await _own_kept_row(input.org, input.memory_id)
    if row is None:
        request_work.drop_row_namespace()
        return MemoryPublishRequestOutput(found=False, dry_run=input.dry_run)
    # The op's name is written out: tests/unit/test_ledger_row_handler_namespace.py reads it.
    # A kept row's request names who can disclose its source items.
    request_work.mark_mirrored()
    await gate_row("memory.publish_request")
    org, memory_id = input.org, str(row.memory_id)
    entries = list(row.input_namespaces)
    if label_scope.holds_audience_entry(entries):
        raise AudiencePersonEntryError()
    # A kind's row whose copy would be stored apart: every holder's disclosure of it is
    # refused, so no request asks one, its dry run included.
    refused = disclosure.kind_disclosure_refusal(
        row.memory_type, row.tags, entries, text=KIND_ROW_REQUEST_TEXT
    )
    if refused is not None:
        raise refused
    label_set_id, content = int(row.label_set_id), hash_text(row.content_sha256)
    found = state_of(await store.of_row(org, memory_id), target)
    # Open on a version the row moved on from: answered as withdrawn, and closed only by the
    # call that opens the next request.
    stale, last = _moved_on(found, (label_set_id, content)), found
    if stale is not None:
        last = replace(stale, state=store.WITHDRAWN, closed_at=naive_utc_now())
    # Without a target, which only a dry run leaves out (a row kept in a personal collection
    # has none of its own), the answer names who could publish the row to the open request's
    # target now, so its person sees when the request no longer names them.
    asked_to = target or (last.target if last is not None and last.state == store.OPEN else "")
    holders: tuple[str, ...] = ()
    if asked_to:
        _, items = await labels.items_of_set(org, str(row.namespace), label_set_id)
        holders = await holders_for(org, entries, items, asked_to)
    # The author may still need the outcome of an earlier request after
    # its last reviewer lost the role, or the source changed.
    if target is not None and not holders and not (input.dry_run and last is not None):
        raise PreconditionFailedError(
            NO_PUBLISHER_TEXT.format(target=target), reason="no_publisher"
        )
    if input.dry_run or target is None:
        return MemoryPublishRequestOutput(
            dry_run=True, holders=list(holders), request=None if last is None else view(last)
        )
    # An older replica's revision of the row would leave the request open over a version
    # its holders were not asked about.
    await machines.require_fleet(ch.get_client(), PUBLICATION_REQUESTS_MIGRATION)
    if stale is not None:
        await _close(org, {stale.request_id: store.WITHDRAWN})
    asked = tuple(h.lower() for h in holders)
    if last is not None and last.state == store.OPEN:
        # Open on the row's version (`_moved_on`), but asked of other people now (a holder
        # lost a place, or someone gained one), it is opened anew: a request names those who
        # could act on it.
        if set(last.holders) == set(asked):
            return MemoryPublishRequestOutput(holders=list(holders), request=view(last))
        await _close(org, {last.request_id: store.WITHDRAWN})
    opened = Request(
        request_id=_request_id(memory_id, target, label_set_id, content, last),
        namespace=str(row.namespace),
        memory_id=memory_id,
        label_set_id=label_set_id,
        content_sha256=content,
        target=target,
        requester=labels.request_person(),
        holders=asked,
        state=store.OPEN,
        opened_at=naive_utc_now(),
    )
    await store.insert(org, opened)
    await grant_cache.changed(org, kind=namespace_labels.PUBLICATION_REQUESTS)
    return MemoryPublishRequestOutput(requested=True, holders=list(holders), request=view(opened))


def _moved_on(last: Request | None, version: tuple[int, str]) -> Request | None:
    """`last`, the row's request the call answers, when it is open on another version than
    `version`, the (label set, content hash) of the row read current; else None. A path that
    closes none (a rollback that brings back another version, a withdrawal that failed)
    leaves it open, naming a version no holder reads any more: the call answers it as
    withdrawn, so its person can ask again, and closes it only once it opens the next, after
    every refusal. Until then a holder's list closes it (`_close_moved_on`)."""
    if last is None or last.state != store.OPEN:
        return None
    return None if (last.label_set_id, last.content_sha256) == version else last


# --- Closing -----------------------------------------------------------------------------


async def _close(org: str, states: Mapping[str, str]) -> None:
    """Close each request of `states` (request id -> the state it closes as) in one store
    write, then drop the org's count of open requests here and move its watermark once, so
    no holder is still counted for one: nothing for none."""
    if not states:
        return
    await store.close(org, states, naive_utc_now())
    await grant_cache.changed(org, kind=namespace_labels.PUBLICATION_REQUESTS)


async def handle_publish_decline(input: MemoryPublishDeclineInput) -> MemoryPublishDeclineOutput:
    """`memory.publish_decline`: an open request naming the caller, which it still passes
    the test of, is declined; any other is answered as for a missing request. Any call but
    the holder's own (`_own_call`) is refused 403 before anything is read: the answer is the
    person's, as the request is. The request is read before the requests naming the caller,
    which read as none while their store does not answer (`namespace_labels.requested`): a
    decline of a request that cannot be read fails, and is not answered as for a missing
    one. Both are read for every id, so what a decline reads does not tell one id from
    another."""
    if not _own_call():
        raise AuthInsufficientError(DECLINE_OWN_CALL_TEXT, reason="person_only")
    request = await store.by_id(input.org, input.request_id)
    named = {r.request_id for r in await named_requests(input.org)}
    if request is None or request.state != store.OPEN or request.request_id not in named:
        return MemoryPublishDeclineOutput(declined=False)
    await _close(input.org, {request.request_id: store.DECLINED})
    return MemoryPublishDeclineOutput(declined=True)


async def close_on_disclosure(org: str, memory_id: str, target: str) -> None:
    """The open requests of the row `memory_id` to `target`, closed as published once the
    disclosure there is recorded. A close that fails is logged and left."""
    try:
        found = await store.of_row(org, memory_id)
        await _close(
            org,
            {
                r.request_id: store.PUBLISHED
                for r in found
                if r.state == store.OPEN and r.target == target
            },
        )
    except Exception as e:  # noqa: BLE001 — the publication stands; its version is published
        log.warning("publication requests of a published row left open: %s", error_summary(e))


async def withdraw_on_revision(
    org: str, head: Any, row: Mapping[str, Any], *, published_to: str = ""
) -> None:
    """Withdraw the open requests of a kept row `head` that the new version `row` (the same
    `memory_id`), once stored, revises with other content or another label set: the holders
    were asked about the version `row` replaced. A version that changes neither, such as a
    pin of the same value, leaves them open. Only a kept row can carry a request, so no other
    revision reads them. A withdrawal that fails is logged and left.

    `published_to`: the target of a disclosure write, whose copy of the same content
    publishes the version its requests to that target ask about. Those are left for the
    disclosure to close as published once it is recorded (`close_on_disclosure`), and the
    others are withdrawn only when the copy is stored where the kept row is, replacing it:
    one stored under the other name leaves the kept row as it was."""
    if head is None:
        return
    if not any(label_scope.is_kept_entry(e) for e in label_rules.row_label(head)[0]):
        return
    memory_id = str(label_rules.column(head, "memory_id") or "")
    if not memory_id or str(row.get("memory_id") or "") != memory_id:
        return
    same_content = hash_text(label_rules.column(head, "content_sha256")) == hash_text(
        row.get("content_sha256")
    )
    same_label = int(label_rules.column(head, "label_set_id") or 0) == int(
        row.get("label_set_id") or 0
    )
    if same_content and same_label:
        return
    but_to = ""
    if published_to and same_content:
        if str(row.get("namespace") or "") != str(label_rules.column(head, "namespace") or ""):
            return
        but_to = published_to
    try:
        await withdraw_for(org, memory_id, but_to=but_to)
    except Exception as e:  # noqa: BLE001 — the revision stands; the version asked about is gone
        log.warning("publication requests of a revised row left open: %s", error_summary(e))


async def withdraw_for(org: str, memory_id: str, *, but_to: str = "") -> None:
    """The open requests of the row `memory_id`, but those to `but_to`, closed as withdrawn:
    a new version of the row is not the one they asked about."""
    found = await store.of_row(org, memory_id)
    await _close(
        org,
        {
            r.request_id: store.WITHDRAWN
            for r in found
            if r.state == store.OPEN and (not but_to or r.target != but_to)
        },
    )


async def close_on_removal(head: Any) -> None:
    """The open requests of a kept row `head` whose tombstone just landed, closed as gone:
    no one is served the version they name any more. A close that fails is logged and left:
    a request still open admits no one to a removed row."""
    if not any(label_scope.is_kept_entry(e) for e in label_rules.row_label(head)[0]):
        return
    org = str(label_rules.column(head, "org") or "")
    memory_id = str(label_rules.column(head, "memory_id") or "")
    try:
        found = await store.of_row(org, memory_id)
        await _close(org, {r.request_id: store.GONE for r in found if r.state == store.OPEN})
    except Exception as e:  # noqa: BLE001 — the removal stands; its requests admit no one
        log.warning("publication requests of a removed row left open: %s", error_summary(e))


__all__ = [
    "KIND_ROW_REQUEST_TEXT",
    "close_on_disclosure",
    "close_on_removal",
    "declined_waiting",
    "handle_publish_decline",
    "handle_publish_request",
    "holders_for",
    "named_requests",
    "requested_waiting",
    "requests_view",
    "state_of",
    "still_holds",
    "withdraw_for",
    "withdraw_on_revision",
]
