"""The namespace an op addressed by an org-wide memory id acts in, and the head it acts on."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from server.core import naming
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.logging_config import log_value
from server.core.naming import WILDCARD_REFUSED
from server.operations.base import Role

if TYPE_CHECKING:
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)


async def namespace_for_id(
    org: str, memory_id: str, role: Role = Role.VIEWER, *, strong: bool, own_actor: str = ""
) -> str | None:
    """The one namespace holding a live head of `memory_id` (restored namespaces keep the
    ids) that the caller reaches with `role`, as `one_reached_holder` answers it. A head in
    a derived shadow is its target's: the caller is authorized on the target, never on the
    reserved shadow name, and the target is answered, so the caller fetches the row through
    its label scope (a revision that moved the id leaves it under both names, which count
    once). `strong`: the holders are read current. `own_actor`: a write's writer, whose own
    shadow rows count as held (`label_scope.OWN_ACTOR_COLUMNS`)."""
    import server.memory.store as memory_repo

    stored = await memory_repo.namespaces_of_id(org, memory_id, strong=strong, own_actor=own_actor)
    holders = sorted({naming.target_of(n) for n in stored})
    return await one_reached_holder(org, holders, role)


async def one_reached_holder(
    org: str, holders: Sequence[str], role: Role = Role.VIEWER
) -> str | None:
    """The one of `holders`, the namespaces that hold a memory id, that the caller reaches
    with `role`, soft-deleted ones left out (`without_soft_deleted`); None when it reaches
    none or several, or a holder's grant or the directory could not be read."""
    return await _one_reached(org, await without_soft_deleted(org, holders), role)


async def namespace_named(org: str, namespace: str, role: Role = Role.VIEWER) -> str | None:
    """`namespace`, which an in-process caller of an op by id read the row in, when the
    caller reaches it with `role`; None when it does not or its grant could not be read,
    as `one_reached_holder` answers for one holder. The call names the namespace, so a
    soft-deleted one is reached."""
    return await _one_reached(org, [namespace], role)


async def _one_reached(org: str, namespaces: Sequence[str], role: Role) -> str | None:
    """The one of `namespaces` the caller reaches with `role`, noted for the call's ledger
    row (`request_work.note_row_namespace`); None when it reaches none or several, or,
    noted as the server's failure, when a grant could not be read."""
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified
    from server.core import request_work

    reachable: list[str] = []
    for ns in namespaces:
        verdict = await row_reach(org, ns, role)
        if verdict is None:
            note_answered_unverified()
            return None
        if verdict:
            reachable.append(ns)
    if len(reachable) != 1:
        return None
    request_work.note_row_namespace(org, reachable[0])
    return reachable[0]


async def without_soft_deleted(org: str, holders: Sequence[str]) -> list[str]:
    """`holders` without the namespaces `namespace.delete` soft-deleted, which hold no
    memory id: an op by id names no namespace, and only a call that names a soft-deleted
    one reaches it, so deleting a restored copy leaves its ids to the namespace it was
    taken from. None of them, logged and noted as the server's failure, when the directory
    cannot be read: a holder kept on a guess could be the deleted copy. An id nobody
    holds reads no directory."""
    from server.auth.fail_closed import note_answered_unverified

    if not holders:
        return []
    try:
        gone = await soft_deleted(org)
    except BackendUnavailableError as e:
        # The answer is a missing id's and a worker has no request to mark: the log names it.
        log.warning(
            "the soft-deleted namespaces of org %s could not be read (%s): "
            "a memory id held there answers as missing",
            log_value(org),
            type(e.__cause__ or e).__name__,
        )
        note_answered_unverified()
        return []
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
    """`namespace_for_id`'s rule for many ids at once: (memory id as given -> the one
    namespace holding a live head of it that the caller reaches with `role`, soft-deleted
    ones left out, whether a holder's grant or the directory could not be read). An id it
    reaches in none or several namespaces, or whose holder's grant could not be read, is
    absent, one answer for each, and every id is absent when the directory could not be
    read; the flag lets a caller that answers many ids say some went unchecked, naming
    none. One read of the heads (`LIVE_HEADS_IDS_MAX` ids at most, read current), and
    each namespace's reach asked once."""
    import server.memory.store as memory_repo
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified

    canonical: dict[str, str] = {}  # each spelling given -> the id its heads carry
    for given in memory_ids:
        try:
            canonical[given] = str(UUID(given))
        except ValueError:
            continue
    holders: dict[str, set[str]] = {}
    for head in await memory_repo.live_heads(org, sorted(set(canonical.values())), strong=True):
        if head.tombstoned_at is None:
            holders.setdefault(head.memory_id, set()).add(head.namespace)
    if holders:
        try:
            gone = await soft_deleted(org)
        except BackendUnavailableError:
            note_answered_unverified()
            return {}, True
        holders = {mid: found - gone for mid, found in holders.items()}
    verdicts: dict[str, bool | None] = {}
    for ns in sorted({ns for found in holders.values() for ns in found}):
        verdicts[ns] = await row_reach(org, ns, role)
    unverified = None in verdicts.values()
    if unverified:
        note_answered_unverified()
    held: dict[str, str] = {}
    for memory_id, found in holders.items():
        if any(verdicts[ns] is None for ns in found):
            continue
        reachable = [ns for ns in found if verdicts[ns]]
        if len(reachable) == 1:
            held[memory_id] = reachable[0]
    return {given: held[mid] for given, mid in canonical.items() if mid in held}, unverified


async def heads_with_admission(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, tuple[MemoryRow, bool]]:
    """Each live id's head in `namespace`, keyed by the id as given and read current from
    the memory authority, with whether the request's label scope admits it
    (`label_scope.admits`, as a read by id asks it): a person erasure's listing tells a
    head the caller may not be served, which it leaves out, from one deleted since, which
    it lists as gone. An id no head carries now is absent."""
    from server.core import label_scope
    from server.memory.store.reads import heads_by_ids_for_write

    heads = await heads_by_ids_for_write(org, namespace, memory_ids, strong=True)
    scope = await label_scope.scope(org, [namespace])
    return {given: (h, label_scope.admits(h, scope)) for given, h in heads.items()}


def refuse_wildcard_row(namespace: str) -> None:
    """A row stored under `*` is read and erased, never revised: a write by id names no
    namespace the transports could refuse (`gates.wildcard_refusal`), so each writer by id
    calls this on the row's own namespace."""
    if namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)


async def live_head_by_id(org: str, namespace: str, memory_id: str) -> MemoryRow | None:
    """The id's head in `namespace`, read current; None when it is gone or past its
    expiry, which a read by id does not filter."""
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    row = await memory_repo.get_by_id(
        memory_id, org=org, namespace=namespace, fresh=True, strong=True, scope=WHOLE_NAMESPACE
    )
    expired = (
        row is not None
        and row.expires_at is not None
        and to_naive_utc(row.expires_at) <= naive_utc_now()
    )
    return None if expired else row
