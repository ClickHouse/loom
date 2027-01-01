"""`knowledge.source.held`: a namespace admin's list of the values a source's documents
hold aside (`loom.knowledge_held_items`), and the release or the purge of one.

A release stores the person's decision first, then rewrites the document's head with the
value where each placeholder stood: the screen of that write reads the decision and keeps
the value, so the text is cut and embedded as any other. A purge stores the decision with
no sealed value, rewrites the head with the value's mask, and deletes the document's
versions below that rewrite and the older versions of the value's row. A rewrite that
loses a race to another write leaves the decision to the document's next write.

The list, a release and a purge admit only the documents the caller's label scope keeps,
and a release or a purge answers an item of any other as an unknown id. The list's read of
the held rows leaves out the rows of such a document, so its pages and its cursor do not
depend on them. Each holds the request's statement count, rows and bytes read back from
its first read of the held rows by the caller's scope and the org
(`documents.judged_scope`). On a mirrored or observed source the namespace is an access
mirror: they admit only the documents the admin may read, and a check that cannot run
refuses. A purge of a document a legal hold covers is refused, as `knowledge.delete`
refuses its delete. A decision is stored only once every live replica's purge of older
versions keeps it. The list, and a release or a purge sent without its confirm, are
refused where a field class of the namespace is hidden from the request: they mask no
title and no preview."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import Any, Final

from server.auth import machines
from server.core import ch, governance_journal
from server.core.cursor_envelope import filters_digest, is_text, pack, unpack
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    BackendUnavailableError,
    CursorInvalidError,
    HoldsUnreadableError,
    LegalHoldError,
    NotFoundError,
    OverloadedError,
    ScopeTooLargeError,
    ValidationError,
)
from server.core.secrets_at_rest import open_sealed, seal_handle, unseal
from server.knowledge.api.models_held import (
    HELD_CURSOR_CHARS,
    HELD_LIST_MAX,
    HeldItemOut,
    KnowledgeSourceHeldInput,
    KnowledgeSourceHeldOutput,
)
from server.knowledge.app import (
    copy_freshness,
    discussion_reads,
    field_masking,
    legal_holds,
    mirrors,
    screening,
    source_access,
    source_documents,
    source_publication,
    speaker_documents,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.app.source_corpus import Proofs
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import HELD_DECISIONS_MIGRATION
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.unfurl import Sections
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items
from server.knowledge.store.documents import DocumentRow
from server.memory.app.provenance import writer_actor
from server.observability import audit, metrics

AUDIT_EVENT: Final = "knowledge.source.held"
# The writer of a rewrite of a document no source owns.
REWRITE_ACTOR: Final = "process:held-values"
RELEASE_ROUTE: Final = "internal:held-release"
PURGE_ROUTE: Final = "internal:held-purge"
# A list reads one row past a page, so it knows whether another follows.
_PAGE: Final = HELD_LIST_MAX + 1
# not a setting: the most pages of rows one list reads, each with its heads and on a mirror
# its admission check: a source whose rows are mostly left out still answers each call
# after a bounded read
_PAGES_MAX: Final = 5
# What a cursor's position is sealed for: the last row a list read may be one it left out,
# whose address the caller may not read.
_POSITION: Final = "knowledge.held.cursor"
_CURSOR_FIELDS: Final = {"at": is_text}
# What 422 SCOPE_TOO_LARGE says to a list whose label-aware read of a page passed its rows
# budget (`held_items.HeldScanTooLarge`).
_LIST_TOO_LARGE: Final = (
    "This source's held list reads the labels of more of the namespace's documents than one "
    "read may take, so nothing was listed. An operator can raise "
    "knowledge_source_held_max_rows_to_read."
)
# What 503 HOLDS_UNREADABLE says at a purge's second read of the legal holds: the decision
# is stored and the head rewritten by then, so a delete's "nothing was deleted" does not
# hold there.
_HOLDS_UNREAD_BEFORE_DELETE: Final = (
    "Loom couldn't check legal holds, so this call deleted no earlier version of the "
    "document. The held value is purged. Try again in a minute."
)


async def handle_knowledge_source_held(
    input: KnowledgeSourceHeldInput,
) -> KnowledgeSourceHeldOutput:
    if input.action == "list" or input.confirm != input.item_id:
        # A list answers each document's title and the text around its value, and an
        # unconfirmed call the title, none of it masked.
        await field_masking.refuse_hidden(input.org, [input.namespace], "knowledge.source.held")
    # A registry row names no mirror: a mirrored or observed source's held rows live in
    # its namespace's live one.
    src = await mirrors.homed(
        await source_ops._source_or_404(input.org, input.namespace, input.name)
    )
    if input.action == "list":
        await screening.require_open()
        return await _list(src, input.cursor)
    # An older build's purge of a document's older versions deletes a decision below its
    # floor, so none is stored while one serves.
    await machines.require_fleet(ch.get_client(), HELD_DECISIONS_MIGRATION)
    if not input.item_id:
        raise ValidationError(
            f"Send the item_id of the held item to {input.action}, from a list answer.",
            reason="item_id_missing",
        )
    # The two refusals below name the document, so the call keeps the copy's proof
    # until it is past them.
    row, proof = await _admitted_item(src, input.item_id)
    if input.action == "purge":
        # Before the confirm, so a held document is never offered for a purge.
        await legal_holds.assert_not_held(
            src.org, _home(src), [str(row["source_uri"])], verb="delete", caller_is_admin=True
        )
    if input.confirm != input.item_id:
        raise await _confirm_required(src, row, input.action)
    # A call that goes on to write answers nothing of the copy and keeps its stored answer;
    # a legal hold's refusal after this admits the copy again.
    source_publication.discard(proof)
    actor = writer_actor()
    out = KnowledgeSourceHeldOutput(item_id=str(row["item_id"]))
    try:
        if input.action == "release":
            await _release(src, row, out)
        else:
            await _purge(src, row, actor, out)
    except LegalHoldError:
        # This refusal names the document, whose head a purge rewrote after the proof above:
        # the copy is admitted again, and that proof is checked before the refusal is sent.
        if proof is not None:
            await _admitted_again(src, input.item_id)
        raise
    finally:
        # Set once the decision stands, which the document's next write applies: audited
        # even when the rewrite or the purge after it fails, since the audit row is the one
        # record of who decided.
        if out.state:
            await audit.emit(
                AUDIT_EVENT,
                org=src.org,
                namespace=src.namespace,
                actor=actor,
                subject=held_audit_subject(input, out),
            )
    return out


def held_audit_subject(
    input: KnowledgeSourceHeldInput, out: KnowledgeSourceHeldOutput
) -> dict[str, Any]:
    """The audit subject of a confirmed release or purge: never the value or a title."""
    return {
        "source": input.name,
        "action": input.action,
        "item_id": input.item_id,
        "state": out.state,
        "revision": out.revision,
    }


# ======================================================================================
# List
# ======================================================================================


async def _list(src: KnowledgeSource, cursor: str) -> KnowledgeSourceHeldOutput:
    """Up to HELD_LIST_MAX held items of the documents' live revisions in key order after
    `cursor`. A row of an older revision is left out (the document's next write carries or
    retires it), and on a mirrored source a row of a document the admin may not read, with
    no count. Pages of rows are read until a page fills, the rows end or _PAGES_MAX pages
    were read; `next_cursor` then reads on after the last item listed, or, when the pages
    ran out first, after the last row read. Its position is sealed, so it names no row
    left out. A page holds no row of a document whose newest row the caller's labels hide:
    the statement that reads it leaves such rows out (`held_items.listed`), so they fill
    no page, end no run of pages and place no cursor. That statement reads past them, so
    the request's store figures are held back before the first page's read by the
    caller's scope and the org (`documents.judged_scope`): its statement count, rows and
    bytes read. Its time and the ledger row's share wait and peak are not held back. A
    page whose read passes its rows budget refuses the whole list (422 SCOPE_TOO_LARGE,
    `held_list_too_large`) rather than answer the pages read before it."""
    home = _home(src)
    if not home:
        return KnowledgeSourceHeldOutput()
    digest = _digest(src)
    after = _after(cursor, digest) if cursor else ("", "")
    scope = await documents_repo.judged_scope(src.org, home)
    plan = await _plan(src)
    found: list[_Listed] = []
    for _ in range(_PAGES_MAX):
        try:
            rows = await held_items.listed(src.org, home, src.name, after, limit=_PAGE, scope=scope)
        except held_items.HeldScanTooLarge:
            raise ScopeTooLargeError(_LIST_TOO_LARGE, reason="held_list_too_large") from None
        found += await _listable(src, plan, home, rows)
        if len(found) > HELD_LIST_MAX:
            last, _, _ = found[HELD_LIST_MAX - 1]
            return _page(plan, found[:HELD_LIST_MAX], _cursor(last, digest))
        if len(rows) < _PAGE:
            return _page(plan, found, "")
        after = (str(rows[-1]["source_uri"]), str(rows[-1]["match_hmac"]))
    return _page(plan, found, _cursor(after, digest))


# A listed item with its position and, on a mirror, its copy's admission.
_Listed = tuple[tuple[str, str], HeldItemOut, Admitted | None]


def _page(
    plan: ReadPlan | None, found: Sequence[_Listed], cursor: str
) -> KnowledgeSourceHeldOutput:
    """The answer that lists `found`. It retains the proof of the copies it lists once
    every page was read, so a page whose check could not run has refused before any
    proof stands, and a copy whose rows the answer leaves out is not proved."""
    _retain(plan, (copy for _, _, copy in found))
    return KnowledgeSourceHeldOutput(items=[item for _, item, _ in found], next_cursor=cursor)


async def _listable(
    src: KnowledgeSource, plan: ReadPlan | None, home: str, rows: Sequence[dict[str, Any]]
) -> list[_Listed]:
    """The rows of `rows` at their document's live revision that the admin may read, each
    with its position and its copy's admission; one head read per page, and one
    admission check on a mirror. A copy a read withholds (`copy_freshness`) is left out
    as a document that holds none, and so is a head the label condition leaves out: the
    page's read judged ClickHouse's newest row, and a head committed above it under the
    Postgres authority is judged here."""
    uris = await copy_freshness.served(src.org, home, sorted({str(r["source_uri"]) for r in rows}))
    heads = await documents_repo.admitted_heads(src.org, home, uris)
    readable = await _readable(src, plan, home, sorted(heads))
    out: list[_Listed] = []
    for r in rows:
        uri = str(r["source_uri"])
        head = heads.get(uri)
        if head is None or uri not in readable or int(head["revision"]) != int(r["revision"]):
            continue
        item = HeldItemOut(
            item_id=str(r["item_id"]),
            source_uri=uri,
            title=str(head.get("title") or ""),
            kind=str(r["kind"]),
            revision=int(r["revision"]),
            chunk_idx=int(r["chunk_idx"]),
            preview=str(r["preview"]),
            held_at=r["held_at"],
        )
        out.append(((uri, str(r["match_hmac"])), item, readable[uri]))
    return out


def _digest(src: KnowledgeSource) -> str:
    return filters_digest({"org": src.org, "namespace": src.namespace, "name": src.name})


def _cursor(position: tuple[str, str], digest: str) -> str:
    """The cursor that reads on after `position`, an (address, key) pair, sealed."""
    return pack({"at": seal_handle(_POSITION, json.dumps(position, ensure_ascii=False))}, digest)


def _after(cursor: str, digest: str) -> tuple[str, str]:
    """The position `cursor` names. Refused as `unpack` refuses, and as invalid when its
    position was not sealed here."""
    fields = unpack(cursor, _CURSOR_FIELDS, digest, HELD_CURSOR_CHARS, position="a sealed position")
    opened = open_sealed(_POSITION, str(fields["at"]))
    if opened is None:
        raise CursorInvalidError("Start again without a cursor. This list did not issue it.")
    uri, key = json.loads(opened)
    return str(uri), str(key)


# ======================================================================================
# Where the items live, and who may read them
# ======================================================================================


def _home(src: KnowledgeSource) -> str:
    """The namespace the source's documents and their held rows live in: its own, or the
    mirror of a source whose copies live there; '' for a source that holds no copy."""
    return domain.home(src)[0] if domain.has_home(src) else ""


async def _plan(src: KnowledgeSource) -> ReadPlan | None:
    """The caller's read plan for a source whose copies live in the mirror (mirrored or
    observed), each copy read by the readers its access admits; None for a namespace
    source, whose documents every reader of the namespace reads."""
    if src.access not in domain.MIRROR_ACCESS:
        return None
    return await source_access.prepare(src.org, [src.namespace])


async def _readable(
    src: KnowledgeSource, plan: ReadPlan | None, home: str, uris: Sequence[str]
) -> dict[str, Admitted | None]:
    """The addresses among `uris` the caller may read now, each with its copy's admission
    on a mirror and None on a namespace source. It judges access alone: the label scope
    is judged before it (`documents.admitted_heads` in a list, `documents.label_hidden`
    for one item). On a mirror, a check that could not run refuses: nothing is listed or
    changed on an unverified read. It retains no proof: an answer that names a copy
    retains the proof of that copy (`_retain`)."""
    if plan is None:
        return dict.fromkeys(uris)
    if not uris:
        return {}
    admitted = await source_documents.admitted_copies(
        plan, src.namespace, [(home, uri) for uri in uris]
    )
    if plan.failed or plan.unread:
        raise OverloadedError(
            "The readers of the source's documents could not be checked, so nothing was "
            "listed or changed. Send the call again.",
            retry_after_s=30,
        )
    return {str(a.candidate["source_uri"]): a for a in admitted}


def _retain(plan: ReadPlan | None, copies: Iterable[Admitted | None]) -> Proofs | None:
    """Keep the proof of the mirrored copies an answer names, for the check before it is
    sent, and answer it; a namespace source has none."""
    if plan is None:
        return None
    proof = Proofs(plan, tuple(c for c in copies if c is not None))
    source_publication.retain(proof)
    return proof


async def _admitted_item(
    src: KnowledgeSource, item_id: str
) -> tuple[dict[str, Any], Proofs | None]:
    """The source's held row `item_id` names, with its `version`, once the caller may
    read its document; an unknown id, one of a copy a read withholds, one of a document
    whose newest row, a deleted one included, the caller's label scope leaves out or whose
    tombstone a row the scope leaves out in the derived shadow outranks
    (`documents.label_hidden` with `deleted_heads`) and one of a copy the caller may not
    read answer alike.
    The row is read by its id whatever the caller may read of its document, so the
    request's store figures are held back first by the caller's scope and the org
    (`documents.judged_scope`): neither `Server-Timing` nor the ledger row carries a
    statement count, rows or bytes read that tell a hidden one from none. The request's
    time (`app`, `handler`) and the ledger row's `out_ch_share_wait_ms` and
    `out_ch_share_peak` still grow with the reads a hidden one adds. A deleted document's
    item stays open to a purge, which empties its sealed copy, while the caller reads its
    tombstone. The copy's proof is retained and answered beside the row, None on a
    namespace source: a refusal that names the document is checked before it is sent,
    and a call that goes on to write discards the proof and keeps its stored answer; a
    release or a purge a legal hold refuses after that admits the copy again
    (`_admitted_again`)."""
    home = _home(src)
    missing = NotFoundError(f"No held item {item_id} in source {domain.shown(src.name)}.")
    if not home:
        raise missing
    scope = await documents_repo.judged_scope(src.org, home)
    row = await held_items.item(src.org, home, src.name, item_id)
    if row is None:
        raise missing
    uri = str(row["source_uri"])
    if await copy_freshness.hidden(src.org, home, uri) or await documents_repo.label_hidden(
        src.org, home, [uri], scope=scope, deleted_heads=True
    ):
        raise missing
    plan = await _plan(src)
    readable = await _readable(src, plan, home, [uri])
    if not readable:
        raise missing
    return row, _retain(plan, readable.values())


async def _admitted_again(src: KnowledgeSource, item_id: str) -> None:
    """Admit the copy of the held row `item_id` names at its head now and retain that
    proof, for a refusal that names the document once the decision is stored: a proof
    names the head it was taken at, and a purge rewrites the head. A copy the caller may
    no longer read answers as an unknown id, and a check that cannot run refuses in
    words that hold after a write."""
    try:
        await _admitted_item(src, item_id)
    except OverloadedError:
        raise OverloadedError(
            "The readers of the source's documents could not be checked again, so this "
            "call's answer was not sent. What the call stored stands. Send the call again.",
            retry_after_s=30,
        ) from None


async def _confirm_required(
    src: KnowledgeSource, row: dict[str, Any], action: str
) -> ValidationError:
    """The refusal of an unconfirmed release or purge: what the call would act on, never
    the value. It names the document's title and address, whose proof the call retained
    on a mirror (`_admitted_item`), so the refusal is checked before it is sent, as a
    purge's legal hold refusal is. The handler refuses the call first where a field class
    is hidden from the request, as the title is not masked."""
    uri = str(row["source_uri"])
    head = (await documents_repo.admitted_heads(src.org, _home(src), [uri])).get(uri) or {}
    after = " Earlier versions of this document are deleted for good." if action == "purge" else ""
    return ValidationError(
        f"Confirm the {action} of this held value: send confirm={row['item_id']}.{after}",
        code="CONFIRM_REQUIRED",
        source=src.name,
        document=str(head.get("title") or ""),
        source_uri=uri,
        kind=str(row["kind"]),
        held_at=row["held_at"].isoformat(),
        action=action,
    )


# ======================================================================================
# Release and purge
# ======================================================================================


async def _release(
    src: KnowledgeSource, row: dict[str, Any], out: KnowledgeSourceHeldOutput
) -> None:
    """Store `released` (`out.state`), then put the value back into the head of the
    revision the row describes. A repeat stores nothing and finishes a rewrite an
    interrupted release left, while the row still holds the value. The decision stores
    the row as read, label included, at a version past the relabelled row's: a relabel
    in place that lands between the op's read of the row and its decision is undone for
    this row, so the document's new readers read no decision on the value and their
    writes screen it by the policy (`held_items.relabel`)."""
    if row["state"] == "purged":
        raise ValidationError(
            "This item was purged; nothing can be released.", reason="held_item_purged"
        )
    value = unseal(screening.HELD_SPAN_PURPOSE, str(row["sealed_span"]))
    if row["state"] != "released":
        if not value:
            raise _sealing_unavailable()
        await held_items.insert_held(
            [held_items.decided(_stored(row), "released", at=naive_utc_now())]
        )
        metrics.record_secrets("released")
    out.state = "released"
    if not value:
        return
    head = await _head(src.org, str(row["namespace"]), str(row["source_uri"]))
    edits = _edits(head, row, value)
    if head is not None and edits is not None:
        out.rewritten, out.revision = await _rewrite(
            head, edits, route=RELEASE_ROUTE, carry_original=True
        )


async def _purge(
    src: KnowledgeSource, row: dict[str, Any], actor: str, out: KnowledgeSourceHeldOutput
) -> None:
    """Store `purged` (`out.state`) with no sealed value or preview, rewrite the head with
    the value's mask, a write that deletes the versions of the value's row that hold it
    sealed (`screening.retire_dropped`), then delete the document's versions below that
    rewrite, which keeps every decision (`speaker_documents.purge_older_versions`), and
    what is left of the versions of the value's row older than its decision, a removal the
    governance journal records first. A repeat finishes what an interrupted purge left.
    The legal holds are read twice, each read before what it ends: the handler's before
    the decision, which empties the sealed copy, and the one here before the delete of the
    document's versions. A hold that covers the document at the second read leaves the
    decision and the rewritten head and deletes no version of the document, and holds
    that cannot be read there answer in words that hold after the decision. The decision
    stores the row as read, label included, as `_release`'s does."""
    if row["state"] == "released":
        raise ValidationError(
            "This item was released: its value is in the document's text. Edit or delete "
            "the document instead.",
            reason="held_item_released",
        )
    org, ns, uri = src.org, str(row["namespace"]), str(row["source_uri"])
    # The decision's version: every older one of the row holds the value sealed.
    decision = int(row["version"])
    if row["state"] != "purged":
        decided = held_items.decided(
            _stored(row), "purged", at=naive_utc_now(), sealed_span="", preview=""
        )
        decision = await held_items.insert_held([decided])
        metrics.record_secrets("purged")
    out.state = "purged"
    head = await _head(org, ns, uri)
    edits = _edits(head, row, screen.mask(str(row["kind"])))
    if head is not None and edits is not None:
        out.rewritten, out.revision = await _rewrite(
            head, edits, route=PURGE_ROUTE, carry_original=False
        )
    if not out.revision and head is not None:
        out.revision = head.revision
    # The second read, beside the delete of the document's versions: the handler's read
    # stood before the decision, which emptied the sealed copy.
    try:
        await legal_holds.assert_not_held(org, ns, [uri], verb="delete", caller_is_admin=True)
    except HoldsUnreadableError:
        raise HoldsUnreadableError(_HOLDS_UNREAD_BEFORE_DELETE) from None
    async with governance_journal.removal(
        "knowledge.source.held",
        org=org,
        namespace=ns,
        body={"addresses": [address_sha256(uri)], "item_id": row["item_id"], "below": out.revision},
        actor=actor,
    ):
        if out.revision:
            await speaker_documents.purge_older_versions(
                org,
                ns,
                {uri: out.revision},
                pass_id=str(row["item_id"]),
                actor=actor,
                cause="held_purge",
            )
        await held_items.drop_superseded(org, ns, uri, str(row["match_hmac"]), decision)


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    """The row's columns as a new version stores them: all but `version`."""
    return {k: v for k, v in row.items() if k != "version"}


