"""A walk of where a listing's rows lie for its caller: keys read page by page in key order,
each naming a namespace, and kept where the caller reads the namespace and it is not
another person's own place (`session_reach`), at most a bound. It serves `session.receipt`
(`server/insights/app/session_pages.py`) and the memory half of `code.agent_sessions`.

A walk reads past the namespaces the caller does not read, so they decide neither what the
listing reads nor whether it is cut. Past the bound it reads on until a further namespace
the caller reads shows it a row, which marks the cut, or the pages end. The first page is
the request's own read; a page past it runs as private work inside the walk's seconds, and
its grant checks note nothing: whether there is such a page follows namespaces the caller
may not read. A page past the first that fails, runs out of time, or meets a grant check
that could not be verified ends the walk with what it kept and no cut.

Where the caller's token lists the namespaces it can read (`listed_reach`), every page is
read among them alone, so a namespace outside the list is never walked; elsewhere the pages
cover every namespace of the org. Either way how long a walk takes, and whether one runs
out of time, can follow namespaces the caller does not read: a listed token's list holds
repositories and collections it may hold no grant on, and those still fill pages."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from server.auth.context import current_auth, named_claims
from server.auth.directory import ClassificationUnavailable, directory
from server.code.app.coding_session_reach import SessionReach, session_reach
from server.core.ch import op_named, statement_timeout
from server.core.diagnostics import private_work
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.observability import degradations
from server.observability.budgets import judged_budget_ms, request_time_left_s
from server.settings.catalog import OP_BUDGETS_P99_MS

# not a setting: the least a walk is given when the op's budget is nearly spent
_MIN_WALK_S = 0.5


@dataclass(frozen=True, slots=True)
class Walked[T]:
    """What one walk kept, in key order, at most its bound; whether a further namespace the
    caller reads shows it a row (`cut`); and the error of a page past the first that ended
    the walk early, with no cut marked (`failed`)."""

    kept: list[T]
    cut: bool = False
    failed: Exception | None = None


class Reach:
    """The caller's reach over the namespaces the walks met, each checked once
    (`session_reach`). A check of a first page notes what it could not verify, as any
    request's does; one past it notes nothing and raises instead."""

    def __init__(self, org: str) -> None:
        self.org = org
        self._checked: set[str] = set()
        self._readable: set[str] = set()
        self._admin: set[str] = set()
        self._viewer_unverified = False
        self._admin_unverified = False

    def reads(self, namespace: str) -> bool:
        return namespace in self._readable

    def administered(self, names: Iterable[str]) -> tuple[str, ...]:
        return tuple(sorted(self._admin.intersection(names)))

    async def check(self, names: Iterable[str], *, first: bool) -> None:
        """Checks those of `names` not checked yet. Past a first page, a check that could
        not be verified raises `BackendUnavailableError`, and none is noted."""
        fresh = set(names) - self._checked
        if not fresh:
            return
        if first:
            found = await session_reach(self.org, fresh)
            self._viewer_unverified |= found.viewer_unverified
            self._admin_unverified |= found.admin_unverified
        else:
            with degradations.scoped():
                found = await session_reach(self.org, fresh)
            if found.unverified:
                raise BackendUnavailableError(
                    "a grant check of a namespace past the first page could not be verified"
                )
        self._checked |= fresh
        self._readable.update(found.readable)
        self._admin.update(found.admin)

    def of(self, names: Iterable[str]) -> SessionReach:
        """The reach over `names`, namespaces the walks kept, with what the first pages'
        checks could not verify."""
        readable = sorted(set(names) & self._readable)
        return SessionReach(
            readable=tuple(readable),
            admin=self.administered(readable),
            viewer_unverified=self._viewer_unverified,
            admin_unverified=self._admin_unverified,
        )


def deadline(op: str) -> float:
    """When a walk's pages past the first stop: what is left of the op's budget, at least
    `_MIN_WALK_S`, and with no request's budget bound the op's own budget."""
    left = request_time_left_s(op)
    if math.isinf(left):
        left = judged_budget_ms(op, OP_BUDGETS_P99_MS[op]) / 1000.0
    return time.monotonic() + max(_MIN_WALK_S, left)


async def listed_reach(org: str) -> list[str] | None:
    """The namespaces of `org` the caller's reach can hold where its token lists them: a
    scoped token's claims (`named_claims`, its `ns_roles`), which its gate takes roles from
    alone, and `org`'s repositories, which such a token may read by grant too; a collection
    opens by grant whatever it lists (`session_sql.among_bound`). None where the gate admits
    past a list (a flat, delegated or wildcard token, or sign-in off) or the repositories
    cannot be read: the walks then read every namespace of the org."""
    auth = current_auth()
    if auth is None or auth.creator or not auth.has_ns_roles():
        return None
    claimed = [ns for ns, _role in auth.ns_roles] if auth.claims_org(org) else []
    if "*" in auth.namespaces or "*" in claimed:
        return None
    try:
        repositories = await directory().repositories(org)
    except ClassificationUnavailable:
        return None
    return sorted({*named_claims(auth, org), *claimed, *repositories})


async def walk[K, T](
    reach: Reach,
    first: tuple[Sequence[K], Sequence[T]],
    page: Callable[[K | None], Coroutine[Any, Any, tuple[Sequence[K], Sequence[T]]]],
    namespace: Callable[[T], str],
    cap: int,
    shown: Callable[[Sequence[T]], Coroutine[Any, Any, bool]],
    stop_at: float,
) -> Walked[T]:
    """The items the caller reaches, from `first`, the first page (`page` with no key: the
    keys it lists in order, one past `cap` when more follow, and the items among them),
    and the pages after it (`page` after the last key of the one before), at most `cap`.
    Past those, a further item the caller reaches that `shown` says shows it a row marks
    the cut. The pages past the first, and every `shown` check, run as private work, each
    inside what is left until `stop_at`, a `time.monotonic()` reading."""
    listed, items = first
    await reach.check((namespace(i) for i in items), first=True)
    kept: list[T] = []
    while True:
        reached = [i for i in items if reach.reads(namespace(i))]
        room = cap - len(kept)
        kept += reached[:room]
        past = reached[room:]
        more = len(listed) > cap
        if not past and not more:
            return Walked(kept)
        try:
            with private_work(logs_after=True), op_named():
                cut: bool = await _bounded(shown(past), stop_at) if past else False
                if cut:
                    return Walked(kept, cut=True)
                if not more:
                    return Walked(kept)
                listed, items = await _bounded(page(listed[-1]), stop_at)
                await _bounded(reach.check((namespace(i) for i in items), first=False), stop_at)
        except Exception as e:  # noqa: BLE001 — a page past the first never fails the receipt
            return Walked(kept, failed=e)


async def _bounded[T](work: Coroutine[Any, Any, T], stop_at: float) -> T:
    """`work`'s answer, or `BackendTimeoutError` once `stop_at` passes: its statements take
    what is left as their deadline, and whatever is still running then is cancelled."""
    left = stop_at - time.monotonic()
    if left <= 0:
        work.close()
        raise BackendTimeoutError("the pages past the first ran out of time")
    try:
        with statement_timeout(left):
            async with asyncio.timeout(left):
                return await work
    except TimeoutError as e:
        raise BackendTimeoutError("the pages past the first ran out of time") from e
