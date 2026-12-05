"""The namespace worklist: the live memories that wait for a person's decision, by
kind, most served key first, read-only.

Under the Postgres memory authority every statement runs inside the published barrier,
as the inventory's do: the call is refused rather than answered from a projection
behind the authority. The op is in neither read-scope list, so a token narrowed below
the namespace is refused before the handler runs: the served table has no user or
session column to narrow the counts by.
"""

from __future__ import annotations

from server.core.datetimes import naive_utc_now_seconds
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistItem,
    WorklistKind,
)
from server.identity.app.request_scope import request_scope
from server.memory.app import worklist
from server.memory.app.search import pg_validation
from server.memory.domain.worklist import KINDS, SERVED_COVERS


async def handle_namespace_worklist(input: NamespaceWorklistInput) -> NamespaceWorklistOutput:
    """List the memories of one namespace that wait for a person's decision, by kind, the
    most served first."""
    async with pg_validation.published_reads(input.org, [input.namespace]):
        computed_at = naive_utc_now_seconds()
        found = await worklist.waiting(
            input.org, input.namespace, input.window_days, input.limit, request_scope()
        )
    return NamespaceWorklistOutput(
        org=input.org,
        namespace=input.namespace,
        computed_at=computed_at,
        window_days=input.window_days,
        kinds=[
            WorklistKind(
                kind=k.kind,
                total=found.totals[k.kind],
                truncated=found.totals[k.kind] > input.limit,
                reason=k.reason,
                settle_op=k.settle_op,
                settle_role=k.settle_role,
            )
            for k in KINDS
        ],
        items=[WorklistItem(**vars(item)) for item in found.items],
        served_recorded=found.served_recorded,
        served_covers=SERVED_COVERS,
    )
