"""The namespace an op addressed by an org-wide memory id acts in, and the head it acts on."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from server.core import naming
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import ValidationError
from server.core.naming import WILDCARD_REFUSED
from server.operations.base import Role

if TYPE_CHECKING:
    from server.memory.store import MemoryRow


async def namespace_for_id(
    org: str, memory_id: str, role: Role = Role.VIEWER, *, strong: bool, own_actor: str = ""
) -> str | None:
    """The one namespace holding a live head of `memory_id` (restored namespaces keep the
    ids) that the caller reaches with `role`; None when it reaches none or several, or a
    holder's grant could not be read. A head in a derived shadow is its target's: the
    caller is authorized on the target, never on the reserved shadow name, and the target
    is answered, so the caller fetches the row through its label scope (a revision that
    moved the id leaves it under both names, which count once). `strong`: the holders are
    read current. `own_actor`: a write's writer, whose own shadow rows count as held
    (`label_scope.OWN_ACTOR_COLUMNS`). The one it answers is noted for the call's ledger
    row (`request_work.note_row_namespace`)."""
    import server.memory.store as memory_repo
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified
    from server.core import request_work

    stored = await memory_repo.namespaces_of_id(org, memory_id, strong=strong, own_actor=own_actor)
    reachable: list[str] = []
    for ns in sorted({naming.target_of(n) for n in stored}):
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


async def namespaces_for_ids(
    org: str, memory_ids: Sequence[str], role: Role = Role.VIEWER
) -> dict[str, str]:
    """`namespace_for_id`'s rule for many ids at once: memory id -> the one namespace
    holding a live head of it that the caller reaches with `role`. An id it reaches in
    none or several namespaces, or whose holder's grant could not be read, is absent, one
    answer for each. One read of the heads (`LIVE_HEADS_IDS_MAX` ids at most, read
    current), and each namespace's reach asked once."""
    import server.memory.store as memory_repo
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified

    holders: dict[str, set[str]] = {}
    for head in await memory_repo.live_heads(org, list(memory_ids), strong=True):
        if head.tombstoned_at is None:
            holders.setdefault(head.memory_id, set()).add(head.namespace)
    verdicts: dict[str, bool | None] = {}
    for ns in sorted({ns for found in holders.values() for ns in found}):
        verdicts[ns] = await row_reach(org, ns, role)
    if any(v is None for v in verdicts.values()):
        note_answered_unverified()
    out: dict[str, str] = {}
    for memory_id, found in holders.items():
        if any(verdicts[ns] is None for ns in found):
            continue
        reachable = [ns for ns in found if verdicts[ns]]
        if len(reachable) == 1:
            out[memory_id] = reachable[0]
    return out


async def current_heads(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, MemoryRow]:
    """Each live id's head in `namespace`, keyed by the id as given and read current from
    the memory authority, whatever the request's label scope admits: a person export
    serves a derived row's text from it, which ClickHouse may trail. An id no head carries
    now is absent."""
    from server.memory.store.reads import written_heads_by_ids

    return await written_heads_by_ids(org, namespace, memory_ids, strong=True)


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
