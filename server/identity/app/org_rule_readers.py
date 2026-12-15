"""Whether every reader of a code namespace is one the org rule admits.

The org rule admits the org's own principals to an org-readable code namespace and no
service's end user (`server.auth.authz._standard_code_read`). A namespace whose readers
are all of that kind can share content with its siblings: none of them can read
anything the org rule would not show them anyway. The code plane asks this before a
branch of a multi-branch repository reads its repository's code store
(`server.code.store.index.content_store`), through the seam `server.wiring` fills.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, NamedTuple

from server.core import grant_cache
from server.core.ttl_cache import TtlCache
from server.settings import settings

logger = logging.getLogger(__name__)

# not a setting: bounds one read; more grants than a page answers True, fail closed
_GRANT_PAGE = 5000
# not a setting: the most (org, namespace) answers kept at once
_KEPT_MAX = 10_000


class _Kept(NamedTuple):
    refresh_at: float  # monotonic: past it an ask also starts a read, and is answered
    expires: float  # monotonic: past it no ask is answered by this
    mark: int | None  # the org's grants mark when read
    answer: bool  # `outside_grant`


def _kept_ttl() -> float:
    from server.identity.app.namespace_classification import TTL_S

    return TTL_S


# Each answer carries its own refresh and expiry (`_ages`); the cache drops one at the
# latest of them and, past `_KEPT_MAX`, the least recently used.
_kept: TtlCache[tuple[str, str], _Kept] = TtlCache(
    _kept_ttl, name="identity.org_rule_kept", maxsize=_KEPT_MAX
)
# The read in flight per (org, namespace) and the mark it began at, shared by every ask
# that arrives meanwhile at that mark.
_reading: dict[tuple[str, str], tuple[asyncio.Task[bool], int | None]] = {}
# Bumped by every drop of an org (`_epoch`: of every org), so a read that began before one
# is not kept.
_generation: dict[str, int] = {}
_epoch = 0


async def only_org_rule_readers(org: str, namespace: str) -> bool:
    """The namespace is org-readable and unrestricted, and no grant on it admits a
    subject the org rule does not (`outside_grant`). Anything unknown answers False
    (fail closed), with the read that failed named in the log: the answer moves a member
    out of its store for an hour, and a silent one cannot be told from a decision."""
    try:
        from server.auth.authz import is_org_readable_code_namespace, is_store_share_open
        from server.identity.app.namespace_classification import is_restricted

        return await admits_only_org_rule(
            org,
            namespace,
            org_readable=(
                await is_org_readable_code_namespace(org, namespace)
                or await is_store_share_open(org, namespace)
            ),
            restricted=await is_restricted(org, namespace),
            kept=True,
        )
    except Exception as e:  # an unreadable rule answers False (no sharing), logged
        logger.warning(
            "code store %s/%s: the share rule could not read (%s: %s); the member "
            "does not share content until it reads",
            org,
            namespace,
            type(e).__name__,
            e,
            exc_info=True,
        )
        return False


async def admits_only_org_rule(
    org: str, namespace: str, *, org_readable: bool, restricted: bool, kept: bool = False
) -> bool:
    """The rule itself, over the facts the caller read: org-readable, unrestricted, and
    no grant that admits a subject the org rule does not. The sweep reads the facts of
    a registered entry (`only_org_rule_readers`); a registration about to write the entry
    reads them from its access settings, so both decide alike. `kept` takes the grant
    read from `kept_outside_grant` (the read path: every chunk read asks); a registration
    reads the grants itself."""
    if not org_readable or restricted:
        return False
    return not await (kept_outside_grant if kept else outside_grant)(org, namespace)


def _ages() -> tuple[float, float]:
    """(refresh after, expires after), seconds: a kept answer is refreshed beside the
    asks it answers once it is as old as the grant cache's TTL, and is never served past
    the classification snapshot's, whose age bounds how late `is_restricted` itself sees
    a restriction (`namespace_classification.TTL_S`)."""
    from server.identity.app.namespace_classification import TTL_S

    return min(settings.grant_cache_ttl_seconds, TTL_S), TTL_S


async def kept_outside_grant(org: str, namespace: str) -> bool:
    """`outside_grant`, kept per (org, namespace) so the chunk reads of a store member
    (four legs a search) do not each read the grants and the directory.

    Dropped in this process at every change of the org's grants (`grant_cache`: a grant
    written or revoked, an account that ties a person's spellings), on another process's
    change when its grants watermark moves (polled every `acl_watermark_poll_seconds`),
    and by age (`_ages`). Past its refresh age an answer is still served while a read
    renews it, so no ask waits for the grants but the first and the ones after the bound;
    past the bound the ask reads. Asks that arrive while a read is in flight share it. A
    read that raises is raised to every ask that waited on it and is not kept; a read
    that began before a drop, or while the watermark is stale, answers its askers and is
    not kept."""
    key = (org, namespace)
    mark = grant_cache.mark(org)
    now = time.monotonic()
    hit = _kept.get(key)
    if hit is not None and hit.mark == mark and now < hit.expires:
        if now >= hit.refresh_at:
            _reading_of(key, mark)
        return hit.answer
    return await asyncio.shield(_reading_of(key, mark))


def _reading_of(key: tuple[str, str], mark: int | None) -> asyncio.Task[bool]:
    """The read of `key` in flight at `mark`, or a new one. While the watermark is stale
    every ask gets a new negative mark, and a read begun then is not kept: the reads in
    flight at any stale mark are one read."""
    pending = _reading.get(key)
    if pending is not None and (pending[1] == mark or _both_stale(pending[1], mark)):
        return pending[0]
    from server.core.ch import shared_context

    task = asyncio.get_running_loop().create_task(
        _read(key, mark, _drops(key[0])), context=shared_context()
    )
    _reading[key] = (task, mark)
    task.add_done_callback(lambda t: _done(key, t))
    return task


def _both_stale(a: int | None, b: int | None) -> bool:
    return a is not None and b is not None and a < 0 and b < 0


async def _read(key: tuple[str, str], mark: int | None, generation: int) -> bool:
    answer = await outside_grant(*key)
    if _drops(key[0]) == generation and (mark is None or mark >= 0):
        now = time.monotonic()
        refresh, expires = _ages()
        _kept.put(key, _Kept(now + refresh, now + expires, mark, answer))
    return answer


def _done(key: tuple[str, str], task: asyncio.Task[bool]) -> None:
    if _reading.get(key, (None,))[0] is task:
        del _reading[key]
    if not task.cancelled():
        task.exception()  # read here: a failure no ask was left to await is not "never retrieved"


def _drops(org: str) -> int:
    return _epoch + _generation.get(org, 0)


def drop(org: str | None) -> None:
    """Forget what is kept for `org` (every org: None), and any read of it in flight."""
    global _epoch
    if org is None:
        _epoch += 1
        _kept.clear()
        _reading.clear()
        return
    _generation[org] = _generation.get(org, 0) + 1
    _kept.pop_where(lambda k, _v: k[0] == org)
    for key in [k for k in _reading if k[0] == org]:
        del _reading[key]


grant_cache.on_grants_dropped(drop)


async def outside_grant(org: str, namespace: str) -> bool:
    """A live grant on `namespace` admits a subject the org rule does not. The org rule
    admits the org's own principals and no service's end user, so a grant counts unless
    its subject is provably one of the org's: none of its spellings is a grant principal
    (an end user, a group, an agent, `everyone`, `*`), and one of them names an active
    account or a live service account of the org, or a live platform administrator
    (`grants.org_principals`). A grant to a live principal of another org, or to a subject
    nobody holds yet, counts. A grant to a principal that can no longer authenticate (an
    account deactivated or deleted, a service account revoked or expired, of this org or
    another) does not: it reads nothing, so it is neither inside nor outside. A grant to
    the org's own principal is redundant with org-readable and does not. More grants than
    one page reads answers True (fail closed).

    The creator's grant does not count either (`_creator_grant`): the creator made the
    namespace through the org's gate (`_require_same_org`), so the rule admits them, and
    a directory has no row for them (a code namespace's row carries no owner, and a
    self-service caller need hold no account), so asking it would answer "outside" for
    every self-service add. The creator is read from the registration, not from the
    grant: a grant records who gave it, and anyone who administers the namespace can give
    one to themselves. Every other grant is judged by the directory, so a registration
    and the sweep reach one answer."""
    from server.core.ch import sequential_reads

    # The answer is kept under a watermark that moved because of a write: a replica that
    # lags that write would keep a stale "inside" for the whole age.
    with sequential_reads():
        return await _outside_grant(org, namespace)


async def _outside_grant(org: str, namespace: str) -> bool:
    from server.core.principals import is_reserved_subject
    from server.identity.store import grants as grants_repo

    people = await grants_repo.people_page(org, namespace, after=None, limit=_GRANT_PAGE)
    if len(people) >= _GRANT_PAGE:
        return True
    live: list[tuple[list[str], Any]] = [
        ([s.lower() for s in (p.subject, *p.also) if s], p)
        for p in people
        if p.role and p.status == "active"
    ]
    if any(s == "*" or is_reserved_subject(s) for spellings, _ in live for s in spellings):
        return True
    ours = await grants_repo.org_principals(org, [s for spellings, _ in live for s in spellings])
    unplaced = [person for spellings, person in live if not ours.intersection(spellings)]
    if not unplaced:
        return False
    creator = await grants_repo.registered_creator(org, namespace)
    return any(not _creator_grant(person, creator) for person in unplaced)


def _creator_grant(person: Any, creator: tuple[str, datetime] | None) -> bool:
    """`person`'s grant is the admin grant the registration wrote for the namespace's
    creator (`creator`: `grants.registered_creator`): the registered creator's own
    spelling, an admin grant, dated no later than the registration. A grant given later
    is not the creator's, whoever it names and whoever wrote it, so an outsider an insider
    made an admin cannot become the creator by granting themselves again."""
    if creator is None:
        return False
    role = getattr(person, "role", "")
    if str(getattr(role, "value", role)) != "admin":
        return False
    made_by, made_at = creator
    spellings = {
        str(person.subject).lower(),
        *(str(s).lower() for s in getattr(person, "also", ())),
    }
    return made_by.lower() in spellings and person.granted_at <= made_at
