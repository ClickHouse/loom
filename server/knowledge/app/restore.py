"""knowledge.restore: undo a `knowledge.delete` or `knowledge.bulk_delete`. A document a
`knowledge.move` took elsewhere answers `moved` with where it went, its one restore point:
restoring it here would leave it live in both places. A copy at the namespace address of a
source whose copies live in the namespace's mirror answers `not_restorable`, whether the
source is still registered or not: a switch to `access: mirrored` retired it, and once
restored it would be read by every reader of the namespace again.

The address is one document across the namespace and its derived shadow, judged as a read
of it judges it (`_served_row`): a document a labelled write stored in the shadow is
restored there, a deleted row is never written back while a live document stands under
the other name, and one whose label the caller's scope leaves out answers as an empty
address and is never restored.

It restores only what carries a delete's signature (the revision's chunks listed in
`loom.chunk_supersessions` at the row's own `superseded_at`), never what an erasure
reached, and takes back exactly what it wrote when an erasure lands meanwhile or a write
fails. The answers are in docs/features/knowledge.md, "Restoring a deleted document";
the ordering and what it cannot take back in docs/architecture/failure-and-recovery.md,
"Knowledge restore".

A restore removes the delete's retirement rows, so its audit row is what says the document
was deleted in between: it holds the delete's time and the version the restore wrote. The
row is filed under the target and names the name the document is stored under in its label,
a document in the derived shadow by the shadow, and a read at a record time between the two
reads none of the passages stored under that name at the address
(`server.knowledge.app.past_time`). The row is written and waited for before the first
write, so no point at which the process stops leaves a restored document without it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from server.auth.authz import row_in_scope
from server.core import (
    audit_label,
    governance_journal,
    label_scope,
    naming,
    org_quota,
    request_work,
)
from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now, naive_utc_now_ms
from server.core.errors import (
    BackendUnavailableError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
    PreconditionFailedError,
)
from server.core.hashing import sha256_document_text
from server.core.logging_config import request_id_var
from server.core.pg_lease import PublicationPending
from server.core.shielded import shielded
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover_documents
from server.knowledge.api.models_knowledge import (
    DecisionsNotRestored,
    KnowledgeRestoreInput,
    KnowledgeRestoreOutput,
)
from server.knowledge.app import (
    anchoring,
    chunk_writes,
    document_effects,
    document_gate,
    document_removals,
    document_rules,
    source_claims,
)
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.domain.assigned_source import copy_source_id
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.removals import (
    Removal,
    privacy_removal,
    record_doc_id,
    restorable_removal,
)
from server.knowledge.domain.sources import (
    MIRROR_ACCESS,
    SYNC_WORKER_ACTOR,
    require_live_card_writer,
)
from server.knowledge.store import blobs, deletions
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import sources as sources_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from server.knowledge.store.source_retirements import ACCESS_CHANGED
from server.memory.app.provenance import writer_actor
from server.observability import audit, degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

RESTORE_EVENT = "knowledge.restore"

# Besides the stamps, restore reads the erasure ledger, which keeps a request 90 days
# (`TTL requested_at + toIntervalDay(90)` on loom.erasure_requests): a delete older than
# the ledger reaches is past restoring. A day short of it, for clock skew.
RESTORE_WINDOW = timedelta(days=89)


@dataclass
class _Call:
    """One restore call: whether its caller left, and whether its record is written."""

    caller_gone: asyncio.Event
    recorded: bool = False


async def handle_knowledge_restore(input: KnowledgeRestoreInput) -> KnowledgeRestoreOutput:
    """The restore, and the one audit row a call leaves: the record `_write_back` writes
    before its first write, or for a call that ends before it a row that names why
    nothing was restored. A live source's schema card is refused before anything is read
    (`LIVE_CARD_LOCKED`): its cards writer writes it again."""
    require_live_card_writer(input.source_uri, writer_actor())
    call = _Call(asyncio.Event())
    output = await _restore(input, call)
    if not call.recorded:
        await audit.emit(
            RESTORE_EVENT,
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor() or "-",
            subject={
                "org": input.org,
                "namespace": input.namespace,
                "source_uri": input.source_uri,
                "if_revision": input.if_revision,
                "restored": False,
                "reason": output.reason,
            },
            request_id=request_id_var.get() or "",
        )
    return output


async def _record(doc: DocumentRow, at: datetime, restored_version: int) -> None:
    """Write the restore's record: the delete's time, to the second, and the version the
    restore writes the document back at. Filed under the target, as every knowledge write
    is: a document stored in the derived shadow is named by its label alone
    (`audit_label.subject_field`), which lists the row only to the label's readers. A
    record that cannot be written refuses the restore, which has written nothing yet."""
    target = naming.target_of(doc.namespace)
    try:
        await audit.emit_strict(
            RESTORE_EVENT,
            org=doc.org,
            namespace=target,
            actor=writer_actor() or "-",
            subject={
                "org": doc.org,
                "namespace": target,
                "source_uri": doc.source_uri,
                "revision": doc.revision,
                "deleted_at": at.replace(tzinfo=UTC, microsecond=0).isoformat(),
                "restored_version": restored_version,
                **audit_label.subject_field(doc),
            },
            request_id=request_id_var.get() or "",
        )
    except Exception as e:  # any failure of the insert: no restore without its record
        raise BackendUnavailableError(
            "the restore's record could not be written; call knowledge.restore again",
            operation="knowledge.restore",
        ) from e


async def _restore(input: KnowledgeRestoreInput, call: _Call) -> KnowledgeRestoreOutput:
    # not served: a restore writes rows back; it serves no text
    org, ns, uri = input.org, input.namespace, input.source_uri
    # Judged after the read (`_served_row`), whose bytes and Postgres statements would tell a
    # hidden row from none: the figures are held back by the org, before the read.
    scope = await label_scope.scope(org, [naming.target_of(ns)])
    await request_work.withhold_store_parts_in(org)
    # Sequential from the first read: a restore right after the caller's delete must see it.
    # Under the Postgres authority the document's head answers for the delete instead.
    with own_write_reads():
        doc = await _served_row(org, ns, uri, scope)
        # Before `not_found`: a purged document has no row left.
        if (purged := await _purged_answer(org, naming.target_of(ns), uri, doc)) is not None:
            return purged
        if doc is None:
            return KnowledgeRestoreOutput(restored=False, reason="not_found")
        if doc.superseded_at is None:
            return _answer(doc, restored=False, reason="live")
        if input.if_revision is not None and input.if_revision != doc.revision:
            return _answer(doc, restored=False, reason="revision_mismatch")
        if doc.superseded_at < naive_utc_now() - RESTORE_WINDOW:
            return _answer(doc, restored=False, reason="expired")
        if await _moved_to_mirror(doc):
            return _answer(doc, restored=False, reason="not_restorable")
        # Before the rules and the claim, which a moved document does not need; _claimed
        # reads it again.
        if (moved_to := await _moved_to(doc)) is not None:
            return _answer(doc, restored=False, reason="moved", moved_to=moved_to)
        # An agent's restore of a protected document (a tombstone keeps its protection);
        # the claim's re-read refuses a version other than this one.
        await document_rules.judge(
            "knowledge.restore",
            org=org,
            namespace=ns,
            uri=uri,
            actor=document_rules.review_actor(),
            prior=doc,
        )
        # Run to its end under the claim; a cancelled caller's restore is taken back.
        try:
            out = await shielded(
                _claimed(doc, doc.superseded_at, scope, call), name="knowledge.restore"
            )
        except asyncio.CancelledError:
            call.caller_gone.set()
            raise
    if not out.restored:
        return out
    # After the claim is released: restoring up to 200 decisions outlasts its block share.
    restored, replaced, expired = await _restore_decisions(doc)
    return out.model_copy(
        update={
            "decisions_restored": restored,
            "decisions_not_restored": DecisionsNotRestored(replaced=replaced, expired=expired),
        }
    )


async def _served_row(
    org: str, ns: str, uri: str, scope: label_scope.LabelScope
) -> DocumentRow | None:
    """The row the address is answered by and restored from, of the newest row under
    `ns`'s target and under the target's derived shadow, deleted or live, each read as an
    own write whatever label columns it carries, judged as `documents.label_split` judges
    an address (`label_scope.judged_rows`): the live rows under either name, else the
    newest deleted one. Of those, the newest `scope`, the request's label scope of the
    target, admits, noted for the call's audit rows (`audit_label.note`); else None. So a
    deleted row is never written back beside a live document under the other name, and a
    judged row that carries a removal entry its caller does not hold, a label set it does
    not read, or, while the removals are unread, any entry whose holder it does not hold,
    answers as an empty address does: no answer takes its doc_id or revision from it, and
    nothing is restored. A person's kept version (`label_scope.holds_kept` over the row's
    entries) that `scope` does not admit decides nothing: the shared version under the
    other name is restored beside it, the pair a kept write leaves, and the answer is the
    one the address gives with no kept version. The shadow's read runs uncounted in the
    request (`documents._newest`)."""
    # not served: a restore writes rows back; it serves no text
    found = await asyncio.gather(
        *(
            documents_repo.get_one(org, name, uri, include_superseded=True, own_write=True)
            for name in naming.key_names(ns)
        )
    )
    heads: list[dict[str, Any]] = [
        {"superseded_at": r.superseded_at, "version": r.version, "row": r}
        for r in found
        if r is not None
        and (label_scope.admits(r, scope) or not label_scope.holds_kept(r.input_namespaces))
    ]
    judged = label_scope.judged_rows(heads, deleted_column="superseded_at")
    admitted: list[DocumentRow] = [j["row"] for j in judged if label_scope.admits(j["row"], scope)]
    served = max(admitted, key=lambda r: r.version, default=None)
    if served is not None:
        # The call's audit rows name the document only to its label's readers.
        audit_label.note(served)
    return served


async def _restore_decisions(doc: DocumentRow) -> tuple[int, int, int]:
    """The decisions the cascade retired with the document: (restored, replaced,
    expired). Never fails the restore, which stands; the cascade's next pass revives the
    rest only within the restore window and while `decision_cascade_enabled` is on (R3).
    A document stored in the derived shadow has none, and no edge is read: mining refuses
    a reserved name (`decision_extract._target`) and a label that names a namespace
    (`decision_extract._label`), so no edge names the shadow. The target's edges at the
    address are those of the target's row, which a restore in the shadow leaves deleted,
    so their decisions stay retired."""
    from server.memory.app import decision_lineage

    if naming.is_shadow(doc.namespace):
        return 0, 0, 0
    try:
        counts = await decision_lineage.restore_for_document(doc.org, doc.namespace, doc.source_uri)
    except Exception as e:  # noqa: BLE001 — the document restore stands; the cascade revives them
        degradations.partial("knowledge.restore", "decisions_deferred", e)
        return 0, 0, 0
    if any(counts):
        note_budget_shape("decisions")
    return counts


async def _records_of(
    org: str, target: str, source_uri: str, doc: DocumentRow | None
) -> list[list[Removal]]:
    """The address's `removed` and `purged` records, newest first, under each name that
    files those of `doc`: the name it is stored under, where a removal of the document
    itself files them (an erasure of a derived document stored in the derived shadow,
    there), then `target`, where a source files the removals of its copies. With no row
    (`doc` None), the target's alone: the records of a row the caller may not read are
    not read."""
    names = dict.fromkeys([target if doc is None else doc.namespace, target])
    found = await asyncio.gather(
        *(document_removals.removed_records_of(org, name, [source_uri]) for name in names)
    )
    return [records.get(source_uri, []) for records in found]


async def _purged_answer(
    org: str, target: str, source_uri: str, doc: DocumentRow | None
) -> KnowledgeRestoreOutput | None:
    """`purged` when the address's document was removed for privacy, else None, from the
    address's records (`_records_of`): for a deleted row the caller may read, a removal
    that names its doc_id, under the name it is stored under or its target; with no row
    the caller may read (none left, or one `_served_row` left out), any privacy removal
    filed under `target`. A removal a legal hold deferred answers nothing: its document
    restores as any deleted one."""
    if doc is not None and doc.superseded_at is None:
        return None
    doc_id = None if doc is None else record_doc_id(doc.doc_id)
    removal = next(
        (
            found
            for records in await _records_of(org, target, source_uri, doc)
            if (found := privacy_removal(records, doc_id)) is not None
        ),
        None,
    )
    if removal is None:
        return None
    # Validated: a privacy record's cause is one of the causes the answer names.
    return KnowledgeRestoreOutput.model_validate(
        {
            "restored": False,
            "reason": "purged",
            "purge_cause": removal.cause,
            "purged_at": removal.changed_at,
            "doc_id": removal.doc_id,
        }
    )


async def _claimed(
    doc: DocumentRow, at: datetime, scope: label_scope.LabelScope, call: _Call
) -> KnowledgeRestoreOutput:
    """The restore under the source's claim, from the re-read to the write back; `at` is
    the delete's time on the retired row. The re-read is judged by `scope` as the first
    read was."""
    # not served: a restore writes rows back; it serves no text
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    # The suites and the erasures of a document stored in the shadow are its target's; its
    # privacy records are read under both names (`_records_of`).
    target = naming.target_of(ns)
    # Under the Postgres authority a document whose keys it cannot store is refused (422)
    # before anything is brought back: its write-back and its undo would both be refused.
    documents_repo.check_storable([doc.model_dump()])
    # Held by a required regression suite before anything is brought back: the hash of
    # the title and text the write-back stores, never the stored column.
    admission = await document_gate.require(
        org, target, uri, sha256_document_text(f"{doc.title}\n{doc.content}")
    )
    async with source_claims.claim_source(org, ns, uri) as held:
        if not held:
            raise BackendUnavailableError(
                "another write of this source holds it", operation="knowledge.restore"
            )
        current = await _served_row(org, ns, uri, scope)
        # A privacy removal recorded since the first check: nothing is written.
        if (purged := await _purged_answer(org, target, uri, current)) is not None:
            return purged
        if current is None or (current.namespace, current.version) != (ns, doc.version):
            raise PreconditionFailedError(
                "the document changed while it was restored; call knowledge.restore again"
            )
        # The row written back is the one read under the claim: a user erasure writes
        # ERASED over a name in place, which moves no version.
        doc = current
        # A tombstone a reconcile published again with no text, its text past the restore
        # horizon (`pg_documents.hold_tombstones`): its hash names the text it lost.
        if not doc.content and doc.content_sha256 not in (
            "",
            sha256_document_text(f"{doc.title}\n{doc.content}"),
        ):
            return _answer(doc, restored=False, reason="not_restorable")
        # A move writes its row under this claim, right after its tombstone: a restore that
        # read the tombstone before that row lands finds it here.
        if (moved_to := await _moved_to(doc)) is not None:
            return _answer(doc, restored=False, reason="moved", moved_to=moved_to)
        # A delete's retirement of the chunks still to land would retire them again after
        # this restore brought them back.
        if await documents_repo.publication_may_land(org, ns, uri):
            raise BackendUnavailableError(
                "a publication of this source may still land (a parked one waits for an"
                " operator); call knowledge.restore again",
                operation="knowledge.restore",
            )
        versions = await restore_repo.retired_by_delete(org, ns, uri, doc.revision, at)
        # Without the delete's rows, a restore that failed after the chunks left them
        # live under the retired row.
        ingestions = versions or await restore_repo.live_versions(org, ns, uri, doc.revision)
        if not ingestions:
            return _answer(doc, restored=False, reason="not_restorable")
        if await _erased(doc, ingestions, signed=bool(versions)):
            if not versions:  # live leftovers of a cut-off restore: retire them again
                await _relist(doc, ingestions, at)
            return _answer(doc, restored=False, reason="not_restorable")
        return await _write_back(doc, versions, ingestions, at, call, admission)


async def _write_back(
    doc: DocumentRow,
    versions: list[int],
    ingestions: list[int],
    at: datetime,
    call: _Call,
    admission: DocumentAdmission,
) -> KnowledgeRestoreOutput:
    """Make the deleted revision live, then take it back if an erasure turned up meanwhile.
    `versions` empty means the delete's rows are gone (a cut-off restore's leftovers). A
    restore taken back leaves its record: the document's row is deleted again at the
    delete's time, so the record changes no read."""
    caller_gone = call.caller_gone
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    signed = bool(versions)
    # Reads before any write: the undo covers everything from the first write to the answer.
    original = await _original(doc)
    dropped = documents_repo.NO_ORIGINAL if original == "gone" else {}
    if doc.artifact_sha256 and await blobs.locate(org, ns, doc.artifact_sha256) is None:
        dropped = {**dropped, "artifact_sha256": ""}  # the sweep took it too
    if caller_gone.is_set():
        return _answer(doc, restored=False, reason="not_restorable")
    # A restored source is live again: refused at the org's limit before any write.
    await org_quota.refuse(org, org_quota.DOCUMENTS, documents_repo.new_source(doc))
    restored_version = documents_repo.version_past(doc.version)
    row = documents_repo.build_document_row(
        doc, version=restored_version, superseded_at=None, **dropped
    )
    await _record(doc, at, restored_version)
    call.recorded = True
    try:
        if versions:
            await chunk_writes.unretire(org, ns, uri, versions, at)
        # Over the version read under the claim: an older build's text write takes no
        # claim, and one committed since refuses this restore (under the Postgres
        # authority).
        await documents_repo.insert_one(
            row,
            admission=admission,
            over=doc.version,
        )
        live = await chunks_repo.count_active_for_doc(org, ns, uri)
        # An erasure registered while this ran may have passed the rows already.
        covering = await _ledger_covering(doc, signed=signed)
    except BaseException as e:  # the claim's timeout cancels too: the undo must run
        if not await _undo_after_failure(doc, ingestions, restored_version, at, signed=signed):
            raise  # a legal hold kept the document restored: the failure says what happened
        if isinstance(e, DocumentErased):  # an erasure removed it since: as any erasure
            await chunk_writes.reset_after_erasure(org, ns)  # the index rows it filled
            return _answer(doc, restored=False, reason="not_restorable")
        if isinstance(e, PublicationPending):  # committed, then taken back: not committed
            raise BackendUnavailableError(
                "the restore was taken back; call knowledge.restore again",
                operation="knowledge.restore",
            ) from e
        raise
    # An undo a legal hold refuses keeps the document restored: the restore stands.
    if (covering or caller_gone.is_set()) and await _undo(
        doc, ingestions, restored_version, at, erased=bool(covering)
    ):
        if covering:  # the erasure may have passed the index rows this restore filled
            await chunk_writes.reset_after_erasure(org, ns)
        return _answer(doc, restored=False, reason="not_restorable")
    # Only once the restore stands: one taken back leaves the delete's records in place.
    ctx = WriteContext.stored(
        row,
        route="knowledge.restore",
        actor=writer_actor(),
        prior=doc,
        inert_edges="revive",
        answers=False,
    )
    assert ctx.row is not None  # a stored write carries its row
    await document_effects.guarded(
        anchoring.revive(doc, ctx.row, actor=ctx.actor, at=naive_utc_now_ms()), ctx
    )
    await document_effects.after_publish(ctx)
    return _answer(doc, restored=True, chunks_restored=live, original=original)


