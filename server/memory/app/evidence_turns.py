"""memory.evidence's turn rows and the recorded turn each one opens.

An extracted turn's evidence row holds the request's session_id, which is the thread id a
plugin records the session under in Conversations, and its metadata `msg_id` names the turn
in that thread. A link is served only for a live thread the caller can read, and a turn id
only for a live message, so an item never names a conversation the caller cannot open.
"""

from __future__ import annotations

from typing import Any

from server.identity.domain.read_scope import ReadFilters, scope_and
from server.knowledge.app.conversations import readable_turns
from server.memory.api.models_lifecycle import MemoryEvidenceInput

# The identity default of a request with no session: it names no thread.
_NO_SESSION = ("", "-")


async def evidence_rows(
    ch: Any, input: MemoryEvidenceInput, ids: list[str], scope: ReadFilters
) -> dict[str, dict[str, Any]]:
    """The live evidence rows of `ids` by id, each with the `thread_id` and `msg_id` it
    opens ("" for none). Versioned, not FINAL: the latest row per id."""
    if not ids:
        return {}
    params: dict[str, Any] = {"o": input.org, "n": input.namespace, "ids": ids}
    rows = await ch.query_all(
        "SELECT toString(evidence_id) AS eid, argMax(role, created_at) AS role, "
        "argMax(observed_at, created_at) AS observed_at, "
        "argMax(content, created_at) AS content, "
        # Not aliased `session_id`: a narrowed scope filters that column in WHERE.
        "argMax(session_id, created_at) AS ev_session, "
        "JSONExtractString(argMax(metadata, created_at), 'msg_id') AS turn_id, "
        "argMax(tombstoned_at, created_at) AS tomb_latest "
        "FROM loom.memory_evidence "
        "WHERE org = {o:String} AND namespace = {n:String} "
        "AND evidence_id IN {ids:Array(UUID)}"
        + scope_and(scope, params)
        + " GROUP BY evidence_id HAVING tomb_latest IS NULL",
        params,
    )
    asked: dict[str, set[str]] = {}
    for r in rows:
        thread = str(r.get("ev_session") or "")
        if thread not in _NO_SESSION:
            asked.setdefault(thread, set()).update({str(r.get("turn_id") or "")} - {""})
    live = await readable_turns(input.org, input.namespace, asked, scope) if asked else {}
    for r in rows:
        thread = str(r.get("ev_session") or "")
        turn = str(r.get("turn_id") or "")
        r["thread_id"] = thread if thread in live else ""
        r["msg_id"] = turn if turn in live.get(thread, ()) else ""
    return {str(r.get("eid")): r for r in rows}


def item_fields(ev: dict[str, Any]) -> dict[str, Any]:
    """The `MemoryEvidenceItem` link fields of a row `evidence_rows` returned; none for
    another source (a derived item's memory)."""
    thread = str(ev.get("thread_id") or "")
    return {"thread_id": thread, "msg_id": str(ev.get("msg_id") or ""), "recorded": bool(thread)}
