"""What a caller may see of coding sessions, for every read of one or of a list of them: the
namespaces they lie in, and what they were served there. A lookup of one request's receipts
(`run.reliance` by request id) reads the same reach of the namespace it names."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.auth.authz import row_reach
from server.core.background import bounded_gather
from server.identity.app.namespace import others_places
from server.memory.app import session_memory
from server.observability import degradations
from server.operations.base import Role

# Grant checks in flight at once: a session can touch hundreds of namespaces.
_CHECKS = 32


@dataclass(frozen=True, slots=True)
class SessionReach:
    """The namespaces a caller sees sessions in, and those where it sees everyone's; whether
    a check of the first, or of the second, could not be verified, and counted as a
    refusal."""

    readable: tuple[str, ...]
    admin: tuple[str, ...]
    viewer_unverified: bool
    admin_unverified: bool

    @property
    def unverified(self) -> bool:
        return self.viewer_unverified or self.admin_unverified


async def session_reach(org: str, names: Iterable[str]) -> SessionReach:
    """What the caller may see of sessions in `names`, the namespaces asked about: a
    namespace it reads that is not another person's own place, which an admin's role does
    not open either. A check that could not be verified counts as a refusal, is noted, and
    says so (`viewer_unverified`, `admin_unverified`), so an answer it leaves empty can say
    the request is the server's."""
    asked = sorted(set(names))
    seen = await bounded_gather(_CHECKS, [row_reach(org, ns, Role.VIEWER) for ns in asked])
    readable = [ns for ns, ok in zip(asked, seen, strict=True) if ok]
    theirs = await others_places(org, readable)
    readable = [ns for ns in readable if ns not in theirs]
    verdicts = await bounded_gather(_CHECKS, [row_reach(org, ns, Role.ADMIN) for ns in readable])
    reach = SessionReach(
        readable=tuple(readable),
        admin=tuple(ns for ns, ok in zip(readable, verdicts, strict=True) if ok),
        viewer_unverified=None in seen,
        admin_unverified=None in verdicts,
    )
    if reach.unverified:
        degradations.partial("identity", "session_reach_unverified")
    return reach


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
    elsewhere, and where its label scope may hide a row, only the memories whose every row
    it is served (`session_memory.judged_counts`)."""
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
    rows = await session_memory.judged_counts(
        org, session_ids, rows, readable, own_subjects=own_subjects, since=since
    )
    for session_id, namespace, everyones, own in rows:
        counts[session_id] += everyones if namespace in admin else own
    return counts