async def _erasure_found(doc: DocumentRow, *, signed: bool) -> bool:
    """Whether an erasure may cover the document, for an undo after a failure; an
    unreadable ledger counts as none, so the row goes back retired rather than deleted."""
    try:
        return bool(await _ledger_covering(doc, signed=signed))
    except Exception:  # noqa: BLE001 — the undo must run; the row goes back retired
        return False


async def _undo_after_failure(
    doc: DocumentRow, ingestions: list[int], restored: int, at: datetime, *, signed: bool
) -> bool:
    """`_undo` after a failed write-back: False when a legal hold kept the document
    restored."""
    return await _undo(
        doc, ingestions, restored, at, erased=await _erasure_found(doc, signed=signed)
    )


async def _undo(
    doc: DocumentRow, ingestions: list[int], restored: int, at: datetime, *, erased: bool
) -> bool:
    """Take back what this call wrote and retire its ingestions again at the delete's time:
    its row deleted when an erasure may cover it, as the erasure deletes every row it
    reaches, else the newest row written back retired; deleted too when an unfinished
    erasure the ledger read missed holds that retired row back (ErasureUnfinished). False
    when a legal hold placed meanwhile refuses retiring the live row again: the document
    stays restored."""
    # not served: a restore writes rows back; it serves no text
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    if erased:
        await _drop_restored(org, ns, uri, restored)
    else:
        newest = await documents_repo.get_one(org, ns, uri, include_superseded=True)
        if newest is not None and newest.revision == doc.revision:
            try:
                with governance_journal.not_journalled("knowledge.restore_undo"):
                    await documents_repo.insert_one(
                        documents_repo.build_document_row(
                            newest,
                            version=documents_repo.version_past(max(restored, newest.version)),
                            superseded_at=newest.superseded_at or at,
                        ),
                        admission=NO_NEW_TEXT,
                        over=newest.version,
                    )
            except PublicationPending:
                pass  # the retired row is committed: the delivery worker publishes it
            except (HeadMoved, DocumentErased):
                pass  # a later write took the source, or an erasure removed it
            except ErasureUnfinished:  # an erasure may reach it: it goes as one deletes it
                await _drop_restored(org, ns, uri, restored)
            except (LegalHoldError, HoldsUnreadableError) as e:
                if newest.superseded_at is None:
                    log.info("knowledge.restore: %s kept restored: %s", uri, e.code)
                    return False
    await _relist(doc, ingestions, at)
    return True


