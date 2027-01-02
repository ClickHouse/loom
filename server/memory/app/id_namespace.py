"""The namespace an op addressed by an org-wide memory id acts in, and the head it acts on."""

from __future__ import annotations

import logging
from collections.abc import Coroutine, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from server.core import label_scope, naming, per_item_scope
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.logging_config import log_value
from server.core.naming import WILDCARD_REFUSED
from server.operations.base import Role

if TYPE_CHECKING:
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)

# The request's memo of the live holders `namespace_for_id` read for an id (`read_holders`).
_HOLDERS: Final = "id_namespace.holders"
# The memo of the holders above whose head of the id carries a label entry before the read
# that serves it notes one: a head in their derived shadow alone, or their own head that
# carries a removal entry.
_SHADOWED: Final = "id_namespace.shadowed"


@contextmanager
def checking_id() -> Iterator[None]:
    """Check an id and its labels without serving the source documents.

    Keep the request's row and item restrictions. A read that returns
    content checks and marks the rows it serves under its own scope.
    """
    from server.core import request_work

    if not request_work.bound() or per_item_scope.current().checks_rows:
        yield
        return
    with per_item_scope.bound(replace(per_item_scope.current(), checks_rows=True)):
        yield


async def namespace_for_id(
    org: str,
    memory_id: str,
    role: Role = Role.VIEWER,
    *,
    strong: bool,
    own_actor: str = "",
    via_request: bool = False,
) -> str | None:
    """The one namespace holding a live head of `memory_id` (restored namespaces keep the
    ids) that the caller reaches with `role`, as `one_reached_holder` answers it. A head in
    a derived shadow is its target's: the caller is authorized on the target, never on the
    reserved shadow name, and the target is answered, so the caller fetches the row through
    its label scope (a revision that moved the id leaves it under both names, which count
    once). `strong`: the holders are read current. `own_actor`: a write's writer, whose own
    shadow rows count as held (`label_scope.OWN_ACTOR_COLUMNS`).

    `via_request`, with viewer: a caller that reaches no holder still gets the target of a
    shadow where an open publication request naming it lets it read this row
    (`namespace_labels.requested_rows`), never a soft-deleted target: `namespace.delete`
    leaves the requests on its shadow open. Only a caller whose next read renders the label
    scope passes it, since that scope serves the requested version alone, and it then
    drops a row no grant of its reaches unless it is that version (`requested_only`).

    The lookup serves no row, and its checks may mark the call `mirrored`: the marks are
    kept as they are before it reads (`request_work.note_lookup_by_id`), and a call that
    then answers as for a missing row returns to them (`request_work.drop_row_namespace`)."""
    from server.core import request_work

    request_work.note_lookup_by_id()
    holders = await _holders(org, memory_id, strong=strong, own_actor=own_actor)
    request_work.memo(_HOLDERS)[(org, memory_id)] = holders
    reached = _one_reached(org, holders, await _holders_verdicts(org, holders, role))
    if reached is None and via_request and role is Role.VIEWER:
        reached = await _requested_holder(org, memory_id, holders)
    # A row held in the target's shadow alone, or held by the target with a removal entry,
    # carries a label from the lookup on, before the read that serves it notes which
    # (`request_work.note_row_in_shadow`).
    shadowed = request_work.memo(_SHADOWED).get((org, memory_id), frozenset())
    if reached is not None and reached in shadowed:
        request_work.note_row_in_shadow(org, reached)
    return reached


async def read_holders(org: str, memory_id: str) -> list[str]:
    """The live namespaces holding a head of `memory_id`, as the request's last
    `namespace_for_id` of it read them (a shadow's head counted as its target's,
    soft-deleted ones left out), so a read by id that looks past the holder it reached
    (`decision_mirror.collection_of_id`) reads none again; read now when the request read
    none."""
    from server.core import request_work

    held = request_work.memo(_HOLDERS).get((org, memory_id))
    return list(held) if held is not None else await _holders(org, memory_id, strong=False)


