"""Live client: run the named operations of the live sources an agent reads.

answer = await agent.live.query(
    calls=[
        {
            "op": "team/events/count_by_service",
            "params": {"service": "api", "since": "2026-01-01T00:00:00Z"},
        }
    ],
    format="table",
)
# answer["calls"][0] → {id, op, status, columns, rows, row_count, receipt, ...}

The answer is the server's, unchanged: `loom_query` over MCP, `POST /v1/live.query`,
`loom call live.query` and `loom live query` read the same rows and the same receipt
digest.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from loom.agent import Agent


class LiveClient:
    """Named live operations: agent.live.query(calls=[{"op": "team/events/count_by_service",
    "params": {"service": "api", "since": "2026-01-01T00:00:00Z"}}])."""

    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def query(
        self,
        calls: list[dict[str, Any]] | None = None,
        *,
        handle: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        reduce: dict[str, Any] | None = None,
        deadline_ms: int | None = None,
        handle_ttl_s: int | None = None,
        max_age_s: float | None = None,
        reply_chars: int | None = None,
        format: Literal["objects", "table", "csv"] | None = None,
    ) -> dict[str, Any]:
        """Run `calls` in parallel (each `{"op": <address>, "params": {...}}`, with any
        other call field), or read a page of a stored result by the `handle` a cut's
        `next` names: `offset` and `limit` page it, `reduce` groups every row of it
        instead. `format` writes the rows of every call that sets none, or of the page.
        `deadline_ms`, `handle_ttl_s` (how long a stored result stays readable) and
        `max_age_s` go with calls; `reply_chars` bounds the reply. The server checks
        each field: a call it refuses answers `status` and `reason` with the fix in
        `rewrite`, and a request it refuses raises."""
        if (calls is None) == (handle is None):
            raise ValueError("pass calls or handle")
        # The identity `agent.call` sends, so the ledger files the call under this Agent.
        payload: dict[str, Any] = self._agent.identity()
        if calls is not None:
            payload["calls"] = [
                {**c, "format": format} if format is not None and "format" not in c else c
                for c in calls
            ]
        else:
            payload["handle"] = handle
            if format is not None:
                payload["format"] = format
        optional = {
            "offset": offset,
            "limit": limit,
            "reduce": reduce,
            "deadline_ms": deadline_ms,
            "handle_ttl_s": handle_ttl_s,
            "max_age_s": max_age_s,
            "reply_chars": reply_chars,
        }
        payload.update({k: v for k, v in optional.items() if v is not None})
        return await self._agent.transport.post("/v1/live.query", payload)