async def _drop_restored(org: str, ns: str, uri: str, restored: int) -> None:
    """The row this call wrote back deleted, as an erasure deletes every row it reaches.
    Under the Postgres authority the restored head and any delivery of it go first, so no
    publication brings the row back."""
    with governance_journal.not_journalled("knowledge.restore_undo"):
        await documents_repo.drop_committed(org, ns, uri, restored)
        await restore_repo.delete_row(org, ns, uri, restored)


async def _relist(doc: DocumentRow, ingestions: list[int], at: datetime) -> None:
    for version in ingestions:
        await chunks_repo.mark_doc_superseded(
            doc.org, doc.namespace, doc.source_uri, only_version=version, when=at
        )


async def _moved_to(doc: DocumentRow) -> str | None:
    """Where a move took the document, when its tombstone is a move's (a `knowledge.move`
    row counts for it): the namespace, its one restore point, or '' when the caller may not
    read it, so the answer names no place it cannot see. None for a delete."""
    if doc.superseded_at is None:
        return None
    there = await deletions.moved_to(doc.org, doc.namespace, doc.source_uri, doc.superseded_at)
    if there is None:
        return None
    if there and await row_in_scope(doc.org, there, hides_answer=False):
        return there
    return ""


async def _moved_to_mirror(doc: DocumentRow) -> bool:
    """Whether `doc` is a copy the sync wrote at the namespace address of an assigned
    source of its namespace whose copies live in the namespace's mirror, each read by the
    readers its own list admits. The copy's own source id decides, by its latest
    registration in the namespace, active or not; once none names the id (its name taken
    by a newer source), whether a switch to `access: mirrored` retired the copy. A copy
    stored in the derived shadow is judged by its target, which registers its source and
    files its retirements (`home`). No read for a document another actor wrote or one at
    another address."""
    source_id = copy_source_id(doc.source_uri)
    if doc.actor != SYNC_WORKER_ACTOR or not source_id:
        return False
    target = naming.target_of(doc.namespace)
    for _, namespace, name in await sources_repo.names_by_id(doc.org, [source_id]):
        if namespace != target:
            continue  # the id another namespace's source holds: none of this copy's
        src = await sources_repo.latest_source(doc.org, namespace, name)
        if src is not None and src.source_id == source_id:
            return src.access in MIRROR_ACCESS
    from server.knowledge.app.source_retirements import RECORDED  # it imports this module

    records = await document_removals.removed_records_of(doc.org, target, [doc.source_uri])
    retired = restorable_removal(records.get(doc.source_uri, []), record_doc_id(doc.doc_id))
    return retired is not None and (retired.cause, retired.mechanism) == RECORDED[ACCESS_CHANGED]