async def _holders(org: str, memory_id: str, *, strong: bool, own_actor: str = "") -> list[str]:
    """The live namespaces holding a head of `memory_id`, sorted: a shadow's head counted
    as its target's, soft-deleted ones left out; none for an id that is no UUID, with no
    read. `strong` and `own_actor` as `namespace_for_id` takes them. The heads are read
    across the org, those of a kept version and of a namespace the caller cannot reach too,
    so the read runs apart from the request (`_lookup_scope`, `apart_read`): a head a check
    the read could not verify left out is no holder, and marks nothing. The holders whose
    head is in their shadow alone are kept in the request's memo (`_SHADOWED`), with those
    whose head carries a removal entry where the read took the heads' label columns
    (`namespaces_of_id`'s `removed`): for a caller whose org-wide scope leaves a row out,
    and on ClickHouse for a write's writer too; a caller that holds every removal entry of
    the org reads none."""
    import server.memory.store as memory_repo

    try:
        UUID(memory_id)
    except ValueError:
        return []
    removed: set[str] = set()
    with checking_id():
        label = await _lookup_scope(org)
        stored = await apart_read(
            memory_repo.namespaces_of_id(
                org, memory_id, strong=strong, own_actor=own_actor, label=label, removed=removed
            )
        )
    from server.core import request_work

    targets = {naming.target_of(n) for n in stored}
    labelled = (targets - set(stored)) | removed
    request_work.memo(_SHADOWED)[(org, memory_id)] = frozenset(labelled)
    return await without_soft_deleted(org, sorted(targets))


# The name the lookup's private blocks keep their copies of the request's memos under.
_LOOKUP: Final = "id_namespace.lookup"


async def _lookup_scope(org: str) -> label_scope.LabelScope:
    """The request's org-wide label scope, which the lookup of an id's holders reads the
    org's heads under, read counted before the lookup's private block, with the open
    publication requests naming the caller where the scopes built inside read them
    (`namespace_labels.scopes_read_requested`, which the request's per-item scope alone
    decides): both follow the caller alone. So a gate check the scope's build could not
    verify, or requests that could not be read, mark the request answered unverified
    whatever the id's holders are, and a caller whose reads render no requested row (a
    write by id) reads no request."""
    from server.auth import namespace_labels

    if namespace_labels.scopes_read_requested():
        await namespace_labels.requested(org)
    return await label_scope.scope(org, None)


def apart_blocks(
    *, scopes: bool, shared: str = _LOOKUP
) -> tuple[AbstractContextManager[object], ...]:
    """The blocks the lookup of an id's holders runs in, with the copies of the request's
    memos kept under `shared`. A bare decision key's namespace hints run in them too, under
    a name of their own (`decision_targets.namespace_hints`), as what they read follows the
    namespaces an org-wide read found. What the lookup reads follows rows the caller may
    not read: every namespace's heads of the id, the label scope of each namespace found
    holding it, a derived shadow's target's among them, and the reach check of each holder,
    a namespace the caller cannot reach among them. So inside a request its statements
    count in none of the request's figures (`ch.uncounted_in_request`), and it reads and
    fills copies of the request's memos and of those bound to its principal, which every
    block of the request under `shared` shares (`request_work.memos_apart`,
    `context.request_memos_apart`): a label scope, a gate check, an item load or the
    publication requests a scope it builds read makes no later read of the request skip a
    statement, and the item rows its scopes load are charged to the copies' bound. It notes
    no shadow its scopes let in on the run's record (`request_work.uncollected`), and
    nothing its scopes count or leave out reaches the answer's per-item entry, while the
    collection limits their item checks read stay in a copy of the request's
    (`per_item_scope.bound` with `carries` False and `limits_apart`).

    With `scopes`, for the read of the heads, whose label scopes are built for holders the
    caller may not reach, nothing those builds note stays on the request either: no check
    a repeat of the call must pass (`request_work.handler_checks_unnoted`), no platform
    grant that admitted a gate check (`request_work.platform_access_held`), no namespace
    the audience cut (`reach.noted_apart`), no mirror an item's plan marked
    (`request_work.mirror_marks_unnoted`) and no degraded read it noted (a
    `degradations.scoped` list that is dropped). The scope of the holder the caller
    reaches is built again, counted, by the read that serves its row, which notes them.
    The reach checks of the holders keep what they note of the caller's handler checks,
    platform grants and audience on the request."""
    from server.auth import reach
    from server.auth.context import request_memos_apart
    from server.core import request_work
    from server.core.ch import uncounted_in_request
    from server.observability import degradations

    blocks: tuple[AbstractContextManager[object], ...] = (
        uncounted_in_request(memos_apart=shared),
        request_memos_apart(shared),
        request_work.uncollected(),
        per_item_scope.bound(per_item_scope.current(), carries=False, limits_apart=True),
    )
    if not scopes:
        return blocks
    return (
        *blocks,
        request_work.handler_checks_unnoted(),
        request_work.platform_access_held(),
        reach.noted_apart(reads_apart=True),
        request_work.mirror_marks_unnoted(),
        degradations.scoped(),
    )


