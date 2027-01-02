"""Where one coding session's rows lie for the caller of `session.receipt`: the runs begun in
it, the namespaces its calls were made in and those it was served memories from, each read
page by page in key order and kept where the caller reads the namespace and it is not
another person's own place (`session_reach`), at most a bound of each.

Each is a walk (`session_walk`): it reads past the namespaces the caller does not read, so
they decide neither what the receipt reads nor its cut, and past the bound a further
namespace the caller reads marks the cut where it shows the caller a row."""

from __future__ import annotations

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
from server.tasks.app.coding_sessions import SESSION_RUNS, runs_of_session
from server.tasks.domain.session_runs import SessionRun

# The namespaces of each kind one receipt reads, of those the caller reads.
NAMESPACES_MAX = store.NAMESPACES_MAX  # not a setting: what one parameter of names carries
# The furthest back a session is read, as `since_hours` bounds it.
LONGEST = timedelta(hours=4320)
_HOUR = timedelta(hours=1)


def window_since(asked: datetime, until: datetime, began: datetime | None) -> datetime:
    """Where the reads of a session's rows start: at `asked`, or an hour before `began`,
    the earliest start of the runs read, where that is earlier, since a client begins its
    run at the first prompt, after the session's first recall; never more than `LONGEST`
    before `until`."""
    return max(until - LONGEST, min(asked, began - _HOUR) if began else asked)


async def runs_walk(
    reach: session_walk.Reach,
    session_id: str,
    among: Sequence[str] | None,
    stop_at: float,
    *,
    window: tuple[datetime, datetime],
    own: Awaitable[OwnPrincipals],
) -> session_walk.Walked[SessionRun]:
    """The runs begun in the session that the caller reaches, at most SESSION_RUNS. Past
    them, a further run marks the cut where the receipt would show it: in a namespace the
    caller administers, or in one where it holds a request of its own in the session
    (`session_cost.holds_own_call`, over those runs' ids, from `window`'s asked start or
    an hour before their earliest start). `own` is a task, awaited by each such check."""
    asked, until = window

    async def page(after: tuple[str, str] | None) -> tuple[list[tuple[str, str]], list[SessionRun]]:
        return await runs_of_session(reach.org, session_id, after=after or ("", ""), among=among)

    async def run_shown(past: Sequence[SessionRun]) -> bool:
        names = sorted({run.namespace for run in past})
        if reach.administered(names):
            return True
        began = min(run.started_at for run in past)
        rows = SessionRows(
            org=reach.org,
            session_id=session_id,
            runs=tuple(sorted({run.run_id for run in past})),
            namespaces=tuple(names),
            admin=(),
            own_subjects=tuple((await own).subjects),
            since=window_since(asked, until, began),
            until=until,
        )
        return await store.holds_own_call(rows)

    return await session_walk.walk(
        reach, await page(None), page, lambda run: run.namespace, SESSION_RUNS, run_shown, stop_at
    )


async def namespaces_walks(
    reach: session_walk.Reach,
    base: SessionRows,
    among: Sequence[str] | None,
    stop_at: float,
    *,
    cut: bool,
) -> tuple[session_walk.Walked[LedgerNamespace], session_walk.Walked[str]]:
    """The namespaces the session's calls were made in, and those it was served memories
    from, that the caller reads, at most NAMESPACES_MAX of each, read with `base`'s runs
    and window. Past them, a further one where the caller is shown a call (any call of a
    namespace it administers, a request of its own elsewhere) or is served a memory
    (`session_memory.serves_any`) marks the cut; where the runs are cut already (`cut`),
    which shows the caller a run, any further one does, with no check. The two first pages
    are read side by side and checked together."""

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
        if cut or reach.administered(names):
            return True
        return await store.holds_own_call(replace(base, namespaces=tuple(names)))

    async def serving_shown(past: Sequence[str]) -> bool:
        if cut:
            return True
        rows = replace(base, namespaces=tuple(past), admin=reach.administered(past))
        return await session_memory.serves_any(rows)

    firsts: tuple[Awaitable[Any], ...] = (called(None), served(None))
    first_called, first_served = await gather_or_cancel(*firsts)
    await reach.check([*first_called[0], *first_served[0]], first=True)
    calls = await session_walk.walk(
        reach, first_called, called, _namespace, NAMESPACES_MAX, call_shown, stop_at
    )
    servings = await session_walk.walk(
        reach, first_served, served, str, NAMESPACES_MAX, serving_shown, stop_at
    )
    return calls, servings


def _namespace(call: LedgerNamespace) -> str:
    return call.namespace
