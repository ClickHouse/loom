"""What a caller may see of coding sessions, for every read of one or of a list of them: the
namespaces they lie in, and what they were served there."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.auth.authz import readable_among, row_reach
from server.core.background import bounded_gather
from server.identity.app.namespace import others_places
from server.memory.app import session_memory
from server.observability import degradations
from server.operations.base import Role

# Admin checks in flight at once: a session can touch hundreds of namespaces.
_ADMIN_CHECKS = 32


@dataclass(frozen=True, slots=True)
class SessionReach:
    """The namespaces a caller sees sessions in, and those where it sees everyone's."""

    readable: tuple[str, ...]
    admin: tuple[str, ...]


async def session_reach(org: str, names: Iterable[str]) -> SessionReach:
    """What the caller may see of sessions in `names`: a namespace it reads that is not
    another person's own place, which an admin's role does not open either. A check that
    could not be verified counts as a refusal and is noted."""
    readable = await readable_among(org, names, unverified="session_reach_unverified")
    theirs = await others_places(org, readable)
    readable = [ns for ns in readable if ns not in theirs]
    verdicts = await bounded_gather(
        _ADMIN_CHECKS, [row_reach(org, ns, Role.ADMIN) for ns in readable]
    )
    if None in verdicts:
        degradations.partial("identity", "session_reach_unverified")
    admin = tuple(ns for ns, ok in zip(readable, verdicts, strict=True) if ok)
    return SessionReach(readable=tuple(readable), admin=admin)


async def memories_served(
    org: str,
    session_ids: Sequence[str],
    reach: SessionReach,
    own_subjects: Sequence[str],
    *,
    since: datetime,
) -> Counter[str]:
    """How many memories each of `session_ids` was served since `since`, where the caller
    sees it: everyone's reads in a namespace it administers, those of `own_subjects`
    elsewhere."""
    counts: Counter[str] = Counter()
    if not session_ids:
        return counts
    rows = await session_memory.served_counts(
        org, session_ids, own_subjects=own_subjects, since=since
    )
    # A session also reads in namespaces it ran nothing in, which are not checked yet.
    others = await session_reach(org, {ns for _, ns, _, _ in rows}.difference(reach.readable))
    readable = {*reach.readable, *others.readable}
    admin = {*reach.admin, *others.admin}
    for session_id, namespace, everyones, own in rows:
        if namespace in readable:
            counts[session_id] += everyones if namespace in admin else own
    return counts