async def apart_read[T](read: Coroutine[Any, Any, T], *, shared: str = _LOOKUP) -> T:
    """`read`, a read of the heads of ids across the org, inside `apart_blocks` with
    `scopes`, its copies of the request's memos kept under `shared`. A check it could not
    verify marks nothing, neither the request nor an enclosing
    `fail_closed.noting_unverified`: the scopes it builds are those of holders the caller
    may not reach, so a mark would follow them, and the scope the request reads the heads
    under was read before, counted (`_lookup_scope`). A head of a holder the caller
    reaches that such a check left out thus answers as no head, unmarked. A bare decision
    key's namespace hints walk the namespaces an org-wide lookup found in it too, under a
    name of their own (`decision_targets.namespace_hints`)."""
    from server.auth.fail_closed import noting_unverified

    with ExitStack() as blocks:
        for block in apart_blocks(scopes=True, shared=shared):
            blocks.enter_context(block)
        answer, _ = await noting_unverified(read, apart=True)
    return answer


async def _requested_holder(org: str, memory_id: str, holders: Sequence[str]) -> str | None:
    """The one of `holders`, the live targets holding `memory_id` (a shadow's head counted
    as its target's), whose shadow holds it under an open request naming the caller that
    lets it read it (`requested_rows`, by shadow); None for none or several."""
    from server.auth import namespace_labels
    from server.core import request_work

    try:
        mid = str(UUID(memory_id))
    except ValueError:
        return None
    rows = await namespace_labels.requested_rows(org)
    targets = [
        t for t in holders if any(r.memory_id == mid for r in rows.get(naming.shadow_of(t), ()))
    ]
    if len(targets) != 1:
        return None
    (target,) = targets
    request_work.note_row_namespace(org, target)
    return target


async def requested_only(org: str, namespace: str, row: MemoryRow) -> bool:
    """Whether `row`, read in `namespace` as `namespace_for_id` answered it with
    `via_request`, is one the caller may not be served: no grant of the caller reaches
    `namespace` and the row is not a version an open request naming the caller lets it
    read. Such a read answers as for a missing row, and as the server's failure when the
    caller's grant on `namespace` could not be read."""
    from server.auth import namespace_labels
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified

    reach = await row_reach(org, namespace, Role.VIEWER)
    if reach is True:
        return False
    rows = await namespace_labels.requested_rows(org)
    version = label_scope.row_version(row)
    if any(r.version == version for r in rows.get(str(row.namespace), ())):
        return False
    if reach is None:
        note_answered_unverified()
    return True


async def one_reached_holder(
    org: str, holders: Sequence[str], role: Role = Role.VIEWER
) -> str | None:
    """The one of `holders`, the namespaces that hold a memory id, that the caller reaches
    with `role`, soft-deleted ones left out (`without_soft_deleted`); None when it reaches
    none or several, or a holder's grant or the directory could not be read."""
    live = await without_soft_deleted(org, holders)
    return _one_reached(org, live, await _holders_verdicts(org, live, role))


async def namespace_named(org: str, namespace: str, role: Role = Role.VIEWER) -> str | None:
    """`namespace`, which an in-process caller of an op by id read the row in, when the
    caller reaches it with `role`; None when it does not or its grant could not be read,
    as `one_reached_holder` answers for one holder. The call names the namespace, so a
    soft-deleted one is reached, and no lookup by the id runs: the call's `mirrored` marks
    stay as its caller's reads set them (`request_work.note_lookup_by_id`). Its check counts
    in the request, as the check of a call that names its namespace does."""
    return _one_reached(org, [namespace], await _verdicts(org, [namespace], role))


