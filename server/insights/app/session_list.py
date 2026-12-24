"""session.list: the coding sessions the caller may see, latest activity first, from the live
state their clients' runs keep for 30 days. A session whose client began no run is not
listed; session.receipt answers it by its id."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from server.auth.fail_closed import note_answered_unverified
from server.code.domain.agent_use_cursor import Keyset, decode_keyset, encode_keyset
from server.core.datetimes import utc_now
from server.insights.api.models_session import SessionListInput, SessionListOutput, SessionListRow
from server.insights.app.session_receipt import SessionReach, session_principals, session_reach
from server.memory.app import session_memory
from server.observability.otel import set_session_attributes
from server.tasks.app import coding_sessions
from server.tasks.app.coding_sessions import RecentSession

# As long as a closed run's live state is kept (`loom.run_state`'s TTL).
_LISTED_FOR = timedelta(days=30)  # not a setting: follows the table's TTL


async def handle_session_list(input: SessionListInput) -> SessionListOutput:
    org = input.org
    # What a cursor is bound to; `limit` may change from page to page.
    filters = {
        "org": org,
        "namespace": input.namespace,
        "repo": input.repo,
        "branch": input.branch,
    }
    after = decode_keyset(input.cursor, filters) if input.cursor else None
    until = after.until if after else utc_now()
    own = await session_principals(org)
    names = (
        [input.namespace]
        if input.namespace
        else await coding_sessions.own_run_namespaces(org, own.actors)
    )
    reach = await session_reach(org, names)
    found = (
        await coding_sessions.recent_sessions(
            org,
            reach.readable,
            # Without a namespace the list is the caller's own, an admin's too.
            admin=reach.admin if input.namespace else (),
            own_actors=own.actors,
            since=until - _LISTED_FOR,
            repo=input.repo,
            branch=input.branch,
            before=(after.at, after.sid) if after else None,
            limit=input.limit + 1,
        )
        if reach.readable
        else []
    )
    if not found:
        # Without a namespace no admin check decides what is listed.
        if reach.viewer_unverified or (input.namespace and reach.admin_unverified):
            note_answered_unverified()  # an outage of the grants is no empty list
        set_session_attributes(results=0)
        return SessionListOutput(sessions=[])
    page = found[: input.limit]
    served = await _served(org, page, reach, own.subjects)
    set_session_attributes(results=len(page))
    next_cursor = ""
    if len(found) > input.limit:
        last = page[-1]
        next_cursor = encode_keyset(Keyset(last.last_ts, last.session_id, until), filters)
    return SessionListOutput(
        sessions=[
            SessionListRow(
                session_id=s.session_id,
                client=s.client,
                own=s.actor in own.actors,
                first_ts=s.first_ts,
                last_ts=s.last_ts,
                repo=s.repo,
                branch=s.branch,
                memories_served=served[s.session_id],
            )
            for s in page
        ],
        next_cursor=next_cursor,
    )


async def _served(
    org: str, page: list[RecentSession], reach: SessionReach, own_subjects: list[str]
) -> Counter[str]:
    """How many memories each session of the page was served, where the caller sees it."""
    counts: Counter[str] = Counter()
    if not page:
        return counts
    rows = await session_memory.served_counts(
        org,
        [s.session_id for s in page],
        admin=reach.admin,
        own_subjects=own_subjects,
        # A session's first recall comes before its client begins a run.
        since=min(s.first_ts for s in page) - timedelta(hours=1),
    )
    # A session also reads in namespaces it ran nothing in, which are not checked yet.
    others = {ns for _, ns, _ in rows}.difference(reach.readable)
    readable = {*reach.readable, *(await session_reach(org, others)).readable}
    for session_id, namespace, served in rows:
        if namespace in readable:
            counts[session_id] += served
    return counts
