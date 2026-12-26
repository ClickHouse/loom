"""`erasure.suppressions_list` and `erasure.suppressions_remove`: the words a speaker
erasure keeps out of a namespace's later writes, and taking an entry away so those writes
store the person's turns again, or letting one document it keeps out whole back in
(docs/architecture/speaker-erasure.md#words-kept-out).

An entry is told apart without an identifier: its id, erasure, date, reference and counts,
and its erasure's requester only for a caller who may read that erasure.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.auth import context as auth_context
from server.core import leases
from server.core.ch import class_timeout_s, statement_timeout, stops_when_cut
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.erasure.api.models_speaker import (
    ErasureSuppressionsListInput,
    ErasureSuppressionsListOutput,
    ErasureSuppressionsRemoveInput,
    ErasureSuppressionsRemoveOutput,
    SuppressionEntryOut,
    SuppressionIdentifierCounts,
)
from server.erasure.app.speaker_authz import SagaScope, visible_scopes
from server.erasure.domain import keep_out
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app import document_state, source_locate
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.source_locate import UNRECOGNISED_WORDS
from server.memory.app.provenance import writer_actor
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

RETURNS = (
    "Documents already rewritten stay as they are. Later syncs of meetings and threads "
    "that Zoom, Google Drive or Slack still has, and new uploads, will include this "
    "person's turns again."
)
# What letting one document back in changes.
LET_BACK = (
    "Loom stores this document again at its next sync, as its source then has it, unless "
    "another erasure's entry also keeps it out. The entry's other documents stay out."
)
# Another Remove of the same entry held its claim past the wait.
_BUSY = "another Remove of this keep-out entry is being saved; retry shortly"
_NO_DROPS = store.Dropped(0, 0, 0, None)


async def handle_erasure_suppressions_list(
    input: ErasureSuppressionsListInput,
) -> ErasureSuppressionsListOutput:
    """One page of the namespace's active entries, newest first; the cursor is bound to
    the namespace and to the email's hash, so it pages no other list. What each entry kept
    out, the documents it keeps out whole and the requesters are read together."""
    email_hash = person_hash(input.org, "email", input.person_email) if input.person_email else ""
    scope = ("erasure.suppressions_list", input.org, input.namespace, email_hash)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await store.page(
        input.org, input.namespace, limit=input.limit + 1, after=after, email_hash=email_hash
    )
    rows = read[: input.limit]
    dropped, held_out, requesters = await asyncio.gather(
        store.dropped_counts(input.org, input.namespace, [r["entry_id"] for r in rows]),
        _held_out(input.org, input.namespace, rows),
        _requesters(input.org, {r["erasure_id"] for r in rows}),
    )
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, rows[-1]["created_at"], rows[-1]["entry_id"])
    return ErasureSuppressionsListOutput(
        entries=[
            _entry_out(
                r, dropped.get(r["entry_id"], _NO_DROPS), held_out.get(r["entry_id"], 0), requesters
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


async def _held_out(
    org: str, namespace: str, rows: Sequence[Mapping[str, Any]]
) -> dict[str, int | None]:
    """Per entry of the page that keeps documents out whole, how many of them the namespace
    does not store, from the reads of the documents at all their hashes
    (`document_state.stored_at`), which hashes every address of the namespace. A count
    that fails or runs past `erasure_held_out_read_s` leaves each such count None, noted in
    `degraded`, so the entries and their Remove stay listed."""
    added = {str(r["entry_id"]): r["added_sha256"] for r in rows if r["added_sha256"]}
    if not added:
        return {}
    bound_s = settings.erasure_held_out_read_s
    if (read_s := class_timeout_s("read")) > 0:
        bound_s = min(read_s, bound_s)
    try:
        # One deadline over every statement of the count, each stopped when it is cut.
        async with asyncio.timeout(bound_s):
            with statement_timeout(bound_s), stops_when_cut():
                stored = await document_state.stored_at(
                    org, namespace, {h for hs in added.values() for h in hs}
                )
    except Exception as e:  # the count must not fail the entries' list
        log.warning("erasure.suppressions_list: the held-out count was not read", exc_info=True)
        degradations.partial("erasure.suppressions_list", "held_out_unread", e)
        return dict.fromkeys(added)
    return {e: sum(h not in stored for h in hs) for e, hs in added.items()}


async def _requesters(org: str, erasure_ids: Collection[str]) -> dict[str, str]:
    """The requester of each erasure the caller may read, by `saga_visible`'s rule as
    `erasure.status` applies it: one ledger read, then the page's scopes decided together
    (`visible_scopes`: one view read, at most one `row_in_scope` per namespace). One whose
    stored scope the parser refuses names no namespace; an org-wide admin reads it through
    a view that reaches every namespace it holds, or, when those cannot be read, a view
    that hides nothing. None while the view cannot be told or a failed read cut it;
    `visible_scopes` marks a cut."""
    if not erasure_ids:
        return {}
    sagas = await ledger.speaker_requesters(org, sorted(erasure_ids))
    auth = auth_context.current_auth()
    if auth is None:
        return {e: requester for e, (requester, *_) in sagas.items()}
    scopes = {
        e: SagaScope(tuple(sorted(set(namespaces))), reached=tuple(sorted(set(reached))))
        if namespaces
        else SagaScope(tuple(sorted(set(held))), refused=True)
        for e, (_, namespaces, held, reached) in sagas.items()
    }
    visible = await visible_scopes(auth, org, set(scopes.values()))
    return {e: requester for e, (requester, *_) in sagas.items() if scopes[e] in visible}


def _entry_out(
    row: Mapping[str, Any],
    dropped: store.Dropped,
    held_out: int | None,
    requesters: Mapping[str, str],
) -> SuppressionEntryOut:
    counts = SuppressionIdentifierCounts.model_validate_json(row["counts"])
    limited = bool(row["limited"])
    return SuppressionEntryOut(
        entry_id=row["entry_id"],
        identifiers=counts.model_copy(update={"upstream_ids": int(row["upstream_ids"])}),
        erasure_id=row["erasure_id"],
        reference=row["reference"],
        created_at=row["created_at"],
        requester=requesters.get(row["erasure_id"], ""),
        turns_dropped=dropped.turns,
        comments_dropped=dropped.comments,
        documents_dropped=dropped.documents,
        last_dropped_at=dropped.last,
        retitle_later=bool(row["retitle_later"]),
        documents_held_out=held_out,
        limited_to_added_rows=limited,
        limited_line=keep_out.LIMITED_LINE if limited else "",
    )


async def handle_erasure_suppressions_remove(
    input: ErasureSuppressionsRemoveInput,
) -> ErasureSuppressionsRemoveOutput:
    """Mark the entry removed: the next discussion write whose gate opens stores the
    person's turns again. Documents already rewritten stay rewritten, and the erasure's
    waits on legal holds still finish on release (the release reads an entry in any
    state). With `address`, let only that document back (`_let_back`)."""
    if input.address is not None:
        return await _let_back(input, input.address)
    if input.confirm != input.entry_id:
        raise ValidationError(
            f"{RETURNS} Type the entry id in confirm to remove it.", code="CONFIRM_REQUIRED"
        )
    async with _entry_claim(input):
        row = await _active_entry(input)
        if row is None:
            return ErasureSuppressionsRemoveOutput(removed=False, returns=RETURNS)
        await store.mark_removed(input.org, input.namespace, row, by=writer_actor())
    return ErasureSuppressionsRemoveOutput(removed=True, returns=RETURNS)


async def _let_back(
    input: ErasureSuppressionsRemoveInput, given: str
) -> ErasureSuppressionsRemoveOutput:
    """Take one document's address out of the entry, so its next sync stores it, when the
    entry keeps that document out whole. The confirmation is the address, never the entry
    id: a server that does not know `address` refuses it, removing nothing, where an entry
    id would remove the whole entry there. Each refusal is a 422 that removes nothing, in
    this order: the entry id as the confirmation, a confirmation other than the address, a
    link that resolves to no address or to more than one (held or not, so a link with two
    copies names both), an address the entry does not hold, and one it holds for the
    person's words alone, which stay out only while it does."""
    if input.confirm == input.entry_id:
        raise ValidationError(keep_out.CONFIRM_IS_ENTRY_ID, reason="confirm_is_entry_id")
    if input.confirm != given:
        raise ValidationError(
            f"{LET_BACK} Type the document's address in confirm to let it back.",
            reason="confirm_required",
        )
    if await _active_entry(input) is None:
        return ErasureSuppressionsRemoveOutput(removed=False, returns=LET_BACK)
    address = await _resolved(input.org, input.namespace, given)
    at = _held_by(address)
    async with _entry_claim(input):
        # Read again under the claim: the version is built from the entry as it stands
        # after the link's reads, and no other Remove of it writes before this one does.
        row = await _active_entry(input)
        if row is None:
            return ErasureSuppressionsRemoveOutput(removed=False, returns=LET_BACK)
        if at not in row["added_sha256"]:
            if at in row["unit_sha256"]:
                raise ValidationError(
                    keep_out.ADDRESS_KEEPS_UNITS,
                    reason="address_keeps_units",
                    entry_id=input.entry_id,
                )
            raise ValidationError(
                keep_out.NOT_KEPT_OUT.format(entry_id=input.entry_id),
                reason="address_not_kept_out",
                entry_id=input.entry_id,
            )
        await store.remove_address(input.org, input.namespace, row, at, by=writer_actor())
    return ErasureSuppressionsRemoveOutput(removed=True, returns=LET_BACK, address=address)