def _answer(doc: DocumentRow, **fields: Any) -> KnowledgeRestoreOutput:
    return KnowledgeRestoreOutput(doc_id=doc.doc_id, revision=doc.revision, **fields)


async def _erased(doc: DocumentRow, ingestions: list[int], *, signed: bool) -> bool:
    """An erasure erased the original, stamped the ingestions' chunks, or one that may
    reach the document had not finished when it was written (still running, failed, or
    completed since)."""
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    if doc.blob_erased_at is not None:
        return True
    if await restore_repo.erased_chunks(org, ns, uri, ingestions):
        return True
    return bool(await _ledger_covering(doc, signed=signed))


async def _ledger_covering(doc: DocumentRow, *, signed: bool) -> list[dict[str, Any]]:
    """The ledger's erasures, unfinished when the document was written, that may reach it;
    a user's covers only its writer's revision when the delete's signature is there
    (`signed`), any user's otherwise. A document stored in the shadow is reached by its
    target's erasures, which erase the shadow with it."""
    since = int(doc.ingested_at.replace(tzinfo=UTC).timestamp())
    user = doc.user_id if signed else None
    target = naming.target_of(doc.namespace)
    rows = await ledger_reads.unfinished_reaching(
        doc.org, target, user, since, ledger_reads.LEDGER_CLOCK_MARGIN_S
    )
    return [
        r for r in rows if may_cover_documents(str(r["scope_type"]), str(r["scope_value"]), target)
    ]


async def _original(doc: DocumentRow) -> Literal["kept", "gone", "none"]:
    if not doc.blob_path:
        return "none"
    held = await blobs.locate(doc.org, doc.namespace, doc.blob_path)
    return "kept" if held is not None else "gone"