def _sealing_unavailable() -> BackendUnavailableError:
    """A configuration fault, not a busy store: resending cannot pass, so the refusal
    carries no retry hint."""
    return BackendUnavailableError(
        "Held values cannot be opened: the secret they were sealed under is not set on "
        "this server. An operator fixes this in the deployment's settings; nothing was "
        "written.",
        reason="sealing_unavailable",
        retryable=False,
        retry_after_s=None,
    )


async def _head(org: str, ns: str, uri: str) -> DocumentRow | None:
    """The document's live head, seeing the caller's own writes."""
    # not served: the head is rewritten through the document funnel, which keeps its marks
    rows = await documents_repo.get_many_by_uris(org, ns, [uri], own_write=True)
    return rows[0] if rows else None


def _edits(head: DocumentRow | None, row: dict[str, Any], replacement: str) -> screen.Edits | None:
    """`replacement` at each placeholder of the row's value in the head, when the head is
    the revision the row describes and holds them; None otherwise, and the document's next
    write applies the decision."""
    if head is None or head.revision != int(row["revision"]):
        return None
    places = screen.placeholders(head.content).get(str(row["placeholder_ref"]))
    if not places:
        return None
    return screen.Edits(tuple(screen.Edit(s, e, replacement) for s, e in sorted(places)))


