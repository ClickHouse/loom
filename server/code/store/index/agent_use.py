"""Statements over loom.code_hook_events: one row per local read or search a coding
agent's code hook checked (`code.hook_events`). The rows carry no file content."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.code.domain.hook_events import CodeHookEvent
from server.code.store.index.base import CodeRepoBase
from server.core.ch_writes import async_insert_settings, encodable_row

HOOK_EVENTS = "loom.code_hook_events"
# Every column a writer sends; `ingested_at` is the DDL's `now()`.
HOOK_EVENT_COLUMNS: tuple[str, ...] = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "client",
    "actor",
    "event_id",
    "tool",
    "path",
    "start_line",
    "end_line",
    "pattern",
    "decision",
    "reason",
    "tokens",
    "answer_tokens",
    "answer_op",
    "answer_tool",
    "as_of_commit",
    "base_commit",
    "follows_event",
    "follows_trace",
    "follow",
    "trace_run_id",
    "redacted",
    "hook_version",
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UINT32 = 0xFFFFFFFF


def hook_event_row(
    e: CodeHookEvent,
    *,
    org: str,
    ns: str,
    agent: str,
    user_id: str,
    session_id: str,
    client: str,
    actor: str,
    hook_version: str,
    path: str,
    pattern: str,
    redacted: bool,
) -> dict[str, Any]:
    """The row of one kept event, in `HOOK_EVENT_COLUMNS` order: identity from the
    request, `path` and `pattern` as the handler stores them, the rest from the event.
    The enums go by name, and a count past UInt32 is held at its top."""
    row = {
        "ts": _EPOCH + timedelta(milliseconds=e.ts_ms),
        "org": org,
        "namespace": ns,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "client": client,
        "actor": actor,
        "event_id": e.event_id,
        "tool": e.tool,
        "path": path,
        "start_line": min(e.start_line, _UINT32),
        "end_line": min(e.end_line, _UINT32),
        "pattern": pattern,
        "decision": e.decision,
        "reason": e.reason,
        "tokens": min(e.tokens, _UINT32),
        "answer_tokens": min(e.answer_tokens, _UINT32),
        "answer_op": e.answer_op,
        "answer_tool": e.answer_tool,
        "as_of_commit": e.as_of_commit,
        "base_commit": e.base_commit,
        "follows_event": e.follows_event,
        "follows_trace": e.follows_trace,
        "follow": e.follow,
        "trace_run_id": e.trace_run_id,
        "redacted": int(redacted),
        "hook_version": hook_version,
    }
    return encodable_row(row)


class AgentUseMixin(CodeRepoBase):
    """The code hook's event rows."""

    async def insert_hook_events(self, rows: list[dict[str, Any]], *, token: str) -> None:
        """One batch, answered once its part is written (a waited async insert), so the
        hook may delete what it posted on a 2xx. `token` names the batch's events: a re-post
        of the same events is dropped by insert dedup. Not caught: a failure reaches the
        hook, which keeps its spool."""
        await self._ch.insert(
            HOOK_EVENTS,
            rows,
            settings={**async_insert_settings(), "insert_deduplication_token": token},
        )
