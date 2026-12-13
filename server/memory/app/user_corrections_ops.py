"""Handlers of the user-correction ops. An event is private to its author and the
namespace's admins; any other reader, and a token narrowed below the namespace, reads the
namespace's totals only."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Literal

from server.auth.authz import row_in_scope
from server.core.datetimes import naive_utc_now
from server.identity.app.request_scope import request_narrowed
from server.identity.app.user_corrections_switch import counting
from server.memory.api.models_user_corrections import (
    UserCorrectionEvent,
    UserCorrectionsListInput,
    UserCorrectionsListOutput,
)
from server.memory.app.provenance import session_owner
from server.memory.domain import user_corrections as uc
from server.memory.store import user_corrections as store
from server.operations.base import Role


async def handle_user_corrections_list(
    input: UserCorrectionsListInput,
) -> UserCorrectionsListOutput:
    """The namespace's totals over the requested weeks, and the caller's own corrections,
    or every author's for an admin who asks for `all`."""
    first = uc.week_start(naive_utc_now().date()) - timedelta(weeks=input.weeks - 1)
    since = datetime.combine(first, datetime.min.time())
    shown: Literal["own", "all", "totals"]
    if request_narrowed():
        shown = "totals"
    elif input.scope == "mine":
        shown = "own"
    elif await row_in_scope(input.org, input.namespace, Role.ADMIN, hides_answer=False):
        shown = "all"
    else:
        shown = "totals"
    # Three independent reads under one latency budget: together, not in turn.
    weeks, rows, on = await asyncio.gather(
        store.weekly_counts(input.org, input.namespace, since),
        store.corrections(
            input.org,
            input.namespace,
            author=session_owner() if shown == "own" else None,
            since=since,
            include_dismissed=input.include_dismissed,
            limit=input.limit,
        )
        if shown != "totals"
        else _no_events(),
        counting(input.org, input.namespace),
    )
    return UserCorrectionsListOutput(
        counting=on,
        shown=shown,
        corrections=sum(int(w["corrections"]) for w in weeks),
        turns=sum(int(w["turns"]) for w in weeks),
        events=[
            UserCorrectionEvent(
                event_id=str(r["event_id"]),
                observed_at=r["observed_at"],
                session_id=str(r["session_id"]),
                author=str(r["author"]),
                subject=str(r["subject"]),
                claim=str(r["claim"]),
                instruction=str(r["instruction"]),
                excerpt=str(r["excerpt"]),
                memory_key=str(r["memory_key"]),
                served=bool(r["served"]),
                stated_key=str(r["stated_key"]),
                msg_id=str(r["msg_id"]),
                dismissed=bool(r["dismissed"]),
                offer_id=uc.offer_id(str(r["group_key"])),
            )
            for r in rows
        ],
    )


async def _no_events() -> list[dict[str, Any]]:
    return []
