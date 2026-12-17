"""`erasure.suppressions_list` and `erasure.suppressions_remove`: the words a speaker
erasure keeps out of a namespace's later writes, and taking an entry away so those writes
store the person's turns again (docs/architecture/speaker-erasure.md#words-kept-out).

An entry is told apart without an identifier: its id, erasure, date, reference and counts,
and its erasure's requester only for a caller who may read that erasure.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from typing import Any

from server.auth import context as auth_context
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.errors import NotFoundError, ValidationError
from server.erasure.api.models_speaker import (
    ErasureSuppressionsListInput,
    ErasureSuppressionsListOutput,
    ErasureSuppressionsRemoveInput,
    ErasureSuppressionsRemoveOutput,
    SuppressionEntryOut,
    SuppressionIdentifierCounts,
)
from server.erasure.app.speaker_authz import saga_visible
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger
from server.erasure.store import speaker_suppressions as store
from server.memory.app.provenance import writer_actor

RETURNS = (
    "Documents already rewritten stay as they are. Later syncs of meetings and threads "
    "that Zoom, Google Drive or Slack still has, and new uploads, will include this "
    "person's turns again."
)
_NO_DROPS: tuple[int, int, None] = (0, 0, None)


async def handle_erasure_suppressions_list(
    input: ErasureSuppressionsListInput,
) -> ErasureSuppressionsListOutput:
    """One page of the namespace's active entries, newest first; the cursor is bound to
    the namespace and to the email's hash, so it pages no other list."""
    email_hash = person_hash(input.org, "email", input.person_email) if input.person_email else ""
    scope = ("erasure.suppressions_list", input.org, input.namespace, email_hash)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await store.page(
        input.org, input.namespace, limit=input.limit + 1, after=after, email_hash=email_hash
    )
    rows = read[: input.limit]
    dropped = await store.dropped_counts(
        input.org, input.namespace, [str(r["entry_id"]) for r in rows]
    )
    requesters = await _requesters(input.org, {str(r["erasure_id"]) for r in rows})
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, rows[-1]["created_at"], str(rows[-1]["entry_id"]))
    return ErasureSuppressionsListOutput(
        entries=[
            _entry_out(r, dropped.get(str(r["entry_id"]), _NO_DROPS), requesters) for r in rows
        ],
        next_cursor=next_cursor,
    )


async def _requesters(org: str, erasure_ids: Collection[str]) -> dict[str, str]:
    """The requester of each erasure the caller may read, by `saga_visible` as
    `erasure.status` decides it; one ledger read, and one decision per distinct set of
    namespaces."""
    if not erasure_ids:
        return {}
    auth = auth_context.current_auth()
    visible: dict[tuple[str, ...], bool] = {}
    out: dict[str, str] = {}
    for erasure_id, (requester, namespaces) in (
        await ledger.speaker_requesters(org, sorted(erasure_ids))
    ).items():
        key = tuple(sorted(namespaces))
        if key not in visible:
            visible[key] = auth is None or await saga_visible(auth, org, key)
        if visible[key]:
            out[erasure_id] = requester
    return out


def _entry_out(
    row: Mapping[str, Any],
    dropped: tuple[int, int, Any],
    requesters: Mapping[str, str],
) -> SuppressionEntryOut:
    turns, documents, last = dropped
    return SuppressionEntryOut(
        entry_id=str(row["entry_id"]),
        identifiers=_identifier_counts(str(row.get("counts") or "")),
        erasure_id=str(row["erasure_id"]),
        reference=str(row.get("reference") or ""),
        created_at=row["created_at"],
        requester=requesters.get(str(row["erasure_id"]), ""),
        turns_dropped=turns,
        documents_dropped=documents,
        last_dropped_at=last,
        retitle_later=bool(row.get("retitle_later")),
    )


def _identifier_counts(counts: str) -> SuppressionIdentifierCounts:
    """The entry's `counts` JSON; zeros for one that does not parse."""
    try:
        parsed = json.loads(counts)
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return SuppressionIdentifierCounts(
        emails=int(parsed.get("emails") or 0),
        slack_user_ids=int(parsed.get("slack_user_ids") or 0),
        speaker_names=int(parsed.get("speaker_names") or 0),
    )


async def handle_erasure_suppressions_remove(
    input: ErasureSuppressionsRemoveInput,
) -> ErasureSuppressionsRemoveOutput:
    """Mark the entry removed: the next discussion write whose gate opens stores the
    person's turns again. Documents already rewritten stay rewritten, and the erasure's
    waits on legal holds still finish on release (the release reads an entry in any
    state)."""
    if input.confirm != input.entry_id:
        raise ValidationError(
            f"{RETURNS} Type the entry id in confirm to remove it.", code="CONFIRM_REQUIRED"
        )
    row = await store.entry(input.org, input.namespace, input.entry_id)
    if row is None:
        raise NotFoundError("entry not found")
    if row["state"] == "removed":
        return ErasureSuppressionsRemoveOutput(removed=False, returns=RETURNS)
    await store.mark_removed(input.org, input.namespace, row, by=writer_actor())
    return ErasureSuppressionsRemoveOutput(removed=True, returns=RETURNS)


__all__ = [
    "RETURNS",
    "handle_erasure_suppressions_list",
    "handle_erasure_suppressions_remove",
]