def _one_reached(
    org: str, namespaces: Sequence[str], verdicts: Mapping[str, bool | None]
) -> str | None:
    """The one of `namespaces` the `verdicts` reach (`_only_reached`), noted for the call's
    ledger row (`request_work.note_row_namespace`)."""
    from server.core import request_work

    reached = _only_reached(namespaces, verdicts)
    if reached is not None:
        request_work.note_row_namespace(org, reached)
    return reached


async def _verdicts(org: str, namespaces: Sequence[str], role: Role) -> dict[str, bool | None]:
    """Each of `namespaces` -> whether the caller reaches it with `role`, None when its
    grant could not be read, which is noted as the server's failure."""
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified

    verdicts = {ns: await row_reach(org, ns, role) for ns in namespaces}
    if None in verdicts.values():
        note_answered_unverified()
    return verdicts


async def _holders_verdicts(org: str, holders: Sequence[str], role: Role) -> dict[str, bool | None]:
    """`_verdicts` of `holders`, the namespaces found holding an id. Which namespaces hold
    it follows rows the caller may not read, a copy restored into a namespace it cannot
    reach, and the check of such a namespace reads what the check of a reached one does not
    (its grant rows). So the checks run apart from the request, as the lookup that found
    the holders does (`apart_blocks`), and a check that answered as if refused because a
    read it needed failed marks the request answered unverified once they end, as it would
    there (`fail_closed.noting_unverified_private`). What a check notes of the caller's
    handler checks and of its platform grants stays the request's."""
    from server.auth.fail_closed import noting_unverified_private

    return await noting_unverified_private(
        _verdicts(org, holders, role), *apart_blocks(scopes=False)
    )


def _only_reached(holders: Sequence[str], verdicts: Mapping[str, bool | None]) -> str | None:
    """The one of `holders` the verdicts reach; None when they reach none or several, or
    when a holder's grant could not be read: choosing past it could pick the wrong one."""
    if any(verdicts[ns] is None for ns in holders):
        return None
    reached = [ns for ns in holders if verdicts[ns]]
    return reached[0] if len(reached) == 1 else None


async def without_soft_deleted(org: str, holders: Sequence[str]) -> list[str]:
    """`holders` without the namespaces `namespace.delete` soft-deleted, which hold no
    memory id: an op by id names no namespace, and only a call that names a soft-deleted
    one reaches it, so deleting a restored copy leaves its ids to the namespace it was
    taken from. None of them when the directory cannot be read (`_live_holders`): a holder
    kept on a guess could be the deleted copy."""
    return await _live_holders(org, holders) or []


async def _live_holders(org: str, holders: Sequence[str]) -> list[str] | None:
    """`without_soft_deleted`'s answer, None, logged and noted as the server's failure,
    when the directory cannot be read, whatever private work the check runs in, such as
    `decision_mirror.collection_of_id`'s (`fail_closed.keeping_unverified`). An id nobody
    holds reads no directory."""
    from server.auth.fail_closed import keeping_unverified, note_answered_unverified

    if not holders:
        return []
    with keeping_unverified():
        try:
            gone = await soft_deleted(org)
        except BackendUnavailableError as e:
            # The answer is a missing id's and a worker has no request to mark: the log
            # names it.
            log.warning(
                "the soft-deleted namespaces of org %s could not be read (%s): "
                "a memory id held there answers as missing",
                log_value(org),
                type(e.__cause__ or e).__name__,
            )
            note_answered_unverified()
            return None
    return [ns for ns in holders if ns not in gone]


async def soft_deleted(org: str) -> frozenset[str]:
    """The namespaces soft-deleted in `org`, from the directory's cached read, which a
    delete reaches as it reaches a fan-out (`namespace_kinds`); BackendUnavailableError
    when it cannot be read."""
    from server.identity.app import namespace_kinds

    return await namespace_kinds.deleted(org, fail_closed=True)


