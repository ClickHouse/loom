"""The namespace worklist: what waits for a person's decision in one namespace, by
kind, read-only.

Under the Postgres memory authority every read runs inside the published barrier, as
the inventory's do: the call is refused rather than answered from a projection behind
the authority. The op is in neither read-scope list, so a token narrowed below the
namespace is refused before the handler runs: the served table has no user or session
column to narrow the counts by. The op takes the viewer role and withholds by kind: a
kind whose listing role is above the caller's role on the namespace is named and never
counted.

The worklist reads the namespace's rows by its names, with no key or id to find: the
ranking statement, the curator's citing rows, the open-conflict count and the listers'
reads of the other tables. Once parts merge, the granule at the edge of the namespace's
rows can hold its derived shadow's rows, so what those statements read grows with a row the
caller is not served. The call holds its store figures back once, by the request's label
scope of the namespace and the org, before its first statement
(`request_work.withhold_store_parts_under`). The scope it takes to decide notes no shadow
set on a run's record (`request_work.uncollected`): each read that serves a row takes the
scope again.
"""

from __future__ import annotations

from contextlib import nullcontext

from server.auth.context import current_auth
from server.core import label_scope, request_work
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ValidationError
from server.core.principals import subject_in
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistEntry,
    WorklistItem,
    WorklistKind,
    WorklistNotListed,
)
from server.identity.app.request_scope import request_scope
from server.knowledge.app.drafts import open_draft_out
from server.memory.app import link_suggestions, worklist
from server.memory.app.decision_trust import apply_page_trust
from server.memory.app.search import pg_validation
from server.memory.domain.worklist import (
    GRADED_COVERS,
    LINK_SUGGESTION,
    SERVED_COVERS,
    UPSTREAM_CHANGED,
    Caller,
    Entry,
    Listed,
)
from server.operations.base import Role
from server.settings import settings


async def caller_on(org: str, namespace: str) -> Caller:
    """The highest of admin, writer and viewer the token holds on the namespace, asked
    of the gate, with who the token is in `org` (`subject_in`). With no principal the role
    is admin where the deployment requires no auth and viewer otherwise: a role that
    cannot be verified withholds the kinds above it."""
    from server.auth.authz import CachedGate

    auth = current_auth()
    if auth is None:
        return Caller("viewer" if settings.auth_actually_required() else "admin", "")
    gate, subject = CachedGate(auth, org), subject_in(auth, org)
    for role in (Role.ADMIN, Role.WRITER):
        if await gate.admits(namespace, role):
            return Caller(role.name.lower(), subject)
    return Caller("viewer", subject)


async def handle_namespace_worklist(input: NamespaceWorklistInput) -> NamespaceWorklistOutput:
    """List what waits for a person's decision in one namespace, by kind."""
    if input.upstream_key is not None and input.kinds != [UPSTREAM_CHANGED]:
        raise ValidationError(
            f'upstream_key is taken only with kinds: ["{UPSTREAM_CHANGED}"]',
            reason="field_not_allowed",
            field="upstream_key",
        )
    caller = await caller_on(input.org, input.namespace)
    # Decided before the first read, whatever the kinds read and whatever they find. The
    # scope taken to decide notes nothing as served: a read that serves a row takes it
    # again from the request's memo, and a call that reads nothing serves nothing.
    with request_work.uncollected():
        scope = await label_scope.scope(input.org, [input.namespace])
        await request_work.withhold_store_parts_under(input.org, scope)
    # A count asked right after a decision (`fresh`) reads sequentially, so whichever
    # replica answers holds the decision.
    with sequential_reads() if input.fresh else nullcontext():
        wait_scope = await pg_validation.caller_scope(input.org, [input.namespace])
        async with pg_validation.published_reads(input.org, [input.namespace], scope=wait_scope):
            computed_at = naive_utc_now_seconds()
            found = await worklist.waiting(
                input.org,
                input.namespace,
                input.window_days,
                input.limit,
                request_scope(),
                caller=caller,
                kinds=input.kinds,
                upstream_key=input.upstream_key,
                count_only=input.count_only,
            )
            # Each item beside the row it was made from, which names the namespace the row
            # is stored in, a labelled row's derived shadow; the reply names the target. A
            # version the caller reads only through an open publication request takes no
            # kind state and no trust field: those reads report on the namespace's rows.
            items = [_item(row) for row in found.items]
            read = [
                (item, row)
                for item, row in zip(items, found.items, strict=True)
                if not row.requested_only
            ]
            await worklist.apply_kind_states(input.org, read)
        # The decisions' trust fields, each row read under the name it is stored in: one
        # read, and one more for each further stored row of an id, so a person's kept
        # version and the shared row beside it, or a copy under another writer and its
        # original, each take their own (`decision_trust.trust_by_row`).
        await apply_page_trust(input.org, [(item, vars(row)) for item, row in read])
    paused = (
        await link_suggestions.paused_reason(input.org, input.namespace)
        if any(c.kind.kind == LINK_SUGGESTION for c in found.kinds)
        else None
    )
    return NamespaceWorklistOutput(
        org=input.org,
        namespace=input.namespace,
        computed_at=computed_at,
        window_days=input.window_days,
        kinds=[
            WorklistKind(
                kind=c.kind.kind,
                total=c.total,
                truncated=c.total > input.limit,
                reason=c.kind.reason,
                settle_op=c.kind.settle_op,
                settle_role=c.kind.settle_role,
                listing_role=c.kind.listing_role,
                capped=c.capped,
                groups_total=c.groups,
                open_conflicts=c.open_conflicts,
                open_total=c.open_total,
                paused_reason=paused if c.kind.kind == LINK_SUGGESTION else None,
            )
            for c in found.kinds
        ],
        items=items,
        entries=[_entry_out(entry) for entry in found.entries],
        not_listed=[WorklistNotListed(**vars(kind)) for kind in found.not_listed],
        unknown_kinds=found.unknown_kinds,
        # With no total read, whether any read is recorded is not known: no answer claims
        # none, and each item's count is its own.
        served_recorded=found.served_total is None or found.served_total > 0,
        served_covers=SERVED_COVERS,
        served_total=found.served_total,
        runs_evidence=found.runs_evidence,
        graded_covers=GRADED_COVERS,
        fallback_steward=found.fallback_steward,
        fallback_problem=found.fallback_problem,
    )


# What a listed row carries for the reads beside the ranking and the reply does not serve.
_UNSERVED = ("namespace", "requested_only")


def _item(row: Listed) -> WorklistItem:
    """The wire item of a listed row, without the namespace it is stored in."""
    return WorklistItem(**{k: v for k, v in vars(row).items() if k not in _UNSERVED})


def _entry_out(entry: Entry) -> WorklistEntry:
    waiting = entry.open_drafts
    served = [open_draft_out(d) for d in waiting] if waiting is not None else None
    return WorklistEntry(**{**vars(entry), "open_drafts": served})
