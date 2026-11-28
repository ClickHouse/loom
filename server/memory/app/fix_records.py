"""A session capture's fix record: what the session's tool calls show, and the record the
extractor wrote settled against it (`server.memory.domain.fix_record` has the rules).
"""

from __future__ import annotations

import logging
from typing import Any

import server.memory.store as memory_repo
from server.identity.app.request_scope import request_scope
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import fix_record

log = logging.getLogger(__name__)

# The session's latest tool observations read: its last edit and the test runs after it
# are among them.
_MAX_STEPS = 400


def _identity(state: WorkflowState, session_id: str) -> memory_repo.Identity:
    return memory_repo.Identity(
        org=state.org,
        namespace=state.namespace,
        agent=state.agent,
        user_id=state.user_id,
        session_id=session_id,
    )


async def session_steps(state: WorkflowState) -> list[dict[str, Any]]:
    """The stored values of the latest tool observations of the capture's session, in
    the order they were written."""
    session_id = str(state.session_id)
    rows = await memory_repo.list_by_namespace(
        _identity(state, session_id),
        scope=request_scope(),
        memory_type="episodic",
        key_prefix=f"obs:{session_id}:",
        limit=_MAX_STEPS,
        exclude_high_sensitivity=True,
    )
    # A row's version is the time it was written; `created_at` holds whole seconds.
    return [r.value for r in sorted(rows, key=lambda r: r.version) if isinstance(r.value, dict)]


async def activity_of(state: WorkflowState) -> fix_record.Activity | None:
    """What the tool observations of the capture's session show: its edits and the test
    commands that passed after the last one. None when they show no such change, when
    the capture names no session, and when they cannot be read: no record is written
    for a change nobody saw pass."""
    if str(state.session_id or "-") == "-":
        return None
    try:
        steps = await session_steps(state)
    except Exception as e:  # noqa: BLE001 — an unread session writes no record, and the capture goes on
        log.warning("fix record: the session's observations were not read: %s", e)
        return None
    return fix_record.session_activity(steps)


async def _recorded_elsewhere(state: WorkflowState, key: str) -> str:
    """The id of the served memory another session of this agent and user wrote under
    `key`; '' when there is none, or when it cannot be read (the write then judges)."""
    from server.memory.app.restore import served_now

    try:
        rows = await memory_repo.get_many_by_keys(
            _identity(state, "*"), [key], scope=request_scope(), exclude_high_sensitivity=True
        )
    except Exception as e:  # noqa: BLE001 — an unread key is written and judged as any same-key row
        log.warning("fix record: the stored record was not read: %s", e)
        return ""
    for row in rows:
        if served_now(row) and str(row.session_id) != str(state.session_id):
            return str(row.memory_id)
    return ""


async def settle(state: WorkflowState, activity: fix_record.Activity | None) -> list[str]:
    """Leave at most one fix record among the capture's extracted facts, completed from
    `activity`. A record whose definitions another session already recorded is not
    written again: the id of that memory is returned, for the caller to reinforce."""
    facts, dropped = fix_record.settle(state.extracted_facts or [], activity)
    reinforce: list[str] = []
    record = next((f for f in facts if fix_record.is_fix_record(f)), None)
    if record is not None and (stored := await _recorded_elsewhere(state, str(record["key"]))):
        facts.remove(record)
        dropped.append({**record, "_fix_record": "already recorded for these definitions"})
        reinforce.append(stored)
    state.extracted_facts = facts
    if dropped:
        log.info(
            "set_from_messages: left out %d fix record(s) %s",
            len(dropped),
            [str(f["_fix_record"]) for f in dropped][:4],
        )
    return reinforce