async def _rewrite(
    head: DocumentRow, edits: screen.Edits, *, route: str, carry_original: bool
) -> tuple[bool, int]:
    """`head` with `edits`, stored as its next revision (`speaker_documents.store_revision`,
    as REWRITE_ACTOR unless a source owns it), its turn map, hidden passages and quoted
    sections moved with the edits, so a value released or purged inside a quoted page
    leaves every page quoted. (True, the new revision) once stored or committed; (False,
    0) when another write won."""
    org, ns, uri = head.org, head.namespace, head.source_uri
    content = edits.apply(head.content)
    maps = await discussion_reads.turn_maps(org, ns, [(uri, head.revision)])
    turn_map = maps.get((uri, head.revision))
    marks = hidden_text.stored(head.content, head.hidden_json, head.hidden_checked)
    sections = Sections.from_json(head.unfurl_json, head.content) if head.unfurl_json else None
    # The write's screen reads the decision just stored, on whichever replica serves it:
    # a read that misses it would hold the value again at a version newer than the decision.
    with ch.sequential_reads():
        out = await speaker_documents.store_revision(
            head,
            content,
            review_route=route,
            writer=REWRITE_ACTOR,
            turn_map=edits.turn_map(turn_map) if turn_map is not None else None,
            hidden=(
                hidden_text.HiddenMarks(edits.spans(marks.spans, content), marks.checked)
                if marks is not None
                else None
            ),
            carry_original=carry_original,
            unfurled=(
                sections.remapped(lambda pos, side: edits.position(pos, side=side), content)
                if sections is not None
                else None
            ),
        )
    return (True, out.revision) if out.written else (False, 0)