@asynccontextmanager
async def _entry_claim(input: ErasureSuppressionsRemoveInput) -> AsyncIterator[None]:
    """The deployment-wide claim on one entry for a Remove's read and insert, so no two
    Removes build their versions from the same row: one would replace the other and revive
    a removed entry or keep a let-back's address out. OverloadedError when another Remove
    of the entry holds it past the wait; nothing is written."""
    name = "speaker-suppression:" + json.dumps([input.org, input.namespace, input.entry_id])
    # A Remove is one read and one insert; the TTL is margin for a slow insert.
    async with leases.holding(name, ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError(_BUSY, retry_after_s=1)
        yield


async def _active_entry(input: ErasureSuppressionsRemoveInput) -> dict[str, Any] | None:
    """The entry as it stands, every column; None once it is removed. NotFoundError when
    no row holds it."""
    row = await store.entry(input.org, input.namespace, input.entry_id)
    if row is None:
        raise NotFoundError("entry not found")
    return None if row["state"] == "removed" else row


async def _resolved(org: str, namespace: str, given: str) -> str:
    """The one address `given` resolves to, as Check a link resolves it. A match answered
    by its listing state alone (an item the caller is not admitted to) carries no address,
    so a link with only such matches is not recognised, in the words of one nothing
    resolves. Resolving reads what `knowledge.source.locate` reads, the entries holding
    the link's addresses included: a failed read, or more holders than
    `erasure_keep_out_max_entries`, answers its BackendUnavailableError before any write."""
    resolved = await source_locate.resolve_entry(org, namespace, given)
    addresses = sorted({a for _, a in resolved.addresses})
    if not addresses:
        raise ValidationError(UNRECOGNISED_WORDS, reason="link_not_recognised")
    if len(addresses) > 1:
        raise ValidationError(
            keep_out.link_ambiguous(addresses), reason="link_ambiguous", addresses=addresses
        )
    return addresses[0]


def _held_by(address: str) -> str:
    """The hash the entries hold the document at `address` by: the sha256 of the address a
    write tests, so a mirrored worker copy's without its suffix."""
    return address_sha256(source_locate.tested_at(address))


def remove_audit_subject(
    input: ErasureSuppressionsRemoveInput, response: Mapping[str, Any]
) -> dict[str, Any]:
    """What `erasure.suppressions_remove`'s audit row records: the entry id, and for one
    document the hash the entry held it by (`_held_by` the address as stored), never the
    address or the link."""
    subject: dict[str, Any] = {"entry_id": input.entry_id, "removed": response["removed"]}
    if input.address is not None:
        address = str(response.get("address") or "")
        subject["address_sha256"] = _held_by(address) if address else ""
    return subject


__all__ = [
    "LET_BACK",
    "RETURNS",
    "handle_erasure_suppressions_list",
    "handle_erasure_suppressions_remove",
    "remove_audit_subject",
]
