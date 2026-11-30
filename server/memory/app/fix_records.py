"""A session capture's fix record: what the session's tool calls show, the record stated
from it without a model when the client named the changed definitions, and otherwise the
record the extractor wrote settled against it (`server.memory.domain.fix_record` has the
rules).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import server.memory.store as memory_repo
from server.core.datetimes import to_naive_utc
from server.identity.app.request_scope import request_scope
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import fix_record

log = logging.getLogger(__name__)

# The session's latest tool observations read: its last edit and the test runs after it
# are among them.
_MAX_STEPS = 400  # not a setting: a read bound; a record needs only the latest steps


async def session_steps(state: WorkflowState) -> list[dict[str, Any]]:
    """The stored values of the latest tool observations of the capture's session, in
    the order of its tool calls, each with the second the client saw the call (`at`)."""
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
    return [
        {**r.value, "at": to_naive_utc(r.valid_at or r.created_at)}
        for r in in_order
        if isinstance(r.value, dict)
    ]


def _changed(state: WorkflowState) -> list[fix_record.Change] | None:
    """The files the capture's client found changed in the checkout when the session
    ended, each with the definitions it named there; None when it reported none. A time
    that cannot be read is a ValueError."""
    if state.changed_files is None:
        return None
    return [
        fix_record.Change(path, to_naive_utc(datetime.fromisoformat(at)), tuple(definitions))
        for path, at, definitions in state.changed_files
    ]


async def activity_of(state: WorkflowState) -> fix_record.Activity | None:
    """What the capture's session changed and the test commands that passed after its
    last change: the changed files its client reports, else its edits, and the runs
    among its tool observations. None when they show no such change, when the capture
    names no session, and when the observations or a reported time cannot be read: no
    record is written for a change nobody saw pass."""
    if str(state.session_id or "-") == "-":
        return None
    try:
        changed = _changed(state)
        steps = await session_steps(state)
    except Exception as e:  # noqa: BLE001 — an unread session writes no record, and the capture goes on
        log.warning("fix record: the session's changes or observations were not read: %s", e)
        return None
    return fix_record.session_activity(steps, changed)


def written(
    state: WorkflowState, activity: fix_record.Activity | None, repository: Sequence[str]
) -> dict[str, Any] | None:
    """The capture's fix record stated without a model (`fix_record.written`), from
    `activity` and the session's first user message, which it cites; None when the
    client named no changed definition."""
    asked = next(
        ((i, m) for i, m in enumerate(state.messages) if str(m.get("role") or "") == "user"), None
    )
    task = str(asked[1].get("content") or "") if asked else ""
    record = fix_record.written(activity, task, repository, str(state.session_id))
    if record and record["source_message_indices"] and asked:
        record["source_message_indices"] = [asked[0]]
    return record


def settle(
    state: WorkflowState,
    activity: fix_record.Activity | None,
    repository: Sequence[str],
    record: dict[str, Any] | None = None,
) -> None:
    """Leave at most one fix record among the capture's extracted facts: `record`, the
    one stated without a model, when there is one (a record the extractor wrote beside
    it stays as its cause), else the extractor's, completed from `activity`. Keyed
    within the capture's `repository` tags and its session. No
    other session's record has its key, so no conflict policy reads the two as one
    attribute; a later capture of the same session is written like any row of a key
    its writer holds: the same bytes reinforce the stored row, and another value
    revises it."""
    state.extracted_facts, dropped = fix_record.settle(
        state.extracted_facts or [],
        None if record else activity,
        repository,
        str(state.session_id),
    )
    if record:
        state.extracted_facts.append(record)
    if dropped:
        log.info(
            "set_from_messages: left out %d fix record(s) %s",
            len(dropped),
            [str(f["_fix_record"]) for f in dropped][:4],
        )
