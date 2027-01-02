"""Where one coding session's rows lie for the caller of `session.receipt`: the runs begun in
it, the namespaces its calls were made in and those it was served memories from, each kept
where the caller reads the namespace and it is not another person's own place
(`session_reach`), at most a bound of each.

Each namespace is read page by page in name order in a walk (`session_walk`): it reads past
the namespaces the caller does not read, so they decide neither what the receipt reads nor
its cut, and past the bound a further namespace the caller reads marks the cut where it
shows the caller a row. The runs are read among the namespaces their walk kept, so how
many runs lie in another namespace costs nothing, and how many lie past their bound costs
one check."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from server.code.app import session_walk
from server.code.app.call_identity import OwnPrincipals
from server.core.background import gather_or_cancel
from server.core.session_sql import SessionRows
from server.insights.store import session_cost as store
from server.insights.store.session_cost import LedgerNamespace
from server.memory.app import session_memory
from server.tasks.app import coding_sessions
from server.tasks.domain.session_runs import RunNamespace, SessionRun

# The furthest back a session is read, as `since_hours` bounds it.
LONGEST = timedelta(hours=4320)
# How long before its first run's start a session's rows may begin: a client begins its
# run at the first prompt, after the session's first recall.
LEAD = timedelta(hours=1)


def window_since(asked: datetime, until: datetime, began: datetime | None) -> datetime:
    """Where the reads of a session's rows start: at `asked`, or `LEAD` before `began`, the
    earliest start of the runs read, where that is earlier; never more than `LONGEST`
    before `until`."""
    return max(until - LONGEST, min(asked, began - LEAD) if began else asked)


async def runs_walk(
    reach: session_walk.Reach,
    session_id: str,
    among: Sequence[str] | None,
    stop_at: float,
    *,
    window: tuple[datetime, datetime],
    own: Awaitable[OwnPrincipals],
) -> session_walk.Walked[SessionRun]:
    """The runs begun in the session that the caller reaches, at most SESSION_RUNS: those
    of the namespaces they lie in that it reaches, at most SESSION_NAMESPACES of them,
    walked first. Past either bound, a further namespace with runs marks the cut where the
    receipt would show one: one the caller administers, or one where it holds a request
    of its own in the session (`session_cost.holds_own_call` over every run there, from
    `window`'s asked start or an hour before their earliest start). `own` is a task; each
    such check waits for it, and its own time running out leaves the task running."""
    asked, until = window

    async def page(after: str | None) -> tuple[list[str], list[RunNamespace]]:
        found = await coding_sessions.run_namespaces_of_session(
            reach.org, session_id, after=after or "", among=among
        )
        return [n.namespace for n in found], found

    async def shown(past: Sequence[RunNamespace]) -> bool:
        names = [n.namespace for n in past]
        if reach.administered(names):
            return True
        rows = SessionRows(
            org=reach.org,
            session_id=session_id,
            runs=(),
            namespaces=tuple(names),
            admin=(),
            # Shielded: the walk's time running out cancels this check, not the read.
            own_subjects=tuple((await asyncio.shield(own)).subjects),
            since=window_since(asked, until, min(n.began for n in past)),
            until=until,
        )
        return await store.holds_own_call(rows, every_run=True)

    spread = await session_walk.walk(
        reach,
        await page(None),
        page,
        _run_namespace,
        coding_sessions.SESSION_NAMESPACES,
        shown,
        stop_at,
    )
    if not spread.kept:
        return session_walk.Walked([], cut=spread.cut, failed=spread.failed)
    names = [n.namespace for n in spread.kept]
    listed, runs = await coding_sessions.runs_of_session(reach.org, session_id, names)
    kept = runs[: coding_sessions.SESSION_RUNS]
    if spread.cut or len(listed) <= coding_sessions.SESSION_RUNS:
        return session_walk.Walked(kept, cut=spread.cut, failed=spread.failed)
    # The runs past the bound lie in the namespace of the last one listed and those after.
    rest = [n for n in spread.kept if n.namespace >= listed[-1][0]]
    cut, failed = await session_walk.shown_past(shown(rest), stop_at)
    return session_walk.Walked(kept, cut=cut, failed=spread.failed or failed)


async def namespaces_walks(
    reach: session_walk.Reach,
    base: SessionRows,
    among: Sequence[str] | None,
    stop_at: float,
    *,
    cut: bool,
) -> tuple[session_walk.Walked[LedgerNamespace], session_walk.Walked[str]]:
    """The namespaces the session's calls were made in, and those it was served memories
    from, that the caller reads, at most a bound of each (`session_cost.NAMESPACES_MAX`,
    `session_memory.NAMESPACES_MAX`), read with `base`'s runs and window. Past them, a
    further one where the caller is shown a call (any call of a namespace it administers,
    a request of its own elsewhere) or is served a memory (`session_memory.serves_any`)
    marks the cut. Where the runs are cut already (`cut`), a walk that holds its bound
    reads no further. The two first pages are read side by side and checked together."""

    async def called(after: str | None) -> tuple[list[str], list[LedgerNamespace]]:
        found = await store.ledger_namespaces(
            base.org,
            base.session_id,
            base.runs,
            since=base.since,
            until=base.until,
            after=after or "",
            among=among,
        )
        return [c.namespace for c in found], found

    async def served(after: str | None) -> tuple[list[str], list[str]]:
        names = await session_memory.served_namespaces(
            base.org,
            base.session_id,
            base.runs,
            since=base.since,
            until=base.until,
            after=after or "",
            among=among,
        )
        return names, names

    async def call_shown(past: Sequence[LedgerNamespace]) -> bool:
        names = [c.namespace for c in past]
        if reach.administered(names):
            return True
        return await store.holds_own_call(replace(base, namespaces=tuple(names)))

    async def serving_shown(past: Sequence[str]) -> bool:
        rows = replace(base, namespaces=tuple(past), admin=reach.administered(past))
        return await session_memory.serves_any(rows)

    firsts: tuple[Awaitable[Any], ...] = (called(None), served(None))
    first_called, first_served = await gather_or_cancel(*firsts)
    await reach.check([*first_called[0], *first_served[0]], first=True)
    calls = await session_walk.walk(
        reach,
        first_called,
        called,
        _namespace,
        store.NAMESPACES_MAX,
        call_shown,
        stop_at,
        cut=cut,
    )
    servings = await session_walk.walk(
        reach,
        first_served,
        served,
        str,
        session_memory.NAMESPACES_MAX,
        serving_shown,
        stop_at,
        cut=cut,
    )
    return calls, servings


def _run_namespace(found: RunNamespace) -> str:
    return found.namespace


def _namespace(call: LedgerNamespace) -> str:
    return call.namespace