async def namespaces_for_ids(
    org: str, memory_ids: Sequence[str], role: Role = Role.VIEWER
) -> tuple[dict[str, str], bool]:
    """Many ids resolved at once, each by `one_reached_holder`'s rule over the namespaces
    holding a live head of it, with no namespace noted for the call's ledger row: (memory
    id as given -> the one the caller reaches with `role`; whether a holder's grant or the
    directory could not be read). Unlike `namespace_for_id`, a holder is asked under the
    name its head is stored under, never its target's: `check_authorized` refuses every
    reserved name, so an id held only in a derived shadow or a mirror is absent. An id
    reached in none or several namespaces, or whose holder's grant could not be read, is
    absent, one answer for each; when the directory could not be read every id is absent,
    logged as `without_soft_deleted` logs it. Either failure is noted as the server's, and
    the flag lets a caller that answers many ids say some went unchecked, naming none;
    neither is set for a head that a check in the read of the heads could not verify and
    so left out. One read of the heads (`LIVE_HEADS_IDS_MAX` ids at most, read current)
    and the reach checks, apart from the request as `namespace_for_id`'s are
    (`apart_read`, `_holders_verdicts`), and each namespace's reach asked once; no read
    for ids none of which is a UUID."""
    import server.memory.store as memory_repo

    canonical: dict[str, str] = {}  # each spelling given -> the id its heads carry
    for given in memory_ids:
        try:
            canonical[given] = str(UUID(given))
        except ValueError:
            continue
    if not canonical:
        return {}, False
    holders: dict[str, set[str]] = {}
    label = await _lookup_scope(org)
    heads = await apart_read(
        memory_repo.live_heads(org, sorted(set(canonical.values())), strong=True, label=label)
    )
    for head in heads:
        if head.tombstoned_at is None:
            holders.setdefault(head.memory_id, set()).add(head.namespace)
    live = await _live_holders(org, sorted({ns for found in holders.values() for ns in found}))
    if live is None:
        return {}, True
    verdicts = await _holders_verdicts(org, live, role)
    held: dict[str, str] = {}
    for memory_id, found in holders.items():
        if (ns := _only_reached(sorted(found & verdicts.keys()), verdicts)) is not None:
            held[memory_id] = ns
    found_ids = {given: held[mid] for given, mid in canonical.items() if mid in held}
    return found_ids, None in verdicts.values()


async def current_heads(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, MemoryRow]:
    """Each live id's head in `namespace`, keyed by the id as given and read current from
    the memory authority, whatever the request's label scope admits: a person export
    serves a derived row's text from it, which ClickHouse may trail. An id no head carries
    now is absent."""
    from server.memory.store.reads import heads_by_ids_for_write

    return await heads_by_ids_for_write(org, namespace, memory_ids, strong=True)


async def heads_with_admission(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, tuple[MemoryRow, bool]]:
    """`current_heads`, each with whether the request's label scope admits it
    (`label_scope.admits`, as a read by id asks it): a person erasure's listing tells a
    head the caller may not be served, which it leaves out, from one deleted since, which
    it lists as gone."""
    from server.core import label_scope

    heads = await current_heads(org, namespace, memory_ids)
    scope = await label_scope.scope(org, [namespace])
    return {given: (h, label_scope.admits(h, scope)) for given, h in heads.items()}


def refuse_wildcard_row(namespace: str) -> None:
    """A row stored under `*` is read and erased, never revised: a write by id names no
    namespace the transports could refuse (`gates.wildcard_refusal`), so each writer by id
    calls this on the row's own namespace."""
    if namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)


async def live_head_by_id(
    org: str, namespace: str, memory_id: str, *, shared: bool = False
) -> MemoryRow | None:
    """The id's head in `namespace`, read current; None when it is gone or past its
    expiry, which a read by id does not filter. With `shared`, the id's newest shared head
    the request reads under the label scope of the namespace it is stored for (`heads_by_ids`
    of `naming.target_of(namespace)` with `shared`), never a person's kept version
    (`label_scope.holds_kept`), and None with none: what a review acts on. That read alone
    notes the head it serves for the request's audit rows (`audit_label.note`), so a kept
    version the request reads beside it is not named."""
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    if shared:
        found = await memory_repo.heads_by_ids(
            org, naming.target_of(namespace), [memory_id], strong=True, shared=True
        )
        row = found.get(memory_id)
    else:
        row = await memory_repo.get_by_id(
            memory_id, org=org, namespace=namespace, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
    expired = (
        row is not None
        and row.expires_at is not None
        and to_naive_utc(row.expires_at) <= naive_utc_now()
    )
    return None if expired else row
