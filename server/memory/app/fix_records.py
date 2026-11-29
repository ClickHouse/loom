"""A session capture's fix record: what the session's tool calls show, and the record the
extractor wrote settled against it (`server.memory.domain.fix_record` has the rules).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import server.memory.store as memory_repo
from server.identity.app.request_scope import request_scope
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import fix_record

log = logging.getLogger(__name__)

# The session's latest tool observations read: its last edit and the test runs after it
# are among them.
_MAX_STEPS = 400  # not a setting: a read bound; a record needs only the latest steps


async def session_steps(state: WorkflowState) -> list[dict[str, Any]]:
    """The stored values of the latest tool observations of the capture's session, in
    the order of its tool calls."""
    session_id = str(state.session_id)
    rows = await memory_repo.list_by_namespace(
        memory_repo.Identity(
            org=state.org,
            namespace=state.namespace,
            agent=state.agent,
            user_id=state.user_id,
            session_id=session_id,
        ),
        scope=request_scope(),
        memory_type="episodic",
        key_prefix=f"obs:{session_id}:",
        limit=_MAX_STEPS,
        exclude_high_sensitivity=True,
    )
    # `valid_at` is when the client saw the tool call (`observed_at`), which is the order
    # of the calls: a client sends each step from a process of its own, so two steps can
    # arrive in the other order. A step the client did not date is placed by
    # `created_at`, when it arrived. Both are whole seconds, and a rewrite of the row
    # keeps both. The version orders the steps of one second as they were written until
    # `observe.crystallize` rewrites them, each with a new version: after it the order
    # of two steps of one second is not known.
    in_order = sorted(rows, key=lambda r: (r.valid_at or r.created_at, r.created_at, r.version))
    return [r.value for r in in_order if isinstance(r.value, dict)]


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


def settle(
    state: WorkflowState, activity: fix_record.Activity | None, repository: Sequence[str]
) -> None:
    """Leave at most one fix record among the capture's extracted facts, completed from
    `activity` and keyed within the capture's `repository` tags and its session. No
    other session's record has its key, so no conflict policy reads the two as one
    attribute; a later capture of the same session is written like any row of a key
    its writer holds: the same bytes reinforce the stored row, and another value
    revises it."""
    state.extracted_facts, dropped = fix_record.settle(
        state.extracted_facts or [], activity, repository, str(state.session_id)
    )
    if dropped:
        log.info(
            "set_from_messages: left out %d fix record(s) %s",
            len(dropped),
            [str(f["_fix_record"]) for f in dropped][:4],
        )
