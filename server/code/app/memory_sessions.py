"""The memory half of `code.agent_sessions`: the sessions of the scope's repositories that used
only memory, and how many memories each session of a page was served.

The code index knows a session by its code rows. One with none is found by its run, which
names the repository it worked in, and which `loom.run_state` keeps for 30 days. It lies in
memory namespaces, whose readers and administrators are others than the code namespaces'
(`session_reach`), so the two lists are read apart and merged into one order: a statement
over both would mix two access rules. The namespaces of the scope's runs are read page by
page past those the caller does not read (`session_walk`), so they fill no bound."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from server.auth.directory import repositories_read_once
from server.code.app import session_walk
from server.code.app.call_identity import OwnPrincipals
from server.code.app.coding_session_reach import SessionReach, memories_served, session_reach
from server.code.domain.agent_use import (
    Position,
    SessionActivity,
    Window,
    merge_sessions,
    position,
)
from server.code.store.index import CodeRepo
from server.core.naming import DECLARED_ID
from server.observability import degradations
from server.tasks.app import coding_sessions
from server.tasks.app.coding_sessions import RecentSession

OP = "code.agent_sessions"
# The reads of the runs one page takes at most: where most sessions also read code, a read
# can hold none that used only memory.
_ROUNDS = 4  # not a setting: bounds what one page reads


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    """Whose sessions a page asks for, and of which repositories."""

    org: str
    repo_ids: list[str]
    branch: str  # the git branch the session's run names; '' for any
    client: str  # '' for any
    window: Window
    code_namespaces: list[str]  # every one of the scope, active in the window or not
    code_admin: list[str]  # those of them the caller is admin on
    own: OwnPrincipals


@dataclass(frozen=True, slots=True)
class SessionPage:
    sessions: list[SessionActivity]
    served: Counter[str]  # by session id
    next_at: Position | None  # None at the end


async def with_memory(
    q: MemoryQuery, code: Sequence[SessionActivity], before: Position | None, limit: int
) -> SessionPage:
    """The page after `before` of both kinds of session, with what each was served. `code` is
    the code half's page, one session longer when more follow."""
    if q.repo_ids:
        # The listed reach and the gate read the org's repository registry once between them.
        with repositories_read_once():
            reach = await _repo_reach(q)
    else:
        reach = await session_reach(q.org, [])
    # A memory session past the last code session is not on this page.
    floor = position(code[-1]) if len(code) > limit else None
    memory, served, read_to = await _memory_only(q, reach, before, floor, limit + 1)
    page, next_at = merge_sessions(code, memory, read_to, limit)
    # Those left have code rows: counted over the window, as their other counts are, since a
    # recall can come hours before the first code row.
    served += await memories_served(
        q.org,
        [s.session_id for s in page if s.session_id not in served],
        reach,
        q.own.subjects,
        since=q.window.since,
    )
    return SessionPage(page, served, next_at)


async def _repo_reach(q: MemoryQuery) -> SessionReach:
    """The caller's reach over the namespaces the scope's sessions ran in, those it reads, at
    most REPO_NAMESPACES of them, those of its own runs first. A further one it reads, or a
    page past the first that could not be read, notes `memory_sessions_capped`."""
    reach = session_walk.Reach(q.org)
    among = await session_walk.listed_reach(q.org)

    async def page(after: tuple[int, str] | None) -> tuple[list[tuple[int, str]], list[str]]:
        return await coding_sessions.repo_run_namespaces(
            q.org, q.repo_ids, q.own.actors, after=after, among=among
        )

    async def any_namespace(past: Sequence[str]) -> bool:
        return True

    walked = await session_walk.walk(
        reach,
        await page(None),
        page,
        str,
        coding_sessions.REPO_NAMESPACES,
        any_namespace,
        session_walk.deadline(OP),
    )
    if walked.cut or walked.failed is not None:
        degradations.partial("code_index", "memory_sessions_capped", walked.failed or "")
    return reach.of(walked.kept)


async def _memory_only(
    q: MemoryQuery,
    reach: SessionReach,
    before: Position | None,
    floor: Position | None,
    need: int,
) -> tuple[list[SessionActivity], Counter[str], Position | None]:
    """The sessions between `floor` and `before` that were served a memory and have no code
    row the caller sees: `need` of them or more when there are as many, and what each was
    served. The third part is how far the runs were read, when that stopped short."""
    kept: list[SessionActivity] = []
    served: Counter[str] = Counter()
    if not reach.readable:
        return kept, served, None
    size = 2 * need
    for _ in range(_ROUNDS):
        found = await coding_sessions.recent_sessions(
            q.org,
            reach.readable,
            admin=reach.admin,
            own_actors=q.own.actors,
            since=q.window.since,
            repo_ids=q.repo_ids,
            branch=q.branch,
            clients=[q.client] if q.client else (),
            before=before,
            after=floor,
            limit=size,
        )
        counts = await _served_without_code(q, reach, found)
        served += counts
        kept += [_activity(s) for s in found if counts[s.session_id]]
        if len(kept) >= need or len(found) < size:
            return kept, served, None
        before = (found[-1].last_ts, found[-1].session_id)
    degradations.partial("code_index", "memory_sessions_capped")
    return kept, served, before


async def _served_without_code(
    q: MemoryQuery, reach: SessionReach, found: Sequence[RecentSession]
) -> Counter[str]:
    """What each of `found` with no code row was served."""
    # A run may name any session; one that breaks the id rule has no timeline to open.
    ids = [s.session_id for s in found if DECLARED_ID.fullmatch(s.session_id)]
    if not ids:
        return Counter()
    with_code = await CodeRepo().sessions_with_code(
        q.org,
        q.window,
        ids,
        namespaces=q.code_namespaces,
        admin_ns=q.code_admin,
        own=q.own.actors,
    )
    # A run active in the window may have begun before it, and a session's first recall comes
    # before its client begins a run.
    began = min(s.first_ts for s in found) - timedelta(hours=1)
    return await memories_served(
        q.org,
        [sid for sid in ids if sid not in with_code],
        reach,
        q.own.subjects,
        since=min(q.window.since, began),
    )


def _activity(session: RecentSession) -> SessionActivity:
    return SessionActivity(
        session_id=session.session_id,
        client=session.client,
        actor=session.actor,
        first_ts=session.first_ts,
        last_ts=session.last_ts,
        namespaces=[],
        checked=0,
        answered=0,
        re_ran=0,
        worked_around=0,
        mcp_calls=0,
    )
