"""session.list: the coding sessions the caller may see, latest activity first, from the live
state their clients' runs keep for 30 days. A session whose client began no run is not
listed; session.receipt answers it by its id."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from server.code.app.call_identity import own_principals
from server.code.app.spans import set_code_span_attributes
from server.code.domain.agent_use_cursor import Keyset, decode_keyset, encode_keyset
from server.core.datetimes import utc_now
from server.insights.api.models_session import SessionListInput, SessionListOutput, SessionListRow
from server.insights.app.session_receipt import SessionReach, session_reach
from server.memory.app import session_memory
from server.memory.app.provenance import label_actor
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
    own = await own_principals(org)
    # With sign-in off no caller has a principal, and every run is stamped with the same
    # placeholder: they are the one user's.
    actors = own.actors or [label_actor()]
    names = (
        [input.namespace]
        if input.namespace
        else await coding_sessions.own_run_namespaces(org, actors)
    )
    reach = await session_reach(org, names)
    if not reach.readable:
        return SessionListOutput(sessions=[])
    found = await coding_sessions.recent_sessions(
        org,
        reach.readable,
        # Without a namespace the list is the caller's own, an admin's too.
        admin=reach.admin if input.namespace else (),
        own_actors=actors,
        since=until - _LISTED_FOR,
        repo=input.repo,
        branch=input.branch,
        before=(after.at, after.sid) if after else None,
        limit=input.limit + 1,
    )
    page = found[: input.limit]
    served = await _served(org, page, reach, own.subjects)
    set_code_span_attributes(kind="session_list", results=len(page))
    next_cursor = ""
    if len(found) > input.limit:
        last = page[-1]
        next_cursor = encode_keyset(Keyset(last.last_ts, last.session_id, until), filters)
    return SessionListOutput(
        sessions=[
            SessionListRow(
                session_id=s.session_id,
                client=s.client,
                own=s.actor in actors,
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
