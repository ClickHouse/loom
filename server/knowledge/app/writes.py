"""knowledge.add / upsert / bulk_add / update_metadata / delete / bulk_delete: documents and
their chunks written to `loom.documents` / `loom.chunks`, embedded inline by the configured
embedder.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, TypeGuard

from server.auth import namespace_labels
from server.auth.machines import is_machine_subject
from server.core import (
    audit_label,
    governance_journal,
    ifc,
    label_scope,
    leases,
    naming,
    org_quota,
    pg,
    request_work,
    rmt_carry,
    unconfirmed,
)
from server.core.background import bounded_gather
from server.core.ch import (
    WriteAttempts,
    decision_reads,
    get_client,
    own_write_reads,
    sequential_reads,
    write_attempts,
    write_limit_s,
)
from server.core.datetimes import naive_utc_now_ms
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ChecksRequiredError,
    DocumentLockedError,
    DraftLimitError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
    ModelCallDeferred,
    ModelCallRefused,
    ModelEndpointInsecure,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import sha256_document_text as _content_sha256
from server.core.instances import fleet_at_cached
from server.core.label_scope import LabelScope
from server.core.pg_lease import PublicationPending, answered
from server.core.principals import PROCESS_PREFIX
from server.core.repo_base import _CHClient
from server.core.shielded import finish_cleanup
from server.core.token_counter import TokenCounter
from server.core.vectors import codes_state
from server.embedding import EmbedderInputTooLarge, get_embedder, length_refusal
from server.knowledge.api.models_anchors import (
    ConfirmResultOut,
    DecisionWarningOut,
    DerivedFromIn,
    MarkRef,
)
from server.knowledge.api.models_knowledge import (
    DocumentChecksHeld,
    KnowledgeAddInput,
    KnowledgeAddOutput,
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeBulkDeleteInput,
    KnowledgeBulkDeleteOutput,
    KnowledgeDeleteInput,
    KnowledgeDeleteOutput,
    KnowledgeIngestInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpdateMetadataOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
    _KnowledgeBulkDeleteResult,
    _KnowledgeBulkEntry,
    _KnowledgeBulkEntryOutcome,
    _KnowledgeBulkEntryResult,
    _KnowledgeEntryRefusal,
)
from server.knowledge.app import anchoring as anchoring_app
from server.knowledge.app import (
    chunk_writes,
    client_channel,
    datasets,
    decision_links,
    discussion_writes,
    document_effects,
    document_gate,
    document_rules,
    drafts,
    field_masking,
    hidden_reads,
    hidden_visible,
    item_links_write,
    key_outputs,
    legal_holds,
    link_targets,
    marks_confirm,
    mirror_access_sets,
    protection,
    screening,
    source_claims,
    vector_reuse,
    window_settings,
)
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.vector_reuse import ReusePath
from server.knowledge.domain import (
    access_list,
    document_review,
    hidden_text,
    mark_notes,
    provenance,
    source_fields,
    unfurl,
    write_outcome,
)
from server.knowledge.domain.chunking import (
    Chunk,
    TextShape,
    chunk_document,
    embedding_text,
    turn_spans,
)
from server.knowledge.domain.discussion import discussion_kind
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.drafts import drafted_evidence, publish_label
from server.knowledge.domain.frontmatter import Refused, merge_decisions
from server.knowledge.domain.legal_holds import (
    EMPTY,
    HeldSet,
    HoldsUnreadable,
    source_names_of,
    unreadable_message,
)
from server.knowledge.domain.sources import (
    SOURCE_METADATA_OWNERS,
    SYNC_WORKER_ACTOR,
    json_object,
    require_live_card_writer,
    source_metadata,
    source_tags,
)
from server.knowledge.domain.text_owner import owned_outside_loom
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import erasure_hold, held_items
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved, HeadUnpublished
from server.live.domain.cards import CARD_ROOT as LIVE_CARD_ROOT
from server.memory.app import labels as write_labels
from server.memory.app.provenance import acting_actor, writer_actor
from server.memory.domain import labels as label_rules
from server.memory.domain import trust
from server.memory.domain.labels import LabelSet, Pair, RowLabel
from server.memory.domain.lineage import source_name_of
from server.memory.domain.provenance import (
    copied_of,
    fenced_class,
    kept_text_class,
    stricter_class,
)
from server.observability import audit, metrics
from server.observability.event_args import validation_error_text
from server.observability.otel import traced
from server.settings import settings

log = logging.getLogger(__name__)


if TYPE_CHECKING:
    from fastapi import HTTPException

    from server.embedding import Embedder
    from server.knowledge.domain.discussion import TurnMap
    from server.knowledge.store.chunks import ChunkInsertRow
    from server.knowledge.store.documents import DocumentInsertRow, DocumentRow

# The routes of a text write, which its effects name (`document_effects`).
TextRoute = Literal["knowledge.add", "knowledge.upsert"]
# The ops whose wire handlers label the write (`_labelled`).
KNOWLEDGE_UPSERT: Final = "knowledge.upsert"
KNOWLEDGE_BULK_ADD: Final = "knowledge.bulk_add"
# A write's original: (blob_path, blob_size, blob_content_type, original_filename).
Original = tuple[str, int, str, str]


class _Fresh(NamedTuple):
    """The original a write brings: bytes it sends (`b64`), or one a source worker uploaded
    under its turn's claim and the put verified, already in the write's namespace (`b64`
    '')."""

    sha: str
    size: int
    content_type: str
    filename: str
    b64: str


def authorship(
    input: KnowledgeAddInput | KnowledgeBulkAddInput | KnowledgeIngestInput,
    *,
    ingested_format: str = "",
) -> dict[str, str]:
    """`authorship_of` the body's agent, session and declared class, written by the actor
    the review judges (`document_rules.review_actor`); an ingest's file read as
    `ingested_format`."""
    return authorship_of(
        agent=input.agent,
        session_id=input.session_id,
        source_class=input.source_class,
        actor=document_rules.review_actor(),
        ingested_format=ingested_format,
    )


def authorship_of(
    *,
    agent: str,
    session_id: str,
    source_class: str | None,
    actor: str | None = None,
    ingested_format: str = "",
) -> dict[str, str]:
    """Who writes a document and what it is. The end user comes from the
    request's identity, never its body (an end-user token's `sub`, a token's
    `read_user_id`), so no body can make a row erasable as someone else's; only
    the write's computed label can, when it holds a person's entry, which makes the
    document that person's (`handle_knowledge_upsert_op`); the
    agent is the one an end-user token signs in when it names one, else the
    body's; the session (a chat, an agent run) is the body's; the class is
    the operation's `asserted` unless the body declares a downgrade
    (`derived`, `external`, `imported`), as `memory.set` takes it, or the file is
    ingested as a format of other people's words (`source_class_for`). The actor is
    `actor`, else `writer_actor()`."""
    from server.auth.context import current_auth
    from server.memory.domain.provenance import source_class_for

    auth = current_auth()
    asserted = auth.agent_principal.removeprefix("agent:") if auth is not None else ""
    return {
        "agent": asserted or agent.strip() or "-",
        "user_id": (auth.read_user_id if auth is not None else "") or "-",
        "session_id": session_id.strip() or "-",
        "actor": writer_actor() if actor is None else actor,
        "source_class": source_class_for(
            default="asserted", requested=source_class, ingested_format=ingested_format
        ),
    }


_AUTHOR_COLUMNS = ("agent", "user_id", "session_id", "actor", "source_class")


def folded_metadata(
    body: KnowledgeAddInput | _KnowledgeBulkEntry | KnowledgeIngestInput,
) -> dict[str, Any]:
    """The `metadata` a write stores: `body`'s, with its `source_link` and
    `source_modified_at` under their keys (`source_fields.fold`). Every later step of a
    write reads them there: the lock on a sync's `source_*` keys, the document row and
    each chunk row. A write that names neither keeps the metadata it gave, so it clears
    a link an earlier write stored."""
    return source_fields.fold(
        body.metadata, source_link=body.source_link, source_modified_at=body.source_modified_at
    )


def _fresh_original(body: KnowledgeAddInput, stored: Original | None = None) -> _Fresh | None:
    """The original a write of `body` brings: `stored`, a source worker's verified upload
    (ValueError beside bytes the body sends), else the bytes the body sends, refused 422
    when they are no base64, before the write reads or decides anything over them; None
    for neither. The only reader of `original_bytes_b64`."""
    sent = body.original_bytes_b64
    if stored is not None:
        if sent:
            raise ValueError("stored_original and original_bytes_b64 are exclusive")
        sha, size, content_type, filename = stored
        return _Fresh(sha, size, content_type, filename, "")
    if not sent:
        return None
    try:
        raw = base64.b64decode(sent, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValidationError(f"original_bytes_b64 is not valid base64: {e}") from e
    sha = hashlib.sha256(raw).hexdigest()
    return _Fresh(sha, len(raw), body.blob_content_type.strip(), body.original_filename, sent)


def _sha_of(fresh: _Fresh | None) -> str:
    return fresh.sha if fresh is not None else ""


# How often a settle looks again whether a store's unanswered sends still run.
_SETTLE_POLL_S = 1.0  # not a setting: the send's own bound ends the wait


def _settle_by(reads_after: int = 0) -> float | None:
    """When (monotonic) a settle must have its verdict by, under a lease (a source claim):
    the latest a send of the cleanup can start (`rmt_carry.lease_last_start`), less one
    statement's bound (`ch.write_limit_s`) for the read and the cleanup's first sends, and
    one more for each of `reads_after`, the statements its caller waits on after the settle
    before its own cleanup's first send. A cleanup send that starts later is refused by its
    guard. None outside a lease."""
    last = rmt_carry.lease_last_start()
    return None if last is None else last - (1 + reads_after) * write_limit_s()


def _no_verdict(own: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """None of `own` gone: kept, with no verdict in time (logged; `RowSent.unlanded`)."""
    log.warning(
        "knowledge write: the rows of %d sources may have landed, and keep their chunks: "
        "no verdict can come before their claim's last send",
        len(own),
    )
    return []


def _known_in(e: BaseException) -> bool:
    """Whether a document store that raised `e` has its rows in: committed under the
    Postgres authority (the worker publishes them), or in with only the retirement of
    older chunks failed."""
    return isinstance(e, PublicationPending | documents_repo.OlderNotRetired)


@dataclass
class RowSent:
    """What the store of document rows sent (a text write's, an edit's, a move's copy):
    the client's attempts at the insert (`ch.write_attempts`, None until it starts) and
    the insert's guarded sends the server left unanswered (`rmt_carry.unanswered_sends`).
    A bulk write holds those of its last insert: each one before it was a commit that a
    moved head refused (`HeadMoved`) before any send, and `moved` holds the addresses
    those commits found moved, whose entries it left out. `found_absent`: a read-back
    found none of the rows (`unlanded`)."""

    attempts: WriteAttempts | None = None
    moved: set[str] = field(default_factory=set)
    unanswered: set[str] = field(default_factory=set)
    found_absent: bool = False

    @contextmanager
    def sending(self) -> Iterator[None]:
        """The block of the rows' insert: its attempts counted, its unanswered sends kept."""
        self.found_absent = False
        with (
            write_attempts() as self.attempts,
            rmt_carry.unanswered_sends(keep_resent=True) as self.unanswered,
        ):
            yield

    def none_landed(self, e: BaseException) -> bool:
        """Whether the rows are known not to have landed once their store raised `e`:
        found absent by a read-back, raised before their insert started (a cancel marked
        in flight by an earlier commit included), or neither in (`_known_in`) nor in a
        commit that may have committed (`pg.may_have_committed`: its answer lost, or a
        cancel marked in flight) with no attempt of their insert that may have written."""
        if self.found_absent or self.attempts is None:
            return True
        if _known_in(e) or pg.may_have_committed(e):
            return False
        return self.attempts.none_may_land()

    def judged(self, e: BaseException) -> bool:
        """Whether the cleanup after `e` has rows to judge (`unlanded`): rows known not to
        have landed, or, under the ClickHouse authority, rows not known to be in or still
        to publish. There a cancel marked in flight (`pg.mark_commit_in_flight`) is an
        insert that may have landed, judged as any other. Under the Postgres authority
        ClickHouse is sent nothing before the commit, and what may have committed
        `pg.may_have_committed` says."""
        return self.none_landed(e) or (not pg.enabled() and not _known_in(e))

    async def unlanded(
        self,
        org: str,
        namespace: str,
        own: list[tuple[str, int]],
        e: BaseException,
        at: float,
        reads_after: int = 0,
    ) -> list[tuple[str, int]]:
        """Of `own` (each source and version the store wrote), those whose rows did not
        land: every one when they are known not to have (`none_landed`). Else those that no
        server holds a live row of at their version (`_live_versions`), once each send the
        server left unanswered when the store raised `e` at `at` (monotonic) can no longer
        run (`rmt_carry.unanswered_over`: in no replica's `system.processes`, or past the
        send's own bound). Under a lease that verdict must come by `_settle_by`, which
        leaves room for `reads_after`: when it cannot, the rows are kept at once, unread
        once that time has passed, and so they are when the read fails. A row kept so keeps
        its chunks, and the result is empty. The deployment's listing is read first, before
        the wait, so the read after the verdict is one statement."""
        if self.none_landed(e):
            return own
        by = _settle_by(reads_after)
        if by is not None and time.monotonic() >= by:
            return _no_verdict(own)
        client = get_client()
        try:
            with decision_reads():
                listing = await unconfirmed.listing(client)
            ids = sorted(self.unanswered)
            over: bool | None = not ids
            while over is False:
                over = await rmt_carry.unanswered_over(client, ids, at, by=by)
                if over is False:
                    left = _SETTLE_POLL_S if by is None else by - time.monotonic()
                    await asyncio.sleep(max(0.0, min(_SETTLE_POLL_S, left)))
            if over is None or (by is not None and time.monotonic() >= by):
                return _no_verdict(own)
            with decision_reads():
                uris = [uri for uri, _ in own]
                live = await _live_versions(org, namespace, uris, listing, client)
        except unconfirmed.ListingMissing as refused:
            # Its text names the engine, the cluster setting and the database, and the fix.
            log.warning(
                "knowledge write: the rows of %d sources may have landed, and keep their "
                "chunks unread: %s",
                len(own),
                refused,
            )
            return []
        except Exception as err:  # noqa: BLE001 — a row that may be live keeps its chunks
            log.warning(
                "knowledge write: the rows of %d sources may have landed, and keep their "
                "chunks unread: %s",
                len(own),
                error_summary(err),
            )
            return []
        gone = [(uri, v) for uri, v in own if all(found.get(uri) != v for found in live)]
        self.found_absent = len(gone) == len(own)
        return gone


async def _live_versions(
    org: str,
    namespace: str,
    source_uris: list[str],
    listing: unconfirmed.Listing | None,
    client: _CHClient,
) -> list[dict[str, int]]:
    """The live version of each of `source_uris` that each server asked holds, one dict
    per server, in one statement. On one server or on SharedMergeTree (`listing` None or
    `shared`), a read with sequential consistency, which sees every insert acknowledged
    before it. On a self-hosted replicated cluster, each replica's own read
    (`live_versions_on_replicas`): a sequentially consistent read there waits only for
    quorum inserts, so one replica may lack a row another acknowledged. A replica that
    does not answer fails the read."""
    if listing is None or listing.shared:
        with sequential_reads():
            return [await documents_repo.live_versions(org, namespace, source_uris, ch=client)]
    found = await documents_repo.live_versions_on_replicas(
        org, namespace, source_uris, listing.cluster, ch=client
    )
    if found is None:
        raise BackendUnavailableError("a replica the cluster lists did not answer")
    return found


async def _drop_own_chunks(
    org: str,
    namespace: str,
    own: list[tuple[str, int]],
    refusal: BaseException,
    now: datetime,
    embedding_model: str,
) -> None:
    """The chunks of a write whose document did not land (`own`: each (source, version)
    this write inserted, embedded with `embedding_model`) serve no published version and
    go before the error answers: retired, by rows that also cover chunks of an insert
    still to land, and deleted when an erasure removed the document the write was built
    from, or an unfinished erasure of the namespace held the document back after its
    chunks went in (`ErasureUnfinished`), so its text and author do not outlive the
    erasure. The index rows the write put in first are then removed: a namespace whose
    method is `hnsw` is asked to build its index again, and one with no index loses its
    partitions of the index table."""
    if isinstance(refusal, DocumentErased | ErasureUnfinished):  # first, whatever else
        try:
            with governance_journal.not_journalled("erasure.fence"):
                await knowledge_repo.delete_versions(org, namespace, own)
        except Exception as e:  # noqa: BLE001 — the write's own error is the answer, not this
            log.warning("knowledge write: its erased chunks stay: %s", error_summary(e))
        await chunk_writes.reset_after_erasure(org, namespace)
    try:
        with governance_journal.not_journalled("knowledge.reingest"):
            await knowledge_repo.retire_versions(
                org, namespace, own, embedding_models=[embedding_model], when=now
            )
    except Exception as e:  # noqa: BLE001 — the write's own error is the answer, not this one
        log.warning(
            "knowledge write: its unpublished chunks of %d sources stay: %s",
            len(own),
            error_summary(e),
        )


async def _undo_unlanded(
    org: str,
    namespace: str,
    own: list[tuple[str, int]],
    refusal: BaseException,
    now: datetime,
    embedding_model: str,
    held: screening.HeldWrite,
    row: RowSent,
) -> None:
    """For each row of `own` that did not land, its chunks dropped and the `held` rows of
    its source taken back (`cleanup_unlanded`). A row that is in, or may be, keeps both."""

    async def undo(gone: list[tuple[str, int]], refusal: BaseException) -> None:
        await _drop_own_chunks(org, namespace, gone, refusal, now, embedding_model)
        await held.undo({uri for uri, _ in gone})

    await cleanup_unlanded(org, namespace, own, refusal, row, undo, name="knowledge.write.unlanded")


async def cleanup_unlanded(
    org: str,
    namespace: str,
    own: list[tuple[str, int]],
    refusal: BaseException,
    row: RowSent,
    undo: Callable[[list[tuple[str, int]], BaseException], Awaitable[None]],
    *,
    name: str,
    reads_after: int = 0,
) -> list[tuple[str, int]]:
    """`undo` of the rows of `own` (each source and version a store of document rows
    wrote, what its insert sent in `row`) that did not land once the store raised
    `refusal` (`RowSent.unlanded`, which settles a row that may have, leaving room for
    `reads_after` of the caller's), in one cleanup that a repeated cancel does not cut
    (`finish_cleanup`, its task named `name`). What was written for a row that is in, or
    may be, stays: the rows kept are answered."""
    if not row.judged(refusal):
        return own
    at = time.monotonic()

    async def settled() -> list[tuple[str, int]]:
        gone = await row.unlanded(org, namespace, own, refusal, at, reads_after)
        if gone:
            await undo(gone, refusal)
        return gone

    gone = await finish_cleanup(settled(), name=name)
    return [r for r in own if r not in gone]


# Clock skew between hosts allowed for when an orphan's age is judged by its writer's
# `time_ns` version stamp.
_CLOCK_SKEW_MARGIN_S = 300  # not a setting: the orphan age setting widens the window


async def _retire_orphans(
    org: str, namespace: str, source_uris: list[str], now: datetime
) -> dict[str, int]:
    """Retire the chunks of sources with no document row whose version (a `time_ns`
    stamp) is older than the orphan age, and answer how many each source had: every
    writer inserts a new source's chunks before its row, so a younger version may be a
    first write's still to commit, which keeps its chunks; one that fails retires its own.
    The age is LOOM_KNOWLEDGE_ORPHAN_CHUNK_MIN_AGE_SECONDS, never less than an ingest
    pass and a margin for clock skew, the longest a writer holds chunks before its row."""
    if not source_uris:
        return {}
    age_s = max(
        settings.knowledge_orphan_chunk_min_age_seconds,
        settings.knowledge_ingest_max_pass_seconds + _CLOCK_SKEW_MARGIN_S,
    )
    cut = time.time_ns() - int(age_s * 1_000_000_000)
    old = await knowledge_repo.count_active_by_uri(org, namespace, source_uris, before_version=cut)
    if old:
        with governance_journal.not_journalled("knowledge.reingest"):
            superseded = dict.fromkeys(old, cut)
            await knowledge_repo.mark_docs_superseded(org, namespace, superseded, when=now)
    return old


async def unpublished_head(org: str, namespace: str, read: dict[str, int]) -> str | None:
    """Under the Postgres authority, the first source of `read` whose head, live or
    deleted, is above the version the full read answered. `read` holds each source with
    the version of the row the full read answered, 0 with no row: the source a single
    delete found no live document of, every source of a list, and every address of a
    privacy removal with the version its facts read answered. Such a head is one
    ClickHouse does not hold at its version, which the full read leaves out until the
    reconcile after a ClickHouse restore publishes it. A delete of a source with no live
    row commits no tombstone that would refuse it, and a list retires chunks and writes
    its record before its tombstones commit, so the delete is refused here
    (`head_refusal`: `HeadUnpublished` or `HeadMoved`, 409) before any record or
    retirement. A single delete of a live row is refused at the commit of its tombstone
    and answers the same (`_delete_found`). One read of the heads for the list."""
    return min(await _heads_above(org, namespace, read), default=None)


async def _heads_above(
    org: str, namespace: str, read: dict[str, int]
) -> dict[str, documents_repo.DocumentHead]:
    """`unpublished_head`'s read: under the Postgres authority, each source of `read`
    whose head, live or deleted, is above the version the full read answered, with that
    head, which carries its removal entries (`documents.document_heads`). Nothing is read
    under the ClickHouse authority."""
    if not read or not pg.enabled():
        return {}
    heads = await documents_repo.document_heads(
        org, namespace, list(read), deleted=True, own_write=True
    )
    return {u: head for u, head in heads.items() if head.version > read[u]}


async def _heads_left_out(
    org: str, namespace: str, committed: Mapping[str, int], read: Mapping[str, int]
) -> list[str]:
    """The sources of `read`, in address order, whose head the read of the document left
    out. `committed` holds each head's version as `documents.head_versions` answered it
    before that read, and `read` each source with the version of the row that read
    answered, 0 with none. A head above the row at one version before the read and after
    it is one ClickHouse does not hold, which the read confirmed and left out: the commit
    refuses a write over it (`pg_documents.commit`). With no head above its row nothing
    more is read."""
    above = sorted(u for u, version in read.items() if committed.get(u, 0) > version)
    if not above:
        return []
    # A head deleted or replaced between the two reads is not one the read of the
    # document left out: the write goes on, and its commit decides.
    still = await documents_repo.head_versions(org, namespace, above)
    return [u for u in above if still.get(u) == committed[u]]


async def _settle_left_out(
    body: KnowledgeAddInput,
    committed: Mapping[str, int],
    read: DocumentRow | None,
    seen: DocumentRow | None,
) -> write_outcome.Settled | None:
    """How a single text write of `body` ends over a head the read of the document left
    out (`_heads_left_out`), before it stores or embeds anything: HeadUnpublished (409)
    without `expected_revision`, else the `conflict` its commit would answer, marked
    `unpublished`, naming `seen`, the row the write decides over (`_seen` of `read`, the
    address's row). None: the write goes on."""
    versions = {body.source_uri: documents_repo.version_of(read)}
    if not await _heads_left_out(body.org, body.namespace, committed, versions):
        return None
    if body.expected_revision is None:
        raise HeadUnpublished(body.source_uri)
    live = write_outcome.live_of(seen)
    return write_outcome.Settled("conflict", live, live.current(), unpublished=True)


async def _entries_left_out(
    org: str,
    namespace: str,
    committed: Mapping[str, int],
    writing: Sequence[_KnowledgeBulkEntry],
    priors: Mapping[str, DocumentRow],
    seen: Mapping[str, DocumentRow],
) -> dict[str, _KnowledgeBulkEntryOutcome]:
    """`_settle_left_out` for the entries a list would write, `priors` their rows as the
    list read them and `seen` those it decides over (`_seen_all`): HeadUnpublished (409)
    for the first unguarded entry, in address order, over a head that read left out,
    which refuses the call; else the `conflict` outcome of each guarded one, naming its
    row in `seen`."""
    versions = {e.source_uri: documents_repo.version_of(priors.get(e.source_uri)) for e in writing}
    left_out = await _heads_left_out(org, namespace, committed, versions)
    guarded = {e.source_uri for e in writing if e.expected_revision is not None}
    if unguarded := [u for u in left_out if u not in guarded]:
        raise HeadUnpublished(unguarded[0])
    lives = {u: write_outcome.live_of(seen.get(u)) for u in left_out}
    return {
        u: _entry_settled(
            u, write_outcome.Settled("conflict", live, live.current(), unpublished=True)
        )
        for u, live in lives.items()
    }


async def head_refusal(org: str, namespace: str, uri: str) -> HeadMoved:
    """The 409 of a delete, a removal or a metadata edit of `uri`, a source with a head
    above the row its caller read, which `unpublished_head` named or the commit of a
    single delete's tombstone or of an edit's row refused: HeadUnpublished when the head
    is at one version before and after a read of the document that answers a row below
    it or none (`_heads_left_out`), else HeadMoved: a write committed since the caller's
    read of the document, which is what that text says. Read only for a refusal, and for
    a guarded single delete or edit refused so, which answers the `conflict` it marks
    (`_head_conflict`)."""
    committed = await documents_repo.head_versions(org, namespace, [uri])
    rows = await documents_repo.head_columns(
        org, namespace, [uri], (), deleted=True, own_write=True
    )
    versions = {uri: int(rows[uri]["version"]) if uri in rows else 0}
    if await _heads_left_out(org, namespace, committed, versions):
        return HeadUnpublished(uri)
    return HeadMoved(uri)


def _head_conflict(live: write_outcome.Live, refusal: HeadMoved) -> write_outcome.Settled:
    """The `conflict` of a guarded delete or metadata edit where an unguarded one is
    refused with `refusal` (`head_refusal`), naming `live`: marked `unpublished` for a
    head the read of the document leaves out (`HeadUnpublished`), as a guarded text
    write's over one (`_settle_left_out`), so its note says what ends it
    (`_unpublished_note`)."""
    unpublished = isinstance(refusal, HeadUnpublished)
    return write_outcome.Settled("conflict", live, live.current(), unpublished=unpublished)


def _unpublished_note(settled: write_outcome.Settled, uri: str) -> str:
    """The note of a guarded write, metadata edit or delete of `uri`, or of a bulk add's
    guarded entry, that stored nothing over a head the read of the document leaves out
    (`write_outcome.Settled.unpublished`): reading it again answers the same row, so the
    note says what ends that. '' for any other."""
    return _unpublished_text(uri) if settled.unpublished else ""


def _unpublished_text(uri: str) -> str:
    """`_unpublished_note`'s text for `uri`."""
    return mark_notes.refusal_text("conflict_unpublished", uri=uri)


async def _retire_leftovers(
    org: str, namespace: str, source_uri: str, *, below: int | None = None
) -> int | None:
    """Retire a deleted document's leftover chunks, under the source's claim, which the
    delete holds (as restore holds it from its read to its write-back), read again under
    it (the caller's reads are sequentially consistent): one a writer that takes no claim
    (an older build's) wrote again meanwhile is live then, keeps them, and this answers
    None. They go up to its version (a write that inserted newer chunks and has not
    committed keeps them), or with `below` only the versions older than that one, stamped
    at its delete as its tombstone retires them: under the Postgres authority that
    retirement may still be owed, and restore finds the delete by that stamp. Answers how
    many it retired. A source with no document row is `_retire_orphans`'s."""
    # not served: a write's prior row; the write serves no text
    doc = await documents_repo.get_one(org, namespace, source_uri, include_superseded=True)
    if doc is None or doc.superseded_at is None:
        return None  # written again since
    before = doc.version + 1 if below is None else below
    counts = await knowledge_repo.count_active_by_uri(
        org, namespace, [source_uri], before_version=before
    )
    await knowledge_repo.mark_doc_superseded(
        org, namespace, source_uri, before_version=before, when=doc.superseded_at
    )
    return counts.get(source_uri, 0)


async def _retire_late_chunks(
    org: str, namespace: str, tombstones: dict[str, int]
) -> dict[str, int]:
    """Under the ClickHouse authority, a delete's second look once its rows are in
    (`tombstones`: the version of each source's), under the claims the delete holds: a
    write that takes no claim (an older build's) and stamped an older version can insert
    its chunks after the tombstone's retirement ran and read the source before the
    tombstone's row landed, so neither retires them. One read of the sources' live
    chunks older than the newest of the tombstones, sequentially consistent as the
    caller's reads are (the insert may have landed on another replica); a source that
    holds any has those older than its own tombstone retired, as a second delete of it
    retires its leftovers (`_retire_leftovers`). Chunks at a
    tombstone's own version stay, as its first retirement leaves them: a write that
    stamped the same version is not the delete's to retire. Answers how many went at
    each such source. A failure is the delete's: its repeat retires them. Under the
    Postgres authority that write is refused, and drops its own chunks."""
    if pg.enabled() or not tombstones:
        return {}
    late = await knowledge_repo.count_active_by_uri(
        org, namespace, list(tombstones), before_version=max(tombstones.values())
    )
    return {
        uri: await _retire_leftovers(org, namespace, uri, below=tombstones[uri]) or 0
        for uri in late
    }


def _live_id(prior: DocumentRow | None) -> str:
    """The `doc_id` of the live document a write carries columns from (its original, its
    author), which an erasure since refuses (`documents.insert_one`'s `built_from`)."""
    return prior.doc_id if prior is not None and prior.superseded_at is None else ""


def _keeps_author(prior: DocumentRow | None, content: str, fresh_sha: str = "") -> bool:
    """Whether a write leaves a live document's text as it was (a re-save, a title or tag
    edit, with no original or the same one): the document stays whoever wrote that text
    and file, and keeps the time they were written (`_Plan.written_at`). A new original
    makes its uploader the author, whatever the text."""
    same_file = not fresh_sha or (prior is not None and fresh_sha == prior.blob_path)
    return (
        prior is not None and prior.superseded_at is None and prior.content == content and same_file
    )


def _author_for(
    prior: DocumentRow | None, content: str, author: dict[str, str], fresh_sha: str = ""
) -> dict[str, str]:
    """`author`, unless the write leaves a live document's text as it was
    (`_keeps_author`): then the document's own, so the writer's erasure still finds it.
    The class among them is the row's only where `_stored_class` keeps it."""
    if prior is not None and _keeps_author(prior, content, fresh_sha):
        return {c: str(getattr(prior, c)) for c in _AUTHOR_COLUMNS}
    return author


def _stored_class(
    head: DocumentRow | None,
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    stamp: dict[str, str],
    fresh: _Fresh | None = None,
    *,
    rewrite: bool = False,
) -> str:
    """The class a write of `body` over `head` as `stamp` stores: the one rule every text
    write takes its class from.
    - `rewrite`, an internal rewrite of a live document, whose stamp declares nothing
      of the text: one that keeps the document's text keeps the document's class when
      that is one Loom knows; one that changes the text, or is over a document that
      holds no class Loom knows, stores the stricter of the stamp's class and the
      document's (`stricter_class`).
    - A write that sends a live document's text again, with the original it holds,
      another or none, stores the stricter of the two when either is a copied class or
      the document holds none Loom knows (`copied_of`): kept copied text stays copied,
      a copied class the document names is never weakened, and a write that declares
      the text copied stores the stricter of that class and the document's, whatever
      else it sends.
    - Any other write stores what a sent `derived_from` decides (`_class_of`); without
      one, the document's class when it keeps the document's text and file
      (`_keeps_author`), else the stamp's.
    Over what those give, a labelled write stores no weaker class than a copied class
    a live document it replaces under the other name of its address names for the same
    text, and the text stays copied where that document holds no class Loom knows
    (`KnowledgeUpsertInput._replaced`, which `_labelled` sets; `kept_text_class`)."""
    declared = own = stamp["source_class"]
    live = head if head is not None and head.superseded_at is None else None
    same = live is not None and live.content == body.content
    if live is not None and rewrite:
        # A maintenance pass relabels no person's own text copied: the purge keys on `imported`.
        known = fenced_class(live.source_class) == live.source_class
        stored = (
            live.source_class if same and known else stricter_class(declared, live.source_class)
        )
    elif live is not None and same and copied_of(declared, live.source_class):
        stored = stricter_class(declared, live.source_class)
    else:
        if live is not None and _keeps_author(live, body.content, _sha_of(fresh)):
            own = live.source_class
        stored = _class_of(stamp, body) if body.derived_from is not None else own
    for other in getattr(body, "_replaced", ()):
        if other.content == body.content:
            stored = kept_text_class(stored, other.source_class)
    return stored


def actor_author_kind(actor: str, *, person: bool = False) -> str:
    """The author kind of text `actor` (`kind:subject`) writes itself: `person` when
    `person` says one stands behind its token (a personal token's own subject is an `sa:`
    one) and for a person's actor (`human:<subject>`); else `agent` for a machine
    identity's subject (`machines.is_machine_subject`) and any token that stands for no
    person (`process:<subject>`); '' for an actor that names no subject (a pipeline's)."""
    subject = trust.subject_of(actor)
    machine = not person and (is_machine_subject(subject) or actor.startswith(PROCESS_PREFIX))
    return provenance.writer_kind(machine_principal=machine, known=bool(subject))


def _person_behind(actor: str) -> bool:
    """Whether `actor` is the request's writer and a person stands behind its credential
    (`own_namespace.person_behind`: a sign-in, a personal token's creator)."""
    from server.auth import reach
    from server.auth.context import current_auth
    from server.auth.own_namespace import person_behind

    auth = current_auth()
    return actor == writer_actor() and bool(person_behind(auth, reach.org_of(auth)))


async def writer_author_kind(stamp: Mapping[str, str], stated: str | None = None) -> str | None:
    """The author kind of a write's new text before its body declares one (`_plan`):
    `stated`, the kind a sync states of its item; '' for text its writer copied from
    outside Loom (`stamp`'s class `imported` or `external`); else the kind of `stamp`'s
    actor, the writer the row records (`actor_author_kind`). None until every live
    process stores author kinds and evidence classes: an older build's rewrite of a
    Postgres head drops them. The one read of that gate a write makes: its plan and its
    settle both take this answer."""
    if not await fleet_at_cached(ifc.PROVENANCE_MIGRATION):
        return None
    if stated is not None:
        return stated
    if stamp["source_class"] in ifc.UNTRUSTED_CLASSES:
        return ""
    actor = stamp["actor"]
    return actor_author_kind(actor, person=_person_behind(actor))


def _require_source_tags_kept(
    prior: DocumentRow | None, writer: str, author_actor: str, tags: list[str]
) -> None:
    """Refuse a change to the `source:*` tags of a sync-written document by another
    writer that keeps the worker as its author (see `SYNC_WORKER_ACTOR`)."""
    if prior is None or author_actor != SYNC_WORKER_ACTOR or writer == SYNC_WORKER_ACTOR:
        return
    if source_tags(tags) != source_tags(prior.tags):
        raise ValidationError(
            f"{prior.source_uri!r} was written by a document source's sync; its source:* "
            "tags belong to the sync and cannot be changed here",
            code="SOURCE_TAGS_LOCKED",
        )


def _require_source_metadata_kept(
    prior: DocumentRow | None, writer: str, author_actor: str, metadata: dict[str, Any]
) -> None:
    """Refuse a change to the `source_*` metadata of a document a sync or the code
    pass's documents leg wrote, by another writer that keeps that actor as its author:
    a search hit says where a copy came from out of those keys of the row, and its
    writer reads the revision and the link it compares there."""
    if prior is None or author_actor not in SOURCE_METADATA_OWNERS or writer == author_actor:
        return
    if source_metadata(metadata) != source_metadata(json_object(prior.metadata)):
        raise ValidationError(
            f"{prior.source_uri!r} was written by {SOURCE_METADATA_OWNERS[author_actor]}; its "
            "source_* metadata belongs to that writer and cannot be changed here",
            code="SOURCE_METADATA_LOCKED",
        )


def next_revision(prior: DocumentRow | None) -> int:
    """The revision a new version of the source publishes: one past the latest, deleted
    or not. Every write of a source numbers it under the source's claim from the head it
    read there (`source_claims`), so no two number the same one. A write of an older build
    takes no claim: under the Postgres authority the second of two racing writes of a
    source is refused (`HeadMoved`), and under ClickHouse's both can number the same
    revision (the later version row wins)."""
    return (prior.revision if prior is not None else 0) + 1


def _original_of(prior: DocumentRow | None, author: dict[str, str]) -> DocumentRow | None:
    """The prior row whose original a write without fresh bytes may carry:
    not one an end user uploaded when someone else writes new text, so that
    user's erasure finds every original of theirs."""
    if prior is not None and prior.user_id not in ("-", author["user_id"]):
        return None
    return prior


async def _holds_kept(
    body: KnowledgeAddInput,
    stored: DocumentRow | None,
    seen: DocumentRow | None,
    *,
    held: HeldSet | None = None,
) -> None:
    """Refuse a write of `body` that drops a held source tag of `stored`, the document it
    replaces at its address, under the holds of its target: a document stored in a shadow
    is held as one of the target's. A document the request's label scope does not admit
    (`seen` is not `stored`, `_seen`) is replaced too, so its tags are kept as well: the
    held set the write read decides with the document's own source tags (`held`, read
    under the claim, `_holds_under_claim`; before it, `_target_holds`), with no read of
    either name's heads, so the write sends the same statements whatever tags that
    document carries, and the refusal is 422 `row_key_held` (`_row_key_held`), which
    names no hold."""
    if stored is not None and seen is not stored:
        if held is None:
            held = await _target_holds(body.org, naming.target_of(body.namespace))
        if source_tags(stored.tags) - source_tags(body.tags) and _covers(held, stored):
            raise _row_key_held()
        return
    await legal_holds.assert_tags_kept(
        body.org,
        body.namespace,
        {body.source_uri: (stored, body.tags)},
        holds_of=naming.target_of(body.namespace),
    )


async def refuse_unserved_held(
    org: str, namespace: str, source_uri: str, scope: LabelScope
) -> None:
    """Raise the 422 `row_key_held` a draft of `namespace`, a target, written under the
    request's label `scope` answers at `source_uri` when the live document there is one
    the request is not served (`_seen`) and a hold of the target covers it
    (`_covers`): the draft removes that document under its claim (`_draft_under_claim`),
    and the hold refuses the removal (`_head_after_removing_unserved`), whatever text the
    draft sends. For a writer that asks for no text it cannot store
    (`code_drafts.refuse_held`). The live document and the target's holds are read
    whatever they hold, the holds once per request (`_target_holds`)."""
    target = naming.target_of(namespace)
    # not served: the row a hold refusal judges; no text leaves it
    head, held = await asyncio.gather(
        documents_repo.get_one(org, namespace, source_uri, own_write=True),
        _target_holds(org, target),
    )
    if head is not None and await _seen(head, scope) is None and _covers(held, head):
        raise _row_key_held()


# What a document write or delete refused before it ran left undone.
_UNCHANGED: Final = "nothing was changed."


def refuse_unjudged(scope: LabelScope) -> None:
    """Refuse a document write or delete under `scope`, its request's label scope of the
    target, when the scope cannot tell the rows its caller reads from those it does not
    and no read of the rows' own sets can (`namespace_labels.short_scope` with `by_id`):
    the org's removals went unread, or the gate check that holds a lapsed entry could not
    verify (`removals_unverified`); the derived shadow's label sets, or a grant one names,
    went unread (`shadows_unread`); a set that carries items was refused without a check
    of every item (`items_unchecked`); or the org holds more removals than
    `label_removals_max` (`summary_unread`). The scope then hides rows its caller reads,
    and the op would decide over such a document as none: a write, `knowledge.delete` or
    `knowledge.bulk_delete` removes it unannounced, past its protection, and a bulk delete
    answers it as missing. Decided on the scope alone, before any row is read, so the
    refusal names nothing of a row and every address answers it alike: 503
    `label_state_unavailable`, `retryable` as raised before the op ran, past
    `label_removals_max` `LabelSetsPastBound`, whose text names the setting that lifts it.
    A shadow read short (`capped`) or a bound on the items the request checks
    (`items_past_bound`) refuses nothing here: the op judges the sets of the rows at its
    addresses by their ids (`judge_addresses`)."""
    refused = namespace_labels.short_scope(scope, _UNCHANGED, by_id=True)
    if refused is not None:
        raise refused


async def write_scope(org: str, namespace: str, uris: Sequence[str] = ()) -> LabelScope:
    """The request's label scope of `namespace`'s target, which a document write or delete
    decides the rows at its addresses `uris` under (`_seen`): refused where it cannot
    tell them apart (`refuse_unjudged`), and judged at those addresses where it reads the
    target's shadow short (`judge_addresses`). Every document write and delete over the
    wire takes it before it reads a row: `knowledge.upsert`, `knowledge.add`,
    `knowledge.bulk_add`, `knowledge.delete`, `knowledge.bulk_delete` and the code
    drafter (`code_drafts`, which names each address as it reaches it)."""
    scope = await label_scope.scope(org, [naming.target_of(namespace)])
    refuse_unjudged(scope)
    return await judge_addresses(org, namespace, uris, scope)


async def judge_addresses(
    org: str, namespace: str, uris: Sequence[str], scope: LabelScope | None = None
) -> LabelScope:
    """`scope`, the request's label scope of `namespace`'s target (read when None), as a
    write or delete decides over the documents at `uris` under it. While it reads the
    target's derived shadow short (`capped`) or past a bound on the items it checks
    (`items_past_bound`), the live heads at `uris` in the shadow are read whatever their
    label (`documents_repo.head_reach`, one decision statement) and their sets judged by
    their ids, with those of the addresses the request judged before
    (`namespace_labels.judged_at`), which makes that scope the request's for the target:
    a head there the caller may read is decided as served, and one it may not as at an
    address that holds nothing, as under a scope that reads the shadow whole. The reads of
    sets by id run as private work, and a head the caller may not read answers as a
    missing one but for what `namespace_labels.citing` names, whose refusal texts name the
    documents at the address: a read by id of its set that fails, or a gate check of a
    namespace its set names, or of whom the caller reads as, that cannot verify, refuses
    `LabelStateUnavailable` (`retryable`); where the caller holds the entries of its set
    and the set carries items, they count toward the bounds past which
    `LabelSetsPastBound` refuses (not `retryable`: the same write is refused again); and
    the build over its set repeats reads, such as the incarnation reads, that a missing
    head leaves unread. From here on, a document at those addresses stored since under
    another set refuses the op (`write_labels.deciding`)."""
    target = naming.target_of(namespace)
    if scope is None:
        scope = await label_scope.scope(org, [target])
    if not uris or naming.is_reserved_name(target):
        return scope
    shadow, before = naming.shadow_of(target), write_labels.judged(target)
    if before is None and shadow not in scope.capped and not scope.items_past_bound:
        return scope
    held = before or write_labels.Judged(frozenset(), ())
    if not (new := sorted(set(uris) - held.uris)):
        return scope
    heads = (*held.heads, *(await documents_repo.head_reach(org, shadow, new)).values())
    scope = await namespace_labels.judged_at(org, target, heads, _UNCHANGED)
    write_labels.deciding(target, write_labels.judgement(held.uris | set(new), heads, scope))
    return scope


@contextmanager
def addresses_in_block() -> Iterator[None]:
    """Inside the block, what a write judges at its addresses (`judge_addresses`) holds
    there alone: the scope that judged them (`namespace_labels.judged_in_block`) and the
    guard over their documents (`write_labels.deciding_in_block`)."""
    with namespace_labels.judged_in_block(), write_labels.deciding_in_block():
        yield


def _row_key_held() -> ValidationError:
    """422 `row_key_held`: the address holds a version of the document that the caller
    does not read and the write may not land on or remove, as for a hidden kept version
    (`labels.refuse_over_other_side`). One answer for every such version, held or kept,
    so it names nothing of which."""
    return ValidationError(write_labels.DOCUMENT_ROW_KEY_HELD_TEXT, reason="row_key_held")


def _covers(held: HeldSet, doc: DocumentRow) -> bool:
    """Whether `held`, the held set of the target of `doc`'s namespace, covers `doc`, by
    its address or its own source tags: the target's holds cover a document under either
    name."""
    return bool(held.covers(source_names_of(doc.tags), doc.source_uri))


async def _other_name_held(body: KnowledgeAddInput, scope: LabelScope | None) -> None:
    """Refuse a labelled write of `body` that would remove a live document under the other
    name of its address that a hold of its target covers (`_covers`): one its caller is
    not served (`KnowledgeUpsertInput._unserved_elsewhere`) 422 `row_key_held`, the answer
    over every version at the address the caller does not read, and one it is served
    (`_replaced`) 423, as `knowledge.delete` refuses the delete of a held document
    (`_refuse_served_held`, through the request's label scope `scope`). `prepare_text`
    runs it once the write is past the steps that answer or refuse it over what it sends
    and the documents its caller is served (`unchanged`, a guarded `conflict`, a draft, an
    original that is no base64, the store's row check, a required suite, the org's
    documents limit) and its chunking, and before it stores the original's bytes or
    embeds: a write those refuse answers as it does with no hold, so learning of a hold
    costs the caller a write that is stored unless storing its original or embedding it
    fails. Decided from the holds the request read before (`_target_holds`), so it sends
    no statement but the 423's own; under the claim the holds read again decide
    (`_head_after_removing_unserved`)."""
    hidden = getattr(body, "_unserved_elsewhere", ())
    served = getattr(body, "_replaced", ())
    if not hidden and not served:
        return
    held = await _target_holds(body.org, naming.target_of(body.namespace))
    if any(_covers(held, doc) for doc in hidden):
        raise _row_key_held()
    await _refuse_served_held(body.org, served, held, scope)


async def _refuse_served_held(
    org: str, docs: Sequence[DocumentRow], held: HeldSet, scope: LabelScope | None
) -> None:
    """Refuse 423 a write that would remove one of `docs`, live documents under the other
    name of its address that its caller is served, when `held`, its target's holds as the
    write read them, covers it: worded as `knowledge.delete` words the delete of a held
    document (`legal_holds.assert_not_held`, which reads the holds and the document's head
    under `scope` again, and for a namespace admin names the holds in `hold_ids`), and 503
    HOLDS_UNREADABLE worded as the write's own hold check. Its reads run only over a
    served document that `held` covers, and a hold released since refuses nothing."""
    for doc in docs:
        if not _covers(held, doc):
            continue
        with _unread_holds_refuse():
            await legal_holds.assert_not_held(
                org,
                doc.namespace,
                [doc.source_uri],
                verb="delete",
                prior_names={doc.source_uri: source_names_of(doc.tags)},
                holds_of=naming.target_of(doc.namespace),
                scope=scope,
            )


# The held sets of the targets of a request's labelled writes, by (org, target).
_TARGET_HOLDS = "knowledge.writes.target_holds"


@contextmanager
def _unread_holds_refuse() -> Iterator[None]:
    """Holds a labelled write cannot read, at its own read of its target's holds or at the
    store's tombstone check of a document it removes, refuse it 503 HOLDS_UNREADABLE,
    worded as the write's own hold check."""
    try:
        yield
    except (HoldsUnreadable, HoldsUnreadableError) as e:
        raise HoldsUnreadableError(unreadable_message("retag")) from e


async def _target_holds(org: str, target: str) -> HeldSet:
    """What `target`'s active holds cover, read once per request (`request_work.memo`).
    Every labelled write reads it before it decides over the documents at its address,
    whatever they are, so what a hold on a document the caller is not served decides is
    decided from this set, after the statements a write at an empty address sends
    (`_labelled`, `_holds_kept`, `_other_name_held`): knowledge.add reads it once its
    label scope is built, knowledge.upsert beside the documents at its address, and
    knowledge.bulk_add before its entries written alone run side by side, so the call
    reads it once, its batch reading the same set when it may decide over a head it is
    not served (`_Bulk.hides_heads`). A write that reaches its commit reads the holds
    again under the claim (`_holds_under_claim`). 503 HOLDS_UNREADABLE, worded as the
    write's own hold check, when the holds cannot be read, more active holds than this
    build takes included: every labelled write answers it then."""
    known: dict[tuple[str, str], HeldSet] = request_work.memo(_TARGET_HOLDS)
    if (org, target) not in known:
        with _unread_holds_refuse():
            known[(org, target)] = await legal_holds.held_set(org, target)
    return known[(org, target)]


async def _holds_under_claim(org: str, target: str) -> HeldSet:
    """What `target`'s active holds cover, read again under the address's claim by every
    write the request's label scope decides that reaches its commit (`commit_text`): one
    statement, whatever the address holds under either name, so a hold placed since
    `_target_holds` read them refuses the write, and the removal of a document the caller
    is not served decides from this set too (`_head_after_removing_unserved`). 503
    HOLDS_UNREADABLE, worded as the write's own hold check, when they cannot be read."""
    with _unread_holds_refuse():
        return await legal_holds.held_set(org, target)


async def _entries_holds_kept(
    org: str,
    namespace: str,
    entries: Sequence[_KnowledgeBulkEntry],
    stored: Mapping[str, DocumentRow | None],
    seen: Mapping[str, DocumentRow],
    *,
    named: int,
) -> None:
    """`_holds_kept` for a bulk write's `entries` over `stored`, the documents at their
    addresses by source_uri, of which `seen` holds the ones the call decides over
    (`_seen_all`), from one read of the holds: the documents the caller is served, the
    refusal counting `named`, every entry of the batch, so its wording depends on no
    entry another check refused, nor on how many are over a document the caller is not
    served. Those are decided per entry from the held set (`_unserved_held`)."""
    writes = {
        e.source_uri: (row, e.tags)
        for e in entries
        if seen.get(e.source_uri) is (row := stored.get(e.source_uri))
    }
    await legal_holds.assert_tags_kept(org, namespace, writes, named=named)


def _unserved_held(
    entries: Sequence[_KnowledgeBulkEntry],
    stored: Mapping[str, DocumentRow | None],
    seen: Mapping[str, DocumentRow],
    held: HeldSet,
) -> dict[str, _KnowledgeBulkEntryOutcome]:
    """The `refused` outcome of each of `entries` over a document at its address in
    `stored` that the caller is not served (absent from `seen`) and that `held`, the
    target's holds, keeps there, by source_uri: a live one, which the entry could not
    remove, or one whose held source tag the entry drops (`_holds_kept`). Each answers
    422 `row_key_held` as a single write over it does (`_labelled`, `_holds_kept`), from
    the held set and the document's own tags, with no read: the other entries' answers
    and the call's statements do not depend on it."""
    out: dict[str, _KnowledgeBulkEntryOutcome] = {}
    for e in entries:
        row = stored.get(e.source_uri)
        if row is None or seen.get(e.source_uri) is row or not _covers(held, row):
            continue
        if _live_id(row) or source_tags(row.tags) - source_tags(e.tags):
            out[e.source_uri] = _refused_as_alone(e.source_uri, _row_key_held())
    return out


def _original_names(
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    carried: DocumentRow | None,
    fresh: _Fresh | None = None,
) -> tuple[str, str]:
    """The media type and file name a version of `body` stores for its original: those of
    the `fresh` original it brings; else the sent ones, each one left empty taken from the
    original it carries from `carried` (`_original_of`), when that one is served. A bulk
    entry sends none."""
    if fresh is not None:
        return fresh.content_type, fresh.filename
    if not isinstance(body, KnowledgeAddInput):
        media, name = "", ""
    else:
        media, name = (body.blob_content_type or "").strip(), body.original_filename or ""
    if carried is None or not documents_repo.serves_original(carried):
        return media, name
    return media or carried.blob_content_type or "", name or carried.original_filename or ""


async def _resolve_blob(
    input: KnowledgeAddInput,
    prior: DocumentRow | None,
    *,
    uploader: str,
    fresh: _Fresh | None = None,
) -> Original:
    """Resolve the blob columns for a knowledge write. A `fresh` original wins: sent
    bytes are stored, and a source worker's verified upload is named with no I/O (the
    prior original stays until the sweep finds no live document naming it, so a write
    that fails after this keeps the old download); otherwise a prior blob carries forward
    so a metadata-only edit doesn't drop the user's download. Only a live, unerased prior
    carries: a deleted one's original is the sweep's and an erased one's is gone
    (carrying it would answer 410 or be residue). `uploader` is the writing user's id
    (`authorship`), recorded with sent bytes. Returns (blob_path, blob_size,
    blob_content_type, original_filename)."""
    blob_path = ""
    blob_size = 0
    blob_content_type, original_filename = _original_names(input, prior, fresh)
    if fresh is not None and not fresh.b64:
        return fresh.sha, fresh.size, blob_content_type, original_filename
    if fresh is not None:
        raw = base64.b64decode(fresh.b64)  # base64, as `_fresh_original` checked
        from server.knowledge.store import blobs

        blob_path = await blobs.put(input.org, input.namespace, raw, uploader=uploader)
        blob_size = len(raw)
    elif prior is not None and documents_repo.serves_original(prior):
        blob_path = prior.blob_path
        blob_size = prior.blob_size or 0
    return blob_path, blob_size, blob_content_type, original_filename


def embedding_texts(chunks: Sequence[Chunk]) -> list[str]:
    """Each chunk's embedding input: its context (stored on its row, the one its window was
    counted with), then its text, which stays unchanged so search snippets read
    naturally."""
    return [embedding_text(c.context, c.text) for c in chunks]


_NO_SHAPE: TextShape = TextShape()


def shape_of(
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    carried: DocumentRow | None,
    turn_map: TurnMap | None = None,
    fresh: _Fresh | None = None,
) -> TextShape:
    """The shape a write of `body` windows by, as `window_settings.stored_shape` reads the
    version it stores: its title and description, the media type and file name it stores
    for its original (`_original_names`, `carried` the row whose original it carries,
    `fresh` the one it brings), else its source_uri for a name, the discussion kind of its
    metadata, and the turns of `turn_map`, the map of its text, which its windows snap
    to."""
    media, name = _original_names(body, carried, fresh)
    return TextShape(
        title=body.title,
        description=body.description,
        mime_type=media,
        name=name or body.source_uri,
        kind=discussion_kind(body.metadata),
        turns=turn_spans(turn_map),
    )


def chunk_text(
    content: str,
    *,
    what: str = "the content",
    marks: hidden_text.HiddenMarks | None = None,
    shape: TextShape = _NO_SHAPE,
    counter: TokenCounter | None = None,
    unfurled: unfurl.Sections | None = None,
) -> list[Chunk]:
    """Chunk a document into the windows of its content class (`content_class`) in the
    tokens of `counter`, the serving embedder by default, with `shape`'s title and
    description in each chunk's context, each passage of `marks` (the text's hidden
    passages) and each quoted section of `unfurled` apart, and the windows snapped to
    whole turns of `shape.turns` (a chat's or a transcript's turn spans). Empty content is
    one empty chunk. Counting is CPU work: an async caller uses `plan_text`.
    More chunks than `knowledge_ingest_max_chunks` refuse the write (422, reason
    `too_large`, the message naming `what`) before anything is embedded or stored, as the
    ingest job refuses them; planning stops at the first chunk past the cap."""
    spec = window_settings.window_spec(content, shape, counter or get_embedder())
    # A held passage may sit inside a section: the chunker cuts at every edge of both.
    apart = sorted(
        {*(marks.ranges() if marks is not None else ()), *(unfurled.ranges() if unfurled else ())}
    )
    cap = settings.knowledge_ingest_max_chunks
    chunks = chunk_document(content, spec=spec, apart=apart, turns=shape.turns, max_chunks=cap)
    if len(chunks) > cap:
        raise ValidationError(
            f"{what} makes more than the {cap} chunks one source may hold "
            "(knowledge_ingest_max_chunks); split it into several sources",
            reason="too_large",
            limit=cap,
        )
    return chunks


async def plan_text(
    content: str,
    *,
    what: str = "the content",
    marks: hidden_text.HiddenMarks | None = None,
    shape: TextShape = _NO_SHAPE,
    counter: TokenCounter | None = None,
    unfurled: unfurl.Sections | None = None,
) -> list[Chunk]:
    """`chunk_text` in a worker thread: counting a large text's tokens must not hold the
    event loop. A caller that embeds the chunks passes its embedder as `counter`, so they
    are counted by the one that embeds them."""
    return await asyncio.to_thread(
        chunk_text,
        content,
        what=what,
        marks=marks,
        shape=shape,
        counter=counter,
        unfurled=unfurled,
    )


def rewrite_plan(
    body: KnowledgeAddInput, head: DocumentRow, turn_map: TurnMap | None, counter: TokenCounter
) -> list[Chunk]:
    """The windows a write of `body`, `head`'s own text sent again (`loom rechunk`), cuts,
    as `prepare_text` plans them: with the media type and file name of `head`'s original,
    the hidden passages and quoted sections the same text keeps (`_marks`,
    `unfurl.carried`), and `turn_map`, the map `discussion_writes.carried_maps` carries. A
    plan equal to the live chunks' embedding inputs means the write would change nothing.
    CPU work, as `chunk_text`."""
    return chunk_text(
        body.content,
        marks=_marks(None, head, body.content),
        shape=shape_of(body, head, turn_map),
        counter=counter,
        unfurled=unfurl.carried(head, body.content),
    )


async def _storable_and_admitted(
    input: KnowledgeUpsertInput | KnowledgeAddInput, author: dict[str, str]
) -> DocumentAdmission:
    """The two checks a single-document write makes before it stores anything: the row
    is one the store can hold (`check_storable`), and no required regression suite
    holds its title and text (`document_gate.require`, 409 `CHECKS_REQUIRED`). Both
    come before the original's bytes, the embedding call and any chunk row. Returns the
    admission the document insert takes."""
    documents_repo.check_storable(
        [{**author, "org": input.org, "namespace": input.namespace, "source_uri": input.source_uri}]
    )
    return await document_gate.require(
        input.org,
        # A write stored in a shadow is held by its target's suites.
        naming.target_of(input.namespace),
        input.source_uri,
        _content_sha256(f"{input.title}\n{input.content}"),
    )


async def _prior_counts(
    input: KnowledgeUpsertInput,
    p: PreparedText | write_outcome.Settled,
    duplicate_hints: bool,
    scope: LabelScope | None = None,
) -> tuple[str, int]:
    """What the answer of an upsert reports of what it found stored: the live document of
    the same text under another address (`_duplicate_of`, '' without `duplicate_hints`),
    and the live chunks it supersedes. The chunks of a document at the address the
    request's label `scope` does not admit (`_seen`) are no answer of it. A draft, which
    publishes nothing, and a write settled before its store report neither."""
    if not isinstance(p, PreparedText) or p.text is None:
        return "", 0
    duplicate_of_uri = await _duplicate_of(input) if duplicate_hints else ""
    # Read whatever the address holds, so a hidden document there sends no other statement.
    superseded = await knowledge_repo.count_active_for_doc(
        input.org, input.namespace, input.source_uri
    )
    if p.prior is not None and (p.moved_away or await _seen(p.prior, scope) is None):
        return duplicate_of_uri, 0
    return duplicate_of_uri, superseded


async def _duplicate_of(input: KnowledgeUpsertInput) -> str:
    """The live document under another `source_uri` with this title and content, or ''."""
    found = await knowledge_repo.find_doc_by_content_sha256(
        input.org,
        input.namespace,
        _content_sha256(f"{input.title}\n{input.content}"),
        excluding_source_uri=input.source_uri,
    )
    return str(found["source_uri"]) if found else ""


def _marks(
    hidden: hidden_text.HiddenMarks | None,
    head: DocumentRow | None,
    content: str,
    screened: screening.Screened | None = None,
) -> hidden_text.HiddenMarks | None:
    """The hidden passages a write of `content` over `head` stores: those its extraction
    marked (`hidden`, the source sync's), else the head's when the text is the same, so
    a reindex, a rechunk or a sync that sends the text again keeps them hidden; with the
    screen's (`screened`: comments, hidden elements, held placeholders) in place of the
    ones the screen made before."""
    base = hidden if hidden is not None else hidden_text.carried(head, content)
    return screening.combined(base, screened.spans, content) if screened is not None else base


async def _keyed(
    org: str,
    namespace: str,
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    plan: _Plan,
    chunks: list[Chunk],
    marks: hidden_text.HiddenMarks | None,
) -> key_outputs.Keyed:
    """The chunks of a write of `body` with its source profile's key outputs, read from its
    text without the passages of `marks` a read leaves out, a hidden slide or sheet among
    them kept in the text and giving no key (`key_outputs.keyed`): before the claim,
    since they come from the text, its passages and the profile alone. Keyed as the
    author the stored row keeps (`plan.author`), whom the item's derive reads, so
    another writer's rewrite of a synced item's unchanged text, such as a rechunk, keys
    it as the sync's write does."""
    profile = await key_outputs.key_profile(
        org, namespace, actor=plan.author["actor"], source_uri=body.source_uri, tags=body.tags
    )
    return await key_outputs.keyed(
        profile,
        tags=body.tags,
        title=body.title,
        content=body.content,
        metadata=body.metadata,
        chunks=chunks,
        spans=marks.spans if marks is not None else (),
    )


def _keyed_alike(first: _Plan, again: _Plan) -> bool:
    """Whether a write planned `again` under its source's claim, over a head that moved
    since its `first` plan, still keys its chunks as they were keyed before the claim:
    key outputs key only a row that keeps the sync as its author
    (`key_outputs.keys_author`)."""
    keys_author = key_outputs.keys_author
    return keys_author(first.author["actor"]) == keys_author(again.author["actor"])


def on_screened_text(
    sections: unfurl.Sections | None, screened: screening.Screened | None
) -> unfurl.Sections | None:
    """Quoted sections cut over the text a write received, on the text the screen left
    (`screened`): each edge moved through the screen's edits, so a masked value inside a
    section leaves its range over the right characters."""
    if sections is None or screened is None:
        return sections
    edits = screened.edits
    return sections.remapped(lambda pos, side: edits.position(pos, side=side), screened.content)


def _unfurl_json(sections: unfurl.Sections | None, doc_row: DocumentInsertRow) -> str:
    """The `unfurl_json` of `doc_row`: its sections bound to the row's own hash."""
    return sections.json(row_sha256=str(doc_row["content_sha256"])) if sections else ""


def _chunk_sections(
    sections: unfurl.Sections | None, chunks: Sequence[Chunk]
) -> list[unfurl.UnfurlMark | None] | None:
    """Each chunk's quoted section, None outside every section."""
    return unfurl.marks_for(sections, [(c.char_start, c.char_start + len(c.text)) for c in chunks])


def _held_chunks(chunk_marks: Sequence[hidden_text.ChunkMark] | None) -> frozenset[int]:
    """The indexes of the chunks that hold a held value's placeholder: never embedded."""
    return frozenset(i for i, m in enumerate(chunk_marks or ()) if m.reason == hidden_text.HELD)


async def screened_body[B: (KnowledgeAddInput, KnowledgeUpsertInput)](
    body: B,
    policy: screening.ScreenPolicy | None = None,
    *,
    own: screening.Screened | None = None,
    scope: LabelScope | None = None,
) -> tuple[B, screening.Screened]:
    """`body` with its text, title and description as the screen stores them
    (`screening.screen_text`, under `policy`, else the deployment default). A body whose
    text was masked, held or lost a link's signature sends no original: its bytes still
    hold what the text no longer does. `own`: for a body that quotes pages after an
    item's text, the screen of that text alone, which alone decides whether the original
    is sent (`screening.quoted`). `scope`: the label scope the write decides over the
    document at the address with (`_seen`), under which the screen reads the decisions on
    its held values; None for a write that decides over it as read. SecretRefusedError
    (422) when the policy refuses."""
    s = await screening.screen_text(
        org=body.org,
        namespace=body.namespace,
        source_uri=body.source_uri,
        content=body.content,
        title=body.title,
        description=body.description,
        policy=policy,
        scope=scope,
    )
    if own is not None:
        s = screening.quoted(s, own)
    return as_screened(body, s), s


def as_screened[B: (KnowledgeAddInput, KnowledgeUpsertInput)](body: B, s: screening.Screened) -> B:
    """`body` with its text, title and description as `s`, their screen, stores them, and
    no original when `s` drops it (`screened_body`)."""
    update: dict[str, Any] = {"content": s.content, "title": s.title, "description": s.description}
    if s.drop_original:
        update |= {"original_bytes_b64": None, "original_filename": "", "blob_content_type": ""}
    return body.model_copy(update=update)


async def _held_rows(
    s: screening.Screened | None,
    *,
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    chunks: Sequence[Chunk],
    author: Mapping[str, str],
    actor: str,
    at: datetime,
    doc_row: Mapping[str, Any],
    scope: LabelScope | None,
    carried: bool = True,
) -> list[dict[str, Any]]:
    """The held rows a write's text describes (`screening.held_rows`, which places the
    rows of earlier writes again only when `carried`), placed in its windows, with the
    label of `doc_row`, the row it stores, carrying the rows `scope`, the label scope it
    decides over the document at the address with, reads. Inserted before the document
    row lands."""
    return await screening.held_rows(
        s,
        org=org,
        namespace=namespace,
        source_uri=source_uri,
        revision=revision,
        chunk_of=held_items.chunk_in(chunks),
        author=author,
        actor=actor,
        at=at,
        label=held_items.label_of(doc_row),
        scope=scope,
        carried=carried,
    )


async def _text_held(
    p: PreparedText,
    plan: _Plan,
    chunks: Sequence[Chunk],
    doc_row: Mapping[str, Any],
    *,
    carried: bool,
) -> screening.HeldWrite:
    """The held rows of `doc_row`, the version a text write stores at `plan`'s revision
    over `chunks` (`_held_rows`), read under the label scope the write decides over the
    address with (`p.scope`), an earlier write's rows placed again only when `carried`;
    put in before the document row (`commit_text`)."""
    return await screening.held_write(
        await _held_rows(
            p.screened,
            org=p.body.org,
            namespace=p.body.namespace,
            source_uri=p.body.source_uri,
            revision=plan.revision,
            chunks=chunks,
            author=plan.author,
            actor=p.stamp["actor"],
            at=p.now,
            doc_row=doc_row,
            scope=p.scope,
            carried=carried,
        )
    )


def _chunk_marks(
    marks: hidden_text.HiddenMarks | None, chunks: list[Chunk], prior: DocumentRow | None
) -> list[hidden_text.ChunkMark] | None:
    """Each chunk's mark by its overlap with `marks`' passages and the passages a person
    shows on `prior`, whose choice the new row keeps (`STICKY_COLUMNS`): a chunk cut
    without a passage the head now holds is left out of default reads, never served."""
    if marks is None:
        return None
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    return hidden_text.chunk_marks(ranges, marks.spans, prior.hidden_visible if prior else ())


@dataclass(frozen=True)
class _Plan:
    """What a write of new text stores over one head: the revision it numbers, the
    author its rows record, the text's author kind ('' unknown) and the writer's evidence
    class. `refine`: whether a chat's or meeting's turns state each chunk's kind and the
    row's (`_version_rows`); false while the write decides no kind (before every live
    process stores them, over a head that holds none), so the row and every chunk store
    `author_kind`. `written_at`: the head's `ingested_at`, when the write leaves the live
    head's text and file as they were (`_keeps_author`): its rows keep the time of the
    text beside its author. None for every other write, whose rows take its own time."""

    revision: int
    author: dict[str, str]
    author_kind: str = ""
    refine: bool = False
    evidence_class: str = ""
    written_at: datetime | None = None


def _plan(
    head: DocumentRow | None,
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    stamp: dict[str, str],
    fresh: _Fresh | None = None,
    kind: str | None = None,
    *,
    keep_kind: bool = False,
    past: DocumentRow | None = None,
) -> _Plan:
    """The plan of writing `body` over `head` as `stamp` (the writer's authorship), once
    the source's locks let it (`_require_source_tags_kept`, `_require_source_metadata_kept`
    and `require_live_card_writer` raise). `kind`: the writer's author kind
    (`writer_author_kind`), which text the body declares machine-written replaces, and the
    body's evidence class with it ('' when it sends none). A write that keeps a live head's
    text keeps its kind, and its evidence class unless the body sends one; with `keep_kind`
    (an internal rewrite of the head) it keeps both whatever the text and the body. None,
    before every live process stores them: new text stores neither, and a write that keeps
    the head's text keeps both. The time of the head's text (`written_at`) is kept only
    with that text and its file (`_keeps_author`), whatever `keep_kind`. The author
    columns are the head's with that text and file, else the stamp's (`_author_for`), and
    the class the rows store is `_stored_class`'s, with `keep_kind` as its `rewrite`.
    A write that leaves a live source's schema card exactly as
    it is passes the card's lock: a rechunk sends its stored fields again, and its rows keep
    the cards writer as their author. One that sends `derived_from` or `replaces` does not,
    since their links apply to the card, nor one that sends a `change_note`, which its
    revision would store and serve as the cards writer's, nor one that declares the
    card's text copied, which would store that class on it. Pure: made on the read before
    the claim, and again on a head that moved since, under the claim. `past`: the head
    the revision is numbered past when it is not `head`, a document the write decides
    over as none (`_seen`)."""
    author = {
        **_author_for(head, body.content, stamp, _sha_of(fresh)),
        "source_class": _stored_class(head, body, stamp, fresh, rewrite=keep_kind),
    }
    _require_source_tags_kept(head, stamp["actor"], author["actor"], body.tags)
    _require_source_metadata_kept(head, stamp["actor"], author["actor"], body.metadata)
    if body.source_uri.startswith(LIVE_CARD_ROOT) and (
        body.derived_from is not None
        or body.replaces is not None
        or bool(body.change_note)
        or not write_outcome.is_unchanged(
            head, _proposed(body, fresh, kind=kind, source_class=author["source_class"])
        )
    ):
        require_live_card_writer(body.source_uri, stamp["actor"])
    revision = next_revision(past or head)
    live = head if head is not None and head.superseded_at is None else None
    keeps_text = _keeps_author(live, body.content, _sha_of(fresh))
    if live is None or not (keep_kind or keeps_text):
        if kind is None:
            return _Plan(revision, author)
        return _Plan(
            revision,
            author,
            author_kind=provenance.declared_kind(body.author_kind, kind),
            refine=True,
            evidence_class=body.evidence_class or "",
        )
    # The time of the text the write keeps; an internal rewrite to other text takes its own.
    written_at = live.ingested_at if keeps_text else None
    if kind is None:
        # A kind stored past the gate is carried, its turns stating each chunk's again;
        # a head stored before it holds '' and keeps it.
        return _Plan(
            revision,
            author,
            author_kind=live.author_kind,
            refine=bool(live.author_kind),
            evidence_class=live.evidence_class,
            written_at=written_at,
        )
    sent = None if keep_kind else body.evidence_class
    return _Plan(
        revision,
        author,
        author_kind=live.author_kind,
        refine=True,
        evidence_class=live.evidence_class if sent is None else sent,
        written_at=written_at,
    )


async def _seen(head: DocumentRow | None, scope: LabelScope | None) -> DocumentRow | None:
    """`head`, a document at a write's address under the name the write lands in, as the
    write decides over it: None for one, live or deleted, that the request is not served
    under `scope`, its label scope of the target, as the address's pair serves it
    (`write_labels.served_by`): another label's document in a shared derived shadow, or a
    person's kept version the request is not served. The write then settles, is judged,
    inherits and answers as over no document. `head` itself without a scope."""
    if head is None or scope is None:
        return head
    return (await write_labels.served_by(head.org, {0: [head]}, scope, documents=True))[0]


async def _seen_all(
    org: str, heads: Mapping[str, DocumentRow | None], scope: LabelScope | None
) -> dict[str, DocumentRow]:
    """`_seen` of each of `heads`, a bulk write's documents by address under the name it
    lands in, from one split of them all (`write_labels.served_by`): an address whose
    document the request is not served, or that holds none, is absent. Every one of
    `heads` without a scope."""
    rows = {uri: [head] for uri, head in heads.items() if head is not None}
    if scope is None or not rows:
        return {uri: head for uri, (head,) in rows.items()}
    served = await write_labels.served_by(org, rows, scope, documents=True)
    return {uri: head for uri, head in served.items() if head is not None}


async def _moved_away(
    org: str,
    namespace: str,
    uri: str,
    seen: DocumentRow | None,
    scope: LabelScope | None,
    *,
    own_write: bool = False,
) -> bool:
    """Whether `seen`, the row at `uri` under `namespace` a write or delete decides over
    (`_seen`), is a tombstone the request reads as none: one a labelled write left under
    the namespace when it stored the document in the derived shadow, which the live row in
    the shadow outranks for a request that does not read its set (`documents.moved_away`).
    The address is judged wherever the request is served no live document there, `seen`
    None included; nothing is read where `seen` is live."""
    if seen is not None and seen.superseded_at is None:
        return False
    moved = await documents_repo.moved_away(org, namespace, [uri], scope, own_write=own_write)
    return seen is not None and uri in moved


class DecidedHead(NamedTuple):
    """The row a write or delete decides over at its address (`decided_head`): `seen`, None
    for none, and `moved_away`, whether the row read there was a tombstone the request
    reads as none (`_moved_away`)."""

    seen: DocumentRow | None
    moved_away: bool = False


async def decided_head(
    org: str,
    namespace: str,
    uri: str,
    head: DocumentRow | None,
    scope: LabelScope | None,
    *,
    own_write: bool = False,
) -> DecidedHead:
    """`head`, the row read at `uri` under `namespace`, as a write or delete there decides
    over it: `_seen` under `scope`, then none where that row is a tombstone a labelled
    write left when it moved the document into the derived shadow, whose moved row the
    request does not read (`_moved_away`). The address's rows are read for the second
    wherever the request is served no live document there, so an address that never held
    a document sends the same statements as one that holds such a tombstone. Public for a
    writer that judges the address before it writes as its write will (`code_drafts`)."""
    seen = await _seen(head, scope)
    if await _moved_away(org, namespace, uri, seen, scope, own_write=own_write):
        return DecidedHead(None, moved_away=True)
    return DecidedHead(seen)


def _class_of(stamp: dict[str, str], body: KnowledgeAddInput | _KnowledgeBulkEntry) -> str:
    """`derived` for text built from the documents it names, unless the writer declared
    another downgrade; the writer's class otherwise ([] names none)."""
    declared = stamp["source_class"]
    return "derived" if body.derived_from and declared == "asserted" else declared


def _proposed(
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    fresh: _Fresh | None = None,
    *,
    kind: str | None,
    source_class: str,
) -> write_outcome.Proposed:
    """What writing `body` would store, as `write_outcome.is_unchanged` compares it with
    the live document: `source_class`, the class of its rows over that document
    (`_stored_class`); the body's evidence class, which a write keeps the head's in
    place of when the body sends none or while `kind` (`writer_author_kind`) is None
    (`_plan`); the `fresh` original it brings; a bulk entry carries no original."""
    evidence_class = None if kind is None else body.evidence_class
    if isinstance(body, _KnowledgeBulkEntry):
        return write_outcome.Proposed(
            title=body.title,
            content=body.content,
            description=body.description,
            tags=tuple(body.tags),
            metadata=body.metadata,
            source_class=source_class,
            evidence_class=evidence_class,
        )
    return write_outcome.Proposed(
        title=body.title,
        content=body.content,
        description=body.description,
        tags=tuple(body.tags),
        metadata=body.metadata,
        source_class=source_class,
        evidence_class=evidence_class,
        sends_original=fresh is not None,
        original_sha256=_sha_of(fresh),
        blob_content_type=body.blob_content_type.strip() if fresh is None else fresh.content_type,
        original_filename=body.original_filename if fresh is None else fresh.filename,
    )


def settle_text(
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    head: DocumentRow | None,
    stamp: dict[str, str],
    fresh: _Fresh | None = None,
    *,
    kind: str | None,
) -> write_outcome.Settled | None:
    """`write_outcome.settle` for writing `body` over `head` as `stamp`, a writer of author
    kind `kind` (`writer_author_kind`, as `_plan` takes it): `unchanged` only for a guarded
    write or one that sends `derived_from` or `replaces` (its list still applies), since an
    unguarded one that sends the text the document holds means to store it again (a
    reindex, a rechunk): a window whose embedding input is unchanged keeps its stored
    vector, so only a new embedding model embeds it again. A write that decides is
    compared under the class it would store (`_stored_class`); an internal rewrite sends
    no field that decides."""
    # `replaces: []` counts: it ends the links the document's field declares.
    sends_link_fields = body.derived_from is not None or body.replaces is not None
    decides = body.expected_revision is not None or sends_link_fields
    stored = _stored_class(head, body, stamp, fresh)
    proposed = _proposed(body, fresh, kind=kind, source_class=stored)
    unchanged = decides and write_outcome.is_unchanged(head, proposed)
    return write_outcome.settle(
        body.expected_revision, write_outcome.live_of(head), unchanged=unchanged
    )


async def _settled_after_head_moved(
    org: str, namespace: str, source_uri: str, *, scope: LabelScope | None
) -> write_outcome.Settled:
    """The conflict of a guarded write a Postgres commit refused (`HeadMoved`). A head
    moves under a claim holder through a writer that takes no claim, an older build's
    during a rolling upgrade; the commit also refuses a write over a head ClickHouse does
    not hold at its version, which the full read left out. It names the head read now,
    sequentially consistent, as the write's request `scope` sees it (`_seen`)."""
    # not served: a write's prior row; the write serves no text
    with own_write_reads():
        head = await documents_repo.get_one(org, namespace, source_uri, include_superseded=True)
    live = write_outcome.live_of(await _seen(head, scope))
    return write_outcome.Settled("conflict", live, live.current())


@dataclass(frozen=True)
class _Embedded:
    """A text's chunks and their vectors, and the `keys` digest of the source profile
    whose key outputs keyed the chunks (`key_outputs.Keyed.digest`; '' for chunks none
    keyed)."""

    chunks: list[Chunk]
    vectors: list[list[float]]
    keys_digest: str = ""


async def _embedded(
    embedder: Embedder,
    chunks: list[Chunk],
    *,
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    copies_of: Sequence[str],
    path: ReusePath,
    reuse: bool = True,
    held: frozenset[int] = frozenset(),
) -> _Embedded:
    """A document's chunks and their vectors, in one upstream call for the windows whose
    stored vector is not reused (`vector_reuse.embed_reusing`, which reads `source_uris`
    and, in a mirror, the other sources' copies of `copies_of` first). Each window fits
    the embedder's limit by its own count, so none is cut; one past it is refused (422).
    The chunks of `held` (indexes) hold a held value's placeholder: none is embedded, and
    each takes an empty vector. A chunk's keys are not embedded, so a change of keys
    alone reuses every stored vector."""
    sent = [c for i, c in enumerate(chunks) if i not in held]
    with traced("embed.chunks", model=embedder.model_name, chunk_count=len(sent)):
        got = await vector_reuse.embed_reusing(
            org,
            namespace,
            embedder,
            embedding_texts(sent),
            source_uris=source_uris,
            copies_of=copies_of,
            path=path,
            reuse=reuse,
        )
    return _Embedded(chunks, with_held(got.vectors, len(chunks), held))


def with_held(
    vectors: Sequence[list[float]], count: int, held: frozenset[int] | set[int]
) -> list[list[float]]:
    """The vectors of the chunks not `held`, in order, with an empty one at each held
    index, `count` in all."""
    if not held:
        return list(vectors)
    got = iter(vectors)
    return [[] if i in held else next(got) for i in range(count)]


def _version_rows(
    org: str,
    namespace: str,
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    text: _Embedded,
    *,
    prior: DocumentRow | None,
    plan: _Plan,
    version: int,
    original: Original,
    embedder: Embedder,
    now: datetime,
    access_json: str = "",
    marks: hidden_text.HiddenMarks | None = None,
    published_by: str = "",
    sticky: Mapping[str, Any] | None = None,
    tag_runs: int = 0,
    turn_map: TurnMap | None = None,
    unfurled: unfurl.Sections | None = None,
) -> tuple[DocumentInsertRow, list[ChunkInsertRow]]:
    """One document version's row over `prior` (None for a new address) and its chunk
    rows, which all record the version, the plan's revision and its author, and the
    text's hidden passages (`marks`); the row keeps the write's change note and the
    person who published it from a draft, and the text's quoted sections (`unfurled`),
    whose chunks are external text. `sticky`: the sticky columns the row stores
    in place of `prior`'s (`_moved_settings`). `tag_runs`: the tag-character runs the
    screen removed, which each chunk counts among its document's hidden spans. The
    plan's author kind is the row's and every chunk's, except where the plan refines it
    and `turn_map` (the text's turns) states its own: then each chunk takes its turns'
    kind and the row the kind they share (`provenance.chunk_author_kinds`,
    `turns_author_kind`). The row and every chunk store the time of the text as
    `ingested_at`: the plan's `written_at` for a write that keeps the head's text, else
    `now`, as for a draft's publish (`published_by`), whose row names its publisher at
    that time. `now` is when the rows are stored: each chunk's `created_at`. A labelled
    write's label (`KnowledgeUpsertInput._label_columns`) is the row's in place of
    `prior`'s, and the chunks take it from the row; a draft's publish (`published_by`)
    stores the label its author's write computed as that write over `prior` would
    (`drafts.publish_label`)."""
    label = getattr(body, "_label_columns", {})
    metadata = json.dumps(body.metadata, sort_keys=True)
    # A publisher's name is dated by the row's `ingested_at`: a publish takes its own time.
    written_at = now if published_by or plan.written_at is None else plan.written_at
    kind, kinds = plan.author_kind, None
    if plan.refine and turn_map is not None:
        kind = provenance.turns_author_kind(turn_map) or kind
        ranges = [(c.char_start, c.char_start + len(c.text)) for c in text.chunks]
        kinds = provenance.chunk_author_kinds(ranges, turn_map, kind)
    blob_path, blob_size, blob_content_type, original_filename = original
    # The builder sets every loom.documents column, content_sha256 included so
    # cross-URI dedup can match.
    doc_row = documents_repo.build_document_row(
        **plan.author,
        prior=prior,
        org=org,
        namespace=namespace,
        source_uri=body.source_uri,
        doc_id=str(uuid.uuid4()),
        title=body.title,
        description=body.description,
        content=body.content,
        tags=body.tags,
        metadata=metadata,
        version=version,
        ingested_at=written_at,
        blob_path=blob_path,
        blob_size=blob_size,
        blob_content_type=blob_content_type,
        original_filename=original_filename,
        revision=plan.revision,
        access_json=access_json,
        hidden_checked=int(marks.checked) if marks is not None else 0,
        hidden_json=marks.json() if marks is not None else "",
        change_note=body.change_note,
        published_by=published_by,
        author_kind=kind,
        evidence_class=plan.evidence_class,
        **(sticky or {}),
        **(publish_label(label, prior) if published_by else label),
    )
    doc_row["unfurl_json"] = _unfurl_json(unfurled, doc_row)
    chunk_rows = knowledge_repo.build_chunk_rows(
        org=org,
        namespace=namespace,
        source_uri=body.source_uri,
        title=body.title,
        chunks=text.chunks,
        contexts=[c.context for c in text.chunks],
        embeddings=text.vectors,
        tags=body.tags,
        metadata=metadata,
        doc_version=version,
        revision=plan.revision,
        doc_format="",
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        now=now,
        written_at=written_at,
        author=plan.author,
        hidden=_chunk_marks(marks, text.chunks, prior),
        hidden_spans=_hidden_count(marks, prior) + tag_runs,
        author_kinds=kinds or [kind] * len(text.chunks),
        head=doc_row,
        unfurl=_chunk_sections(unfurled, text.chunks),
    )
    return doc_row, chunk_rows


def _hidden_count(marks: hidden_text.HiddenMarks | None, prior: DocumentRow | None) -> int:
    """The passages of `marks` default reads leave out of the text over `prior`."""
    visible = prior.hidden_visible if prior is not None else ()
    return sum(hidden_text.excluded(sp, visible) for sp in marks.spans) if marks else 0


@dataclass(frozen=True)
class DraftPublish:
    """A person's publish of an agent's draft: who publishes it, the draft and the version
    of it the write holds, the client it was decided through, what the draft's dry run
    anchored each code namespace at and closed, and what its author's write decided about
    the address (`DraftRow.unserved_version`, `DraftRow.beside_version`), which the publish
    decides over in the place of a label scope (`_publish_under_claim`)."""

    published_by: str
    draft_id: str
    draft_version: int
    channel: str
    anchor_at: Mapping[str, str]
    draft_clears: frozenset[tuple[str, str]]
    unserved_version: int
    beside_version: int


def _publish_over_none(publish: DraftPublish | None, row: DocumentRow | None) -> bool:
    """Whether a draft's publish decides over `row`, the address's row under the name it
    lands in, as over none: its author's write left a deleted row there over a row its
    author was not served (`unserved_version`), and `row` is deleted and no newer than
    that one: that row, or an older version an erasure of a later writer left as the
    newest. A live row there outdates the draft (`drafts.effective_state`), and a row
    newer than the recorded one, a tombstone written since the draft, is decided over as
    stored."""
    return (
        publish is not None
        and publish.unserved_version > 0
        and row is not None
        and not _live_id(row)
        and row.version <= publish.unserved_version
    )


def built_on(publish: DraftPublish, row: DocumentRow | None) -> DocumentRow | None:
    """The row a draft's `publish` builds on as stored, of `row`, the address's row under
    the name it lands in: `row`, or None when it decides over it as over none
    (`_publish_over_none`)."""
    return None if _publish_over_none(publish, row) else row


@dataclass(frozen=True)
class PreparedText:
    """A text write as `prepare_text` leaves it for `commit_text`: everything it computes
    before its source's claim. A write judged a draft there is neither admitted nor
    embedded (`admission` and `text` None): a draft stores the text and the links the
    write sent, nothing embedded."""

    route: TextRoute
    # The route the review judges the write as (`document_rules.judge`): `route`, or the
    # internal route of an in-process writer.
    review_route: str
    body: KnowledgeAddInput
    # The writer's authorship (`authorship`).
    stamp: dict[str, str]
    # The source's newest row read before the claim, a deleted one included.
    prior: DocumentRow | None
    plan: _Plan
    # The original the write brings (`_fresh_original`); None for none.
    fresh: _Fresh | None
    admission: DocumentAdmission | None
    original: Original
    text: _Embedded | None
    embedder: Embedder
    access_json: str
    now: datetime
    # The hidden passages the caller's extraction marked in the text; None for a write
    # that keeps the head's when the text is the same (`_marks`).
    hidden: hidden_text.HiddenMarks | None = None
    # The write's resolved `derived_from` and `replaces` (`link_targets.resolve`); None:
    # neither sent.
    links: LinkPlan | None = None
    # A person's publish of an agent's draft; None for any other write.
    publish: DraftPublish | None = None
    # False for a speaker erasure's rewrite: the head's original bytes, which hold the
    # removed turns, do not carry to the new version.
    carry_original: bool = True
    # The turn map the windows snap to: the caller's, or the prior's carried over its own
    # text (`discussion_writes.carried_map`); None for none.
    turn_map: TurnMap | None = None
    # What the screen made of the write's text (`screened_body`); None for a write that
    # is not screened here.
    screened: screening.Screened | None = None
    # The writer's author kind (`writer_author_kind`), None writing none, and whether
    # the write keeps the head's (an internal rewrite): `_plan` over a head that moved.
    writer_kind: str | None = None
    keep_kind: bool = False
    # The request's label scope of the target (`knowledge.upsert`): a document at the
    # address it does not admit is written over as none (`_seen`). None decides over the
    # head as read.
    scope: LabelScope | None = None
    # Whether `prior` is a tombstone a labelled write left, which the request reads as none
    # by the address's rows under both names (`_moved_away`): written over as none too.
    moved_away: bool = False
    # The quoted sections of the text, on the stored text: the caller's, or the prior's
    # as the text leaves them (`unfurl.carried`); None for none.
    unfurled: unfurl.Sections | None = None


@dataclass(frozen=True)
class CommitResult:
    """What `commit_text` stored: the revision, the version and the `doc_id` of the
    document's new row, the content hash of each of its chunks, what its anchoring
    answers, and whether the claim's read found a live document under the other name of
    the address that the request is served (`other_name_served`), which the write retires
    once published (`_write_labelled`)."""

    revision: int
    version: int
    doc_id: str
    chunk_hashes: list[str]
    anchors: AnchorOutcome
    other_name_served: bool = False


async def chunk_embedder() -> Embedder:
    """The served embedder, once the coded `chunks` column takes its width
    (`codes_state.refuse_width`, 503 otherwise); a write that screens its own text asks
    before that screen and its links."""
    embedder = get_embedder()
    await codes_state.refuse_width("chunks", embedder.dim)
    return embedder


async def prepare_text(
    body: KnowledgeAddInput,
    *,
    embedder: Embedder,
    route: TextRoute,
    stamp: dict[str, str],
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    permissions: access_list.AccessList = access_list.UNREAD,
    review_route: str = "",
    hidden: hidden_text.HiddenMarks | None = None,
    links: LinkPlan | None = None,
    publish: DraftPublish | None = None,
    carry_original: bool = True,
    turn_map: TurnMap | None = None,
    embed_path: ReusePath = "upsert",
    reuse_vectors: bool = True,
    screened: screening.Screened | None = None,
    keep_kind: bool = False,
    writer_kind: str | None,
    scope: LabelScope | None = None,
    stored_original: Original | None = None,
    unfurled: unfurl.Sections | None | unfurl.Carry = unfurl.CARRY,
) -> PreparedText | write_outcome.Settled:
    """What a text write does before its source's claim, and takes none for: it reads the
    source (the read under the claim decides; this one refuses early), refuses an original
    that is no base64 (`_fresh_original`), judges the write and the documents its
    `replaces` names (`_verdict`, as `review_route` or `route`: 423 for new text on a
    repository's document; a draft's publish by a person, `publish`, is not judged),
    plans it over the source (the source's locks refuse here): refusals that hold
    whatever revision the write names come first; then it answers a guarded
    write the document already holds or whose `expected_revision` is not live
    (`write_outcome.Settled`, nothing embedded), refuses a write over a head ClickHouse
    does not hold, which a guarded one answers as a `conflict` (`_settle_left_out`),
    refuses a row the store cannot hold, text a required regression suite holds (409
    `CHECKS_REQUIRED`) and a source past the org's documents limit, chunks the text, its
    windows snapped to the turns of `turn_map`, or of the prior's map when the write
    stores the prior's own turn-mapped text again, refuses a labelled write that would
    remove a held document under the other name of its address (`_other_name_held`),
    then stores the original's new bytes (inside `commit_guard`) and embeds the chunks, as
    the write path `embed_path` and reusing stored vectors unless `reuse_vectors` is false
    (`vector_reuse.embed_reusing`). A write judged a draft is checked as storable and goes
    no further. A refusal stores nothing. `embedder`: the one `chunk_embedder` checked.
    `screened`: what the screen made of `body`, whose text it is (`screened_body`): its
    hidden spans join the marks, and a chunk that holds a held value's placeholder is not
    embedded. `writer_kind`: the author kind of the writer `stamp` names
    (`writer_author_kind`, which the caller reads once for the write), and `keep_kind`
    keeps the head's (`_plan`). `scope`: the request's label scope of the target, which
    decides over a document it does not admit as over none (`_seen`): only the revision
    number and a legal hold on its source tags read that document.
    `stored_original`: the original a source worker uploaded under its turn's claim and
    the put verified (sha, size, media type, name), already in the write's namespace,
    stored as the version's with no I/O; refused beside `original_bytes_b64`
    (ValueError), and dropped when the screen drops the original, whose bytes still hold
    what the text no longer does.
    `unfurled`: the quoted sections of `body`'s text, on it, None for none; left out, the
    prior's as the text leaves them (`unfurl.carried`)."""
    # not served: a write's prior row; the write serves no text
    # The head's version first: read after the document, a head another write committed
    # since would look like one that read left out (`_heads_left_out`).
    committed = await documents_repo.head_versions(body.org, body.namespace, [body.source_uri])
    # Read even when nothing is live: a deleted document's revision still counts. A
    # guarded write may answer from this read, so it reads every write that landed.
    with own_write_reads() if body.expected_revision is not None else nullcontext():
        read = await documents_repo.get_one(
            body.org, body.namespace, body.source_uri, include_superseded=True
        )
    over_none = _publish_over_none(publish, read)
    decided = (
        DecidedHead(None)
        if over_none
        else await decided_head(body.org, body.namespace, body.source_uri, read, scope)
    )
    prior, moved_away = decided
    review_route = review_route or route
    dropped = screened is not None and screened.drop_original
    fresh = _fresh_original(body, None if dropped else stored_original)
    verdict = await _verdict(review_route, body, stamp, prior, publish, links, fresh)
    plan = _plan(prior, body, stamp, fresh, writer_kind, keep_kind=keep_kind, past=read)
    # Before the claim, so a refused write spends no embedding; again under it. A hold
    # covers the document as stored, whoever the caller reads. A draft's publish reads the
    # target's holds whatever the address holds, as a labelled write does (`_labelled`).
    target = naming.target_of(body.namespace)
    held = None if publish is None else await _target_holds(body.org, target)
    await _holds_kept(body, read, prior, held=held)
    if settled := settle_text(body, prior, stamp, fresh, kind=writer_kind):
        return settled
    if verdict == "draft":
        return _prepared_draft(
            body,
            route,
            review_route,
            stamp,
            read,
            plan,
            embedder,
            links,
            screened,
            scope,
            moved_away=moved_away,
        )
    if left_out := await _settle_left_out(body, committed, read, prior):
        return left_out
    # Refused or held before anything is written, the original's bytes included.
    admission = await _storable_and_admitted(body, plan.author)
    await org_quota.refuse(body.org, org_quota.DOCUMENTS, documents_repo.new_source(prior))
    carried = _original_of(prior, plan.author) if carry_original else None
    if turn_map is None:  # the prior's own text again keeps its turns, and so its windows
        turn_map = await discussion_writes.carried_map(prior, body.content, body.metadata)
    marks = _marks(hidden, prior, body.content, screened)
    if unfurled is unfurl.CARRY:  # the prior's sections that this text left as they were
        unfurled = unfurl.carried(prior, body.content)
    with traced("chunk.text", content_len=len(body.content)):
        chunks = await plan_text(
            body.content,
            marks=marks,
            shape=shape_of(body, carried, turn_map, fresh),
            counter=embedder,
            unfurled=unfurled,
        )
    keyed = await _keyed(body.org, body.namespace, body, plan, chunks, marks)
    # Only a write that goes on to remove the other name's document is refused for its
    # hold, past every check of what it sends: a write one of them refuses answers alike.
    await _other_name_held(body, scope)
    # New bytes are stored now, content-addressed; without them the prior's original
    # carries forward, so a metadata-only edit keeps the user's download.
    async with commit_guard() if commit_guard is not None else nullcontext():
        original = await _resolve_blob(
            body,
            carried,
            uploader=stamp["user_id"],  # the writer's, even when the document keeps its author
            fresh=fresh,
        )
    # Only a live document's address holds chunks to reuse; a new one would cost a read.
    # In a mirror, the other sources' copies of the item are read whether or not this
    # address holds a live document.
    text = await _embedded(
        embedder,
        keyed.chunks,
        org=body.org,
        namespace=body.namespace,
        source_uris=[body.source_uri] if _live_id(prior) else [],
        copies_of=[body.source_uri],
        path=embed_path,
        reuse=reuse_vectors,
        held=_held_chunks(_chunk_marks(marks, chunks, prior)),
    )
    return PreparedText(
        route=route,
        review_route=review_route,
        body=body,
        stamp=stamp,
        prior=read,
        plan=plan,
        fresh=fresh,
        admission=admission,
        original=original,
        text=replace(text, keys_digest=keyed.digest),
        embedder=embedder,
        access_json=access_list.to_json(permissions),
        now=datetime.now(UTC).replace(tzinfo=None),
        hidden=hidden,
        links=links,
        publish=publish,
        carry_original=carry_original,
        turn_map=turn_map,
        screened=screened,
        writer_kind=writer_kind,
        keep_kind=keep_kind,
        scope=scope,
        unfurled=unfurled,
        moved_away=moved_away,
    )


async def _verdict(
    review_route: str,
    body: KnowledgeAddInput,
    stamp: Mapping[str, str],
    head: DocumentRow | None,
    publish: DraftPublish | None,
    links: LinkPlan | None,
    fresh: _Fresh | None,
) -> str:
    """The review's decision on `stamp`'s text write of `body` over `head` through
    `review_route`: its own document, then the documents its `replaces` and its text's
    frontmatter name (`document_rules.judge` raises the refusals): `publish` or `draft`. A
    write judged a draft that brings an original (`fresh`), a `replaces` no draft holds
    (`drafts.holds_replaces`), or that is stored in a shadow, which is judged by its
    target's rules, is refused 403 `review_required`. A person's publish of a
    draft (`publish`) is not judged."""
    if publish is not None:
        return "publish"
    # A write stored in a shadow is judged by its target's rules.
    target = naming.target_of(body.namespace)
    verdict = await document_rules.judge(
        review_route,
        org=body.org,
        namespace=target,
        uri=body.source_uri,
        actor=stamp["actor"],
        prior=head,
        write_tags=body.tags,
        links=links,
        text=body.content,
    )
    if verdict.decision == "draft" and (
        fresh is not None
        # No reviewer of the target reads a draft stored apart from it.
        or target != body.namespace
        or not (await drafts.holds_replaces(body.org, [(body.replaces, head)]))[0]
    ):
        raise document_rules.review_required(review_route, target)
    return verdict.decision


def _prepared_draft(
    body: KnowledgeAddInput,
    route: TextRoute,
    review_route: str,
    stamp: dict[str, str],
    prior: DocumentRow | None,
    plan: _Plan,
    embedder: Embedder,
    links: LinkPlan | None,
    screened: screening.Screened | None,
    scope: LabelScope | None = None,
    *,
    moved_away: bool = False,
) -> PreparedText:
    """A write judged a draft before its claim: storable, and neither admitted, chunked
    nor embedded; its `links` judged again under the claim."""
    documents_repo.check_storable(
        [
            {
                **plan.author,
                "org": body.org,
                "namespace": body.namespace,
                "source_uri": body.source_uri,
            }
        ]
    )
    return PreparedText(
        route=route,
        review_route=review_route,
        body=body,
        stamp=stamp,
        prior=prior,
        plan=plan,
        fresh=None,
        admission=None,
        original=("", 0, "", ""),
        text=None,
        embedder=embedder,
        access_json="",
        now=datetime.now(UTC).replace(tzinfo=None),
        links=links,
        screened=screened,
        scope=scope,
        moved_away=moved_away,
    )


def proposal_of(
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
    screened: screening.Screened | None = None,
    *,
    kind: str | None,
    source_class: str,
) -> drafts.Proposal:
    """What a write held as a draft proposes, its link fields as sent; with `screened`, the
    screen of its text, each value held there masked (`screening.draft_text`). `kind`: the
    writer's author kind (`writer_author_kind`), which the body may declare machine-written
    and the draft keeps with the body's evidence class for its publish, since the person
    who publishes it did not write it; None stores neither. `source_class`: the class the
    write would store over the document the draft is held over (`_stored_class`), which
    the draft row stores, so a draft of a live document's text holds no weaker class than
    that document. The draft stores the label the write computed before its claim
    (`_label_columns`, empty for a write that computed none), which its publish stores as
    the write would have (`drafts.drafted_label`)."""
    sources = body.derived_from
    return drafts.Proposal(
        title=body.title,
        description=body.description,
        content=screening.draft_text(screened) if screened is not None else body.content,
        tags=tuple(body.tags),
        metadata=json.dumps(body.metadata, sort_keys=True),
        change_note=body.change_note,
        expected_draft_sha256=body.expected_draft_sha256,
        source_class=source_class,
        replaces=tuple(body.replaces) if body.replaces is not None else None,
        derived_from=(
            json.dumps([s.model_dump() for s in sources], sort_keys=True)
            if sources is not None
            else ""
        ),
        author_kind="" if kind is None else provenance.declared_kind(body.author_kind, kind),
        evidence_class="" if kind is None else drafted_evidence(body.evidence_class),
        label=getattr(body, "_label_columns", {}),
    )


async def _draft_links(
    org: str,
    namespace: str,
    stamp: Mapping[str, str],
    bodies: Sequence[KnowledgeAddInput | _KnowledgeBulkEntry],
) -> dict[str, dict[str, Any]]:
    """By source_uri, the link fields each of `bodies` that builds on its author's open
    draft (`expected_draft_sha256`) leaves out, as the draft holds them
    (`drafts.sent_links`): a write that builds on a draft keeps the draft's links, as one
    over a document keeps the document's, so it is judged, stored and published with
    them."""
    named = {
        b.source_uri: b.expected_draft_sha256
        for b in bodies
        if b.expected_draft_sha256 and (b.replaces is None or b.derived_from is None)
    }
    sent = await drafts.sent_links(org, namespace, named, stamp=stamp) if named else {}
    return {b.source_uri: _left_out(b, sent[b.source_uri]) for b in bodies if b.source_uri in sent}


def _left_out(
    body: KnowledgeAddInput | _KnowledgeBulkEntry, draft: drafts.SentLinks
) -> dict[str, Any]:
    """The link fields `body` leaves out that its `draft` holds."""
    out: dict[str, Any] = {}
    if body.replaces is None and draft.replaces is not None:
        out["replaces"] = draft.replaces
    if body.derived_from is None and draft.derived_from is not None:
        out["derived_from"] = draft.derived_from
    return out


async def _building_on_draft[B: KnowledgeAddInput](body: B, stamp: Mapping[str, str]) -> B:
    """`body` with the link fields it leaves out taken from the draft it builds on
    (`_draft_links`)."""
    kept = await _draft_links(body.org, body.namespace, stamp, [body])
    return body.model_copy(update=kept.get(body.source_uri, {}))


def _moved_settings(moved_from: DocumentRow | None, head: DocumentRow | None) -> dict[str, Any]:
    """The sticky columns a write over `head`, which is not live, takes from
    `moved_from`, the live document it replaces under another address: every one of
    them as stored, with the protection a deleted document keeps at the address when
    `moved_from` holds none (`protection.kept`). Empty for a write that replaces no
    document."""
    if moved_from is None:
        return {}
    carried = {c: getattr(moved_from, c) for c in documents_repo.STICKY_COLUMNS}
    return {**carried, **protection.kept(moved_from, head)}


async def _replaced_now(org: str, ns: str, moved_from: DocumentRow | None) -> DocumentRow | None:
    """`moved_from`, the live document a write replaces under another address, as the
    store holds it once the write has its claim: its address read again in the write's
    org and namespace, as an own write. None when the address holds no live document
    by then, or one of another writer than the row the caller read."""
    if moved_from is None:
        return None
    # not served: the settings of the document a write replaces
    now = await documents_repo.get_one(org, ns, moved_from.source_uri, own_write=True)
    return now if now is not None and now.actor == moved_from.actor else None


class _UnderClaim(NamedTuple):
    """What a write decides over under its claim (`_seen_under_claim`): `seen`, the row at
    its address under the name it lands in as the request is served it (None for one the
    request is not served), `unserved`, the live documents at the address under either
    name that the request is not served and that the write removes before its row lands,
    and `served`, the live documents under the other name that the request is served,
    which go once the row is published (`_supersede_other_name`)."""

    seen: DocumentRow | None
    unserved: tuple[DocumentRow, ...] = ()
    served: tuple[DocumentRow, ...] = ()


async def _seen_under_claim(
    body: KnowledgeAddInput,
    head: DocumentRow | None,
    scope: LabelScope | None,
    *,
    held: HeldSet | None = None,
    moved_away: bool = False,
) -> _UnderClaim:
    """`_seen` of `head`, the row at the address a write of `body` read under its claim,
    and the documents there that the write removes unserved, in the order the steps run.
    With `moved_away`, `head` is a tombstone the request reads as none (`_moved_away`).
    The address is split once under `scope`, over `head` and, for a write that is not
    kept, the live document under the other name, read whatever `head` is (`_claim_rows`;
    `write_labels.pair_versions`, which reads by its id a label set the loader did not
    read, once, uncounted in the request). A live `head` stored since the write read the
    address that its read would have refused (`labels.over_other_side`) then refuses the
    write HeadMoved (409), before any hold check, as `_labelled` refuses before
    `prepare_text`'s: a person's kept version the request is not served, any version but
    the caller's own kept one under a kept write, and the caller's own kept version under
    a write that is not kept while the request is served a newer version under the other
    name. No write removes or rewrites such a version in passing; the retry's read of the
    address refuses the write (422 `row_key_held` or `kept_beside_shared`). Next, a hold
    placed since on a source tag the write drops refuses it (`_holds_kept`: 423, or 422
    `row_key_held` over a head the request is not served, decided from `held`, the
    target's holds the write read under the claim, or without them from the ones it read
    before it). Last, the documents the write removes: a live `head` the request is not
    served, and the other name's live document when the request is not served it and it
    is no kept version (`Pair.others`), as `_labelled` decided over the ones it read
    before the claim; and the other name's live document the request is served, which a
    hold in `held` refuses the write over (`_head_after_removing_unserved`)."""
    if scope is None:
        await _holds_kept(body, head, head)
        return _UnderClaim(head)
    kept = label_scope.holds_kept(getattr(body, "_label_columns", {}).get("input_namespaces", ()))
    rows = await _claim_rows(body, head, kept)
    pair = await write_labels.pair_versions(body.org, rows, scope, documents=True)
    if write_labels.over_other_side(pair, head, kept=kept):
        raise HeadMoved(body.source_uri)
    seen = head if head is not None and not moved_away and pair.admitted((head,)) else None
    await _holds_kept(body, head, seen, held=held)
    elsewhere = pair.others(body.namespace, kept=kept)
    landed_over = (head, *elsewhere)
    return _UnderClaim(
        seen,
        tuple(d for d in landed_over if d is not None and _live_id(d) and not pair.admitted((d,))),
        pair.admitted(elsewhere),
    )


async def _claim_rows(
    body: KnowledgeAddInput, head: DocumentRow | None, kept: bool
) -> list[DocumentRow]:
    """`head`, when the address holds a row under the name a write of `body` lands in, and
    for a write that is not `kept` (`label_scope.holds_kept`) the live document under the
    other name, read under the claim whatever `head` is: such a write removes that
    document when the request is not served it (`_seen_under_claim`), and revises the
    caller's own kept version only when the request is served that one, not a newer
    version there (`labels.over_other_side`). A kept write leaves the other name as it is
    and reads nothing there."""
    rows = [] if head is None else [head]
    if kept:
        return rows
    target, shadow = naming.key_names(body.namespace)
    other = target if body.namespace == shadow else shadow
    # not served: the version a write removes, or compares its own kept version against
    found = await documents_repo.get_one(body.org, other, body.source_uri, own_write=True)
    return rows if found is None else [*rows, found]


async def _publish_under_claim(
    body: KnowledgeAddInput, head: DocumentRow | None, publish: DraftPublish
) -> tuple[HeldSet, _UnderClaim]:
    """The target's holds and what the publish of a draft decides over under its claim,
    from what its author's write recorded about the address on the draft and not from the
    label scope of the person who publishes it, so every person's publish of the draft
    does alike: `head`, the address's row under the name it lands in, as none when it is
    a deleted row no newer than the one the author's write left (`_publish_over_none`),
    and the live document under the other name that the author's write would have removed
    with its row (`beside_version`), removed before the row lands while that version is
    still the live one there (`_head_after_removing_unserved`): unannounced, 422
    `row_key_held` under a hold, 409 for one moved since. A version stored there since the
    draft was written stays, as reads resolve the two names by the served one. Every
    publish reads the holds again, whatever the address holds, as a labelled write does
    (`_holds_under_claim`), and a hold on a source tag the publish drops refuses it as for
    `_seen_under_claim` (`_holds_kept`). The other name's row is read as private work
    apart from the request, under the op's name (`labels.unserved_apart`): a publish whose
    draft recorded none sends no such read, so the request's counted statements, memos,
    `degraded` notes and the lines that carry its request id leave it out."""
    target, shadow = naming.key_names(body.namespace)
    other = target if body.namespace == shadow else shadow
    held = await _holds_under_claim(body.org, target)
    found = None
    if publish.beside_version:
        # not served: the version the author's write would have removed with its row
        with write_labels.unserved_apart():
            found = await documents_repo.get_one(body.org, other, body.source_uri, own_write=True)
    seen = built_on(publish, head)
    await _holds_kept(body, head, seen, held=held)
    if found is None or not _live_id(found) or found.version != publish.beside_version:
        return held, _UnderClaim(seen)
    return held, _UnderClaim(seen, (found,))


async def _head_after_removing_unserved(
    org: str,
    ns: str,
    head: DocumentRow | None,
    unserved: Sequence[DocumentRow],
    held: HeldSet,
    *,
    served: Sequence[DocumentRow] = (),
    scope: LabelScope | None = None,
) -> DocumentRow | None:
    """Removes `unserved`, the live documents at an address that the request is not
    served and that a write lands over (`_seen_under_claim`): `head`, the one under
    `ns`, the name the write lands in, and the other name's. Each goes unannounced with
    its effects and chunks (`_remove_unserved`), and the address is read again under its
    name as an own write (`_remove_landed_over`). Returns the row the write goes above:
    `head`, or when `head` was removed, what that read found under `ns`, the tombstone
    or what an erasure of the document since left (the erasure took it, its marks and
    edges with it), never a live row. An erasure that refused a tombstone while the
    document's name still reads it live (its Postgres step ran, its ClickHouse step not
    yet), under either name, is HeadMoved (409) before the next removal: the write
    neither ends what that document left nor lands above or beside it. A removal that
    cannot finish refuses the write, which stores no row: a row above a document that
    stays would leave that document's open marks and edges under it, served to readers
    who cannot read the document, and one beside the other name's would leave the
    address two current documents, the hidden one served to its readers as if the write
    had not replaced it. A hold covering one of them in `held`, the target's holds the
    write read under the claim (`_holds_under_claim`), refuses the write before any is
    removed, and one placed since, which the store's tombstone check meets, refuses it
    too: 422 `row_key_held`, the one answer for every version at the address the caller
    does not read and the write may not land on or remove. Next, still before any is
    removed, a hold in `held` covering `served`, the other name's document the request is
    served, which goes once the row is published, refuses the write 423 as
    `knowledge.delete` words it, through the request's label scope `scope`
    (`_refuse_served_held`): a hold placed since the request first read the holds keeps
    that document with no row stored beside it. Holds the store cannot read are 503
    HOLDS_UNREADABLE as the write's own hold check words it, and a head moved since the
    claim's read, or one ClickHouse does not hold, HeadMoved (409) as raised,
    `_OtherNameMoved` under the other name (`_remove_landed_over`). The removals are not
    undone: one refused after `head` went leaves `head` removed, and so does a failure
    storing the row once both went (`commit_text`). Under a hold the retry is refused
    before its claim (`_labelled`, `_other_name_held`), so the removed `head` stays gone
    while the hold stands. The removals and the reads after them run as private work apart
    from the request, under the op's name (`labels.unserved_apart`): a write at an address
    that holds nothing sends none of them, so the request's counted statements, spans and
    metrics leave them out. They read and fill copies of the request's memos, their notes
    reach no `degraded`, and what they log is logged once they end from no request, so no
    line with the request id tells such a document from none."""
    if any(_covers(held, doc) for doc in unserved):
        raise _row_key_held()
    await _refuse_served_held(org, served, held, scope)
    with write_labels.unserved_apart(), own_write_reads(), _unread_holds_refuse():
        for doc in unserved:
            left = await _remove_landed_over(org, ns, doc, held)
            if doc is head:
                head = left
    return head


class _OtherNameMoved(HeadMoved):
    """HeadMoved (409) met removing the other name's document under a write's claim
    (`_remove_landed_over`), with the message and fields it was raised with
    (`head_unpublished` included): a guarded write answers it so too, since its `conflict`
    would name the head under the name it lands in, which did not move and may be at the
    revision the caller sent (`commit_text`)."""

    def __init__(self, moved: HeadMoved) -> None:
        super().__init__(moved.source_uri, moved.message, **moved.extra)


async def _remove_landed_over(
    org: str, ns: str, doc: DocumentRow, held: HeldSet
) -> DocumentRow | None:
    """`_remove_unserved` of `doc` under `held`, for a write that lands in `ns`
    (`_head_after_removing_unserved`), then the address under `doc`'s own name read
    again, which it returns: the tombstone, or what an erasure of the document since
    left. A hold the store's tombstone check meets is 422 `row_key_held`; an unfinished
    erasure that holds the removal back is worded as the write's own store words it
    (`erasure_hold.write_refused`), as at an address with no such document. A head moved
    since the claim's read, one ClickHouse does not hold, and a row still live after the
    removal (an erasure under way took the document under the Postgres authority, its
    ClickHouse step not yet) are HeadMoved, `_OtherNameMoved` under the other name than
    `ns`."""
    # not served: the row a write's version and revision go above; the write serves no text
    try:
        await _remove_unserved(org, doc, held=held)
        now = await documents_repo.get_one(
            org, doc.namespace, doc.source_uri, include_superseded=True
        )
        if _live_id(now):  # an erasure under way: its ClickHouse step has yet to drop the row
            raise HeadMoved(doc.source_uri)
    except LegalHoldError:
        raise _row_key_held() from None
    except ErasureUnfinished as e:  # the delete's wording would name a removal
        raise erasure_hold.write_refused(whole_namespace=e.whole_namespace) from None
    except HeadMoved as e:
        if doc.namespace == ns:
            raise
        raise _OtherNameMoved(e) from e
    return now


def _rules_changed(namespace: str) -> OverloadedError:
    """503 `rules_changed`: a write judged a draft before it embedded and publish under
    its claim has no embedding to store; a retry embeds."""
    return OverloadedError(
        mark_notes.refusal_text("rules_changed", ns=namespace),
        retry_after_s=1,
        reason="rules_changed",
    )


async def commit_text(
    p: PreparedText,
    *,
    read_version: int | None = None,
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    turn_map: TurnMap | None = None,
    moved_from: DocumentRow | None = None,
) -> CommitResult | write_outcome.Settled | drafts.DraftStored:
    """What a text write does inside its source's claim, which its caller holds beside
    the claim of `moved_from`'s address (this takes none): it reads the source's head
    again, refuses a head that is not `read_version` (HeadMoved, 409), judges the write
    again over that head and the documents its `replaces` names (`_verdict`, first, as
    `prepare_text` does), plans and settles it again over a head that moved since
    `prepare_text` read it (a guarded write stores nothing when it is `unchanged` or a
    `conflict` there). A write judged a `draft`
    is held for a person (`_draft_under_claim`, `unchanged` when the head holds it), and a
    publish without the embedding of an earlier draft verdict is 503 `rules_changed`;
    one whose new plan gives the sync's authorship or takes it away is HeadMoved (409,
    retried): its chunks were keyed for the first plan's author (`_keyed_alike`). Any
    other stores the chunks and the document row over that head, so the write lands
    above it with the next revision number. A guarded write whose Postgres commit is
    refused (HeadMoved) is a `conflict`. A draft's publish (`p.publish`) records the
    person as its publisher and anchors and closes as the draft's dry run did; with no
    label scope, it decides over the address from what its author's write recorded on the
    draft (`_publish_under_claim`), so whoever publishes it does alike. Once the
    row is in, `turn_map` is written at the revision it landed as; without one, a write
    of a turn-mapped head's own text carries the head's map: the one `prepare_text` read
    for the prior when the head is the prior, else the head's, read again here
    (`discussion_writes.carried_map`). `moved_from`, the live document the write
    replaces under another address, is read again here for a row stored over a head
    that is not live (`_replaced_now`): the row takes the sticky columns that document
    holds now (`_moved_settings`) and names it as the document it is built from, and
    takes none when it is no longer a live document of the same writer. A live head
    keeps its own, and nothing is read. A head the request is not served under its label
    scope (`p.scope`) is decided over as none (`_seen_under_claim`); once the write is
    decided, a live one is removed under the claim, unannounced, and the row lands above
    what the address then holds, its revision numbered past it. So is a live document
    under the other name of the address that the request is not served, read there
    whatever it holds (the claim covers both names), unless the write or that document is
    kept. Right before the store, what the deleted document then at the address left
    there ends, its parse record marked as one no later parse carries on from; a store
    known not to have landed, its head unmoved, takes back its derived_from edges and that
    record (`_hidden_lineage_ended`). Once the row is in, that document's held rows go but
    those of the values the write's own screen held (`_after_text_row_in`). The head's
    whole-row read under the claim (`heads_under_claim`'s `unserved`), the removals, the
    end, its take-back and that retirement run as private work apart from the request
    (`labels.unserved_apart`): copies of its memos, no `degraded` note, and lines logged
    from no request, a failed take-back's or retirement's included. A write with a scope
    reads the target's holds again under the claim, whatever the address holds
    (`_holds_under_claim`): the hold checks over such a head and the removals decide from
    them. A removal that cannot finish stores no row, and what went before it stays
    removed (`_head_after_removing_unserved`): a hold keeping the document refuses the
    write 422 `row_key_held`, and a head moved since under the name the write lands in is
    answered as one the commit meets, one under the other name 409 whether or not the
    write is guarded (`_OtherNameMoved`). A hold in them on a live document under the
    other name that the request is served, which goes once the row is published
    (`_supersede_other_name`), refuses the write 423 before any removal, as
    `knowledge.delete` words it. A head stored since the address was read that the
    write's read would have refused (`labels.over_other_side`) is never removed or
    rewritten in passing: a person's kept version the request is not served, a shared
    version under a kept write, the caller's own kept version beside a newer version it is
    served. The write is HeadMoved (409), and its retry's read of the address refuses it
    (422 `row_key_held` or `kept_beside_shared`, `labels.refuse_over_other_side`). A write
    committed but not yet published retires the document it replaces under the other name
    (`_retire_beside`) and runs its effects, both within the claim's time, then raises
    PublicationPending with its result (`pg_lease.answered`) and, when the `derived_from`
    or `replaces` it sent could not be applied, with that failure
    (`PublicationPending.unapplied`), which its caller raises in the refusal's place."""
    body = p.body
    org, ns, uri = body.org, body.namespace, body.source_uri
    heads = await _heads_under_claim(p)
    # `head` is the address's row, which the version goes above; `seen` the one the
    # write decides over (`_seen_under_claim`).
    head = heads.rows[uri]
    holds, decided = await _decided_under_claim(p, head)
    seen, unserved, served = decided
    over = documents_repo.version_of(head)
    if read_version is not None and over != read_version:
        raise HeadMoved(uri)
    verdict = await _verdict(p.review_route, body, p.stamp, seen, p.publish, p.links, p.fresh)
    plan, original = p.plan, p.original
    if uri in heads.moved:
        plan = _plan(seen, body, p.stamp, p.fresh, p.writer_kind, keep_kind=p.keep_kind, past=head)
        # A write that settles now leaves its embedding unused.
        if settled := settle_text(body, seen, p.stamp, p.fresh, kind=p.writer_kind):
            return settled
        if p.fresh is None:  # the columns carried from the head, no I/O
            original = await _resolve_blob(
                body,
                _original_of(seen, plan.author) if p.carry_original else None,
                uploader=p.stamp["user_id"],
            )
    if verdict == "draft":
        return await _draft_under_claim(
            p, head, decided, holds, source_class=plan.author["source_class"]
        )
    if p.text is None or p.admission is None:
        raise _rules_changed(ns)
    if not _keyed_alike(p.plan, plan):
        raise HeadMoved(uri)
    if unserved or served:  # decided before the row: no row stands beside a held document
        try:
            head = await _head_after_removing_unserved(
                org, ns, head, unserved, holds, served=served, scope=p.scope
            )
        except HeadMoved as moved:  # no row stored: answered as `_store_text`'s below
            # A conflict would name the head under ns, which did not move.
            if body.expected_revision is None or isinstance(moved, _OtherNameMoved):
                raise
            return await _settled_after_head_moved(org, ns, uri, scope=p.scope)
        over = documents_repo.version_of(head)
        plan = replace(plan, revision=next_revision(head))
    # The removed head's tombstone or one deleted before, decided over as none.
    hidden = head if seen is None else None
    replaced = None if _live_id(seen) else await _replaced_now(org, ns, moved_from)
    if turn_map is None:  # the same text at the next revision keeps the head's turns
        turn_map = (
            await discussion_writes.carried_map(seen, body.content, body.metadata)
            if uri in heads.moved
            else p.turn_map
        )
    doc_row, chunk_rows = _version_rows(
        org,
        ns,
        body,
        p.text,
        prior=seen,
        plan=plan,
        # Stamped under the claim, once embedded: a version is the clock when its chunks
        # are written, which a delete's orphan age measures (`_retire_orphans`).
        version=documents_repo.version_past(over),
        original=original,
        embedder=p.embedder,
        now=p.now,
        access_json=p.access_json,
        marks=_marks(p.hidden, seen, body.content, p.screened),
        published_by=p.publish.published_by if p.publish is not None else "",
        sticky=_moved_settings(replaced, seen),
        tag_runs=p.screened.tag_runs if p.screened is not None else 0,
        turn_map=turn_map,
        unfurled=p.unfurled,
    )
    # No held row of a document its writer is not served is carried.
    held = await _text_held(p, plan, p.text.chunks, doc_row, carried=hidden is None)
    unfinished: PublicationPending | None = None
    try:
        await _store_without_hidden_lineage(
            p,
            p.admission,
            doc_row,
            chunk_rows,
            head,
            seen,
            commit_guard,
            built_from=_live_id(replaced or seen),
            held=held,
        )
    except HeadMoved:  # `_store_text` dropped its chunks; another version holds the address
        if body.expected_revision is None:
            raise
        return await _settled_after_head_moved(org, ns, uri, scope=p.scope)
    except documents_repo.OlderNotRetired:  # the row is in, and a repeat runs the rest
        await _after_text_row_in(p, doc_row, turn_map, seen, hidden)
        raise
    except PublicationPending as e:  # the row is in: all that follows it still runs
        unfinished = e
    anchors = await _after_text_commit(
        p, doc_row, turn_map, seen, hidden, unfinished, other_name_served=bool(served)
    )
    result = CommitResult(
        revision=plan.revision,
        version=int(doc_row["version"]),
        doc_id=str(doc_row["doc_id"]),
        chunk_hashes=[str(r["content_sha256"]) for r in chunk_rows],
        anchors=anchors,
        other_name_served=bool(served),
    )
    return answered(result, unfinished)


async def _heads_under_claim(p: PreparedText) -> source_claims.Heads:
    """The write's address read under its claim (`source_claims.heads_under_claim`), its
    head's whole row read again as private work when the write decided over the row it read
    as over none: one the request's label scope does not admit (`_seen`), or a deleted one
    a draft's publish decides over so (`_publish_over_none`)."""
    body = p.body
    over_none = _publish_over_none(p.publish, p.prior) or p.moved_away
    seen = None if over_none else await _seen(p.prior, p.scope)
    unserved = () if seen is p.prior else (body.source_uri,)
    return await source_claims.heads_under_claim(
        body.org, body.namespace, {body.source_uri: p.prior}, unserved=unserved
    )


async def _decided_under_claim(
    p: PreparedText, head: DocumentRow | None
) -> tuple[HeldSet, _UnderClaim]:
    """The target's holds and what a text write decides over under its claim, over `head`,
    the address's row there. A hold placed since the write's read refuses it here: a write
    the label scope decides, and a draft's publish, read the holds again whatever the
    address holds, and the removals decide from them (`_seen_under_claim`,
    `_publish_under_claim`). Any other write without a scope reads none and finds no
    document to remove. A tombstone the write read as none before its claim, one a labelled
    write left (`PreparedText.moved_away`), is none here while it is still the head; a head
    stored since is judged again (`_moved_away`)."""
    if p.publish is not None:
        return await _publish_under_claim(p.body, head, p.publish)
    org, ns = p.body.org, p.body.namespace
    holds = EMPTY if p.scope is None else await _holds_under_claim(org, naming.target_of(ns))
    if documents_repo.version_of(head) == documents_repo.version_of(p.prior):
        moved_away = p.moved_away
    else:
        moved_away = await _moved_away(org, ns, p.body.source_uri, head, p.scope, own_write=True)
    return holds, await _seen_under_claim(p.body, head, p.scope, held=holds, moved_away=moved_away)


async def _draft_under_claim(
    p: PreparedText,
    head: DocumentRow | None,
    over: _UnderClaim,
    holds: HeldSet,
    *,
    source_class: str,
) -> write_outcome.Settled | drafts.DraftStored:
    """A text write judged a draft, held for a person under its claim over `over.seen`,
    the head it decides over (`drafts.DraftBatch`). Over a head the request is not served,
    live or deleted before, the draft is decided as at an address that holds nothing
    (`unserved`): no other author's draft there is stored outdated, and the dry run reads no
    parse record or open mark there. While an unfinished erasure holds back a document
    write of the target, a draft over no head the request is served, whether the address
    holds a hidden one or nothing, is refused before anything is decided when the
    request's label scope may leave out the target's documents (`_refuse_draft_held`).

    The draft is decided first and written last. Only a draft the write answers stored
    (`draft`) removes `head`, the address's row under the name it lands in, when it is
    live and in `unserved`, unannounced and as private work, refused as a write that
    stores its row is refused (`_head_after_removing_unserved`), before the draft is
    written: a draft of a new address over a live document reads outdated to every
    reader, and no publish could land it. A refused removal writes no draft, and a draft
    refused (a limit, a conflict) removes nothing. A draft insert that fails after the
    removal leaves the document removed, and the retry stores the draft as over a deleted
    head. A document under the other name stays, since a draft stores no row beside it.
    A new draft version records what its publish decides over in the author's place
    (`_publish_under_claim`): the deleted row left at the address over a head the request
    is not served, the removal's or the one deleted before, and the version of the live
    document under the other name that the request is not served and that goes with the
    row (`over.unserved`). A served one is not recorded, and the publish leaves it live
    beside its row. A labelled write's read before its claim refuses a draft over such a
    document 403 (`_labelled`), so of its drafts only one over a document stored there
    since that read is stored beside it; the code drafter runs no such read, and drafts
    beside a served one."""
    body = p.body
    org, ns, uri = body.org, body.namespace, body.source_uri
    if over.seen is None:
        await _refuse_draft_held(org, ns, p.scope)
    batch = drafts.DraftBatch(org, ns, [uri], stamp=p.stamp, at=naive_utc_now_ms())
    stored = await batch.store(
        uri,
        over.seen,
        proposal_of(body, p.screened, kind=p.writer_kind, source_class=source_class),
        unserved=head if over.seen is None else None,
        beside=next((d.version for d in over.unserved if d is not head), 0),
    )
    drafted = isinstance(stored, drafts.DraftStored) and stored.outcome == "draft"
    if drafted and head is not None and any(d is head for d in over.unserved):
        try:
            now = await _head_after_removing_unserved(org, ns, head, [head], holds, scope=p.scope)
        except HeadMoved:  # no draft written: answered as a write that stores its row
            if body.expected_revision is None:
                raise
            return await _settled_after_head_moved(org, ns, uri, scope=p.scope)
        batch.over_removed({uri: now})
    await batch.flush()
    return stored


async def _refuse_draft_held(org: str, namespace: str, scope: LabelScope | None) -> None:
    """Refuses a draft of `namespace`, the target, over no head its request is served, with
    `ErasureUnfinished` while an unfinished erasure holds back a document write there
    (`erasure_hold.hold`), when the request's label `scope` may leave out a document of it
    (`LabelScope.leaves_out`), whatever the address holds: a draft over a live document
    the request is not served removes it, which that erasure refuses, so a draft at an
    address that holds nothing is refused alike. A draft over a head the request is
    served has no hidden counterpart and reads no hold. An erasure recorded between this
    read and a removal still refuses the removal alone, as it can any write that read the
    ledger before it."""
    if scope is not None and scope.leaves_out(namespace):
        await erasure_hold.hold(org, namespace, what=erasure_hold.DOCUMENT_WRITE)


async def _after_text_commit(
    p: PreparedText,
    doc_row: DocumentInsertRow,
    turn_map: TurnMap | None,
    seen: DocumentRow | None,
    hidden: DocumentRow | None,
    unpublished: PublicationPending | None,
    *,
    other_name_served: bool,
) -> AnchorOutcome:
    """All that follows a text write's stored row under the claim, each step `_beside` the
    refusal of a write not yet published: the document such a write replaces under the
    other name goes first, since a repeat answered `unchanged` does not retire it, then
    `_after_text_row_in`, then the effects of the row, decided over `seen`.
    `other_name_served`: the claim's read found a live document under the other name that
    the request is served (`_retire_beside`)."""
    await _retire_beside(p.body, unpublished, other_name_served)
    await _beside(unpublished, _after_text_row_in(p, doc_row, turn_map, seen, hidden))
    if p.hidden is not None:  # an extraction's or a bundle's, not the head's kept again
        hidden_reads.count_marked(p.hidden.spans, seen.hidden_visible if seen else ())
    ctx = _stored_context(p, doc_row, seen)
    effects = document_effects.after_publish(ctx)
    return await _beside(unpublished, effects, _linked([ctx])) or AnchorOutcome(deferred=True)


# What the work beside the refusal of a commit not yet published leaves of the source's
# claim, for what its caller still writes there (a draft's record).
_CLAIM_RESERVE_S = 3.0  # not a setting: a share of the claim's fixed block


async def _beside[T](
    unpublished: PublicationPending | None, work: Awaitable[T], sent: str = ""
) -> T | None:
    """`work`, a step after a write's commit under its source's claim. Beside
    `unpublished`, the refusal of a commit not yet published, it ends `_CLAIM_RESERVE_S`
    before the claim does, whose own cut would answer for a write that is committed, and
    None answers a step that failed or was cut. `sent`: the address of the document whose
    links or confirm the step applies, which no later pass can recover: its failure is
    left in the refusal's `unapplied`, which the caller raises once the rest of its write
    is done, and a repeat of the call applies them. Any other failure is logged.

    Every path raises the refusal, with its answer (`answered`), inside the claim's block
    and catches it outside: a block that ends without an error while a send has no answer
    is LeaseUnavailable, which says nothing of the commit."""
    if unpublished is None:
        return await work
    end = rmt_carry.lease_end()
    left = None if end is None else max(0.0, end - _CLAIM_RESERVE_S - time.monotonic())
    try:
        async with asyncio.timeout(left):
            return await work
    except Exception as e:  # noqa: BLE001 — the answer that the write is committed
        if not sent:
            log.warning("knowledge: a step after a pending write failed: %s", error_summary(e))
        elif unpublished.unapplied is None:
            unpublished.unapplied = _cut_short(sent) if isinstance(e, TimeoutError) else e
        return None


def _linked(ctxs: Sequence[WriteContext]) -> str:
    """The first address of `ctxs` whose call sent links; '' for none."""
    return next((ctx.source_uri for ctx in ctxs if ctx.links is not None), "")


def _cut_short(source_uri: str) -> leases.ClaimExpired:
    """503 for the links or the confirm of a committed write that did not apply in time. A
    send left unanswered keeps the source's claim until it expires, so a repeat waits that
    long."""
    held = rmt_carry.unanswered_claim_writes()
    return leases.ClaimExpired(
        "the write is committed, and the links or the confirm it sent were not all applied "
        "in time; send the same call again to apply them",
        operation=source_uri,
        retry_after_s=int(source_claims.SOURCE_CLAIM_S)
        if held
        else source_claims.BUSY_RETRY_AFTER_S,
    )


async def _retire_beside(
    body: KnowledgeAddInput, unpublished: PublicationPending | None, other_name_served: bool
) -> None:
    """`_supersede_other_name` for a write not yet published, under the claim it holds: a
    send without an answer keeps the claim past the write. It runs when the claim's read
    found a live document under the other name that the request is served
    (`other_name_served`), the read whose documents a hold there refuses the write over
    (`_head_after_removing_unserved`). A published write's caller retires the document
    after the claim (`_write_labelled`)."""
    if unpublished is not None and other_name_served:
        retire = _supersede_other_name(body.org, body.namespace, body.source_uri)
        await _beside(unpublished, retire)


async def _store_without_hidden_lineage(
    p: PreparedText,
    admission: DocumentAdmission,
    doc_row: DocumentInsertRow,
    chunk_rows: list[ChunkInsertRow],
    head: DocumentRow | None,
    seen: DocumentRow | None,
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None,
    *,
    built_from: str,
    held: screening.HeldWrite,
) -> None:
    """`_store_text` over `head`, the row taking none of what a deleted document there left
    when the write decided over it as none (`seen` None, `_hidden_lineage_ended`). Each
    failure raises as `_store_text` raised it."""
    left = [head] if _left_behind(head, seen) else []
    row = RowSent()
    async with _hidden_lineage_ended(left, row):
        await _store_text(
            p,
            admission,
            doc_row,
            chunk_rows,
            head,
            commit_guard,
            built_from=built_from,
            held=held,
            row=row,
        )


def _left_behind(head: DocumentRow | None, seen: DocumentRow | None) -> TypeGuard[DocumentRow]:
    """Whether `head`, the row a write's version goes above, is a deleted document the
    write decided over as none (`seen` None, its caller not being served it), whose
    state the write ends before it stores (`_hidden_lineage_ended`)."""
    return seen is None and head is not None and not _live_id(head)


@asynccontextmanager
async def _hidden_lineage_ended(left: Sequence[DocumentRow], row: RowSent) -> AsyncIterator[None]:
    """The block, the store of the rows `row` follows, with none of what each document of
    `left` left at its address (`_left_behind`). What they left ends right before the
    block, in one wave, so a write refused before it ends nothing
    (`document_effects.end_left_behind`), and rows known not to have landed
    (`RowSent.none_landed`) take their derived_from edges and parse records back
    (`EndedLineage.take_back`), as an end that fails takes back its edges. An address
    whose head moved (HeadMoved, `RowSent.moved`) keeps them ended, another version
    holding it, and so do rows that are in (PublicationPending, OlderNotRetired). Each
    failure raises as the block raised it."""
    ended = document_effects.EndedLineage()
    try:
        ended = await document_effects.end_left_behind(left, actor=writer_actor())
        yield
    except (PublicationPending, documents_repo.OlderNotRetired):
        raise  # the rows are in: what they ended stays ended
    except BaseException as e:  # re-raised: rows known not to have landed give them back
        back = ended.without(row.moved | ({e.source_uri} if isinstance(e, HeadMoved) else set()))
        if back and row.none_landed(e):
            # Under the claim to its end, however often the request is cancelled.
            await finish_cleanup(back.take_back(), name="knowledge.write.ended_lineage")
        raise


async def _after_text_row_in(
    p: PreparedText,
    doc_row: DocumentInsertRow,
    turn_map: TurnMap | None,
    seen: DocumentRow | None,
    hidden: DocumentRow | None,
) -> None:
    """What follows a text write's stored row, published or not: its window counts, its
    turn map at the revision it landed as, and its screening's after-store step over
    `seen`, the head it decided over (`screening.after_stored`). `hidden`, a deleted
    document at the address that its writer is not served, has its held rows retired as
    private work but those of the values the write's own screen held, whose rows the
    write replaced (`screening.retire_unserved`): a value the new text only copied the
    placeholder of loses its row too, since none was placed again (`_held_rows`)."""
    assert p.text is not None  # a write that stores a row has its text
    org, ns, uri = p.body.org, p.body.namespace, p.body.source_uri
    metrics.record_knowledge_windows(p.text.chunks[0].content_class, len(p.text.chunks))
    await discussion_writes.record_turn_map(doc_row, turn_map)
    await screening.after_stored(org, ns, {uri: (p.screened, seen)})
    if hidden is not None:
        await screening.retire_unserved(org, ns, {uri: (p.screened, hidden)})


def _stored_context(
    p: PreparedText, doc_row: DocumentInsertRow, head: DocumentRow | None
) -> WriteContext:
    """The effects' view of a stored text write: a draft's publish is the person's act,
    anchored at the draft's commits and closing only the parts its dry run closed."""
    pub = p.publish
    keys = p.text.keys_digest if p.text is not None else None
    if pub is None:
        return WriteContext.stored(
            doc_row,
            route=p.route,
            actor=p.stamp["actor"],
            prior=head,
            links=p.links,
            keys_digest=keys,
        )
    return WriteContext.stored(
        doc_row,
        route="knowledge.draft_decide",
        actor=pub.published_by,
        prior=head,
        client_channel=pub.channel,
        links=p.links,
        published_draft_id=pub.draft_id,
        anchor_at=pub.anchor_at,
        draft_clears=pub.draft_clears,
        keys_digest=keys,
    )


async def publish_links(head: DocumentRow, links: LinkPlan, pub: DraftPublish) -> AnchorOutcome:
    """A person's publish of a draft whose text the live `head` holds, under the source's
    claim, which the caller holds: the draft's `links` applied to `head` as a rebuild
    applies them, as the person's act (`_stored_context`)."""
    ctx = WriteContext(
        head.org,
        head.namespace,
        head.source_uri,
        "knowledge.draft_decide",
        pub.published_by,
        head,
        head,
        pub.channel,
        links,
        published_draft_id=pub.draft_id,
        anchor_at=pub.anchor_at,
        draft_clears=pub.draft_clears,
    )
    return await document_effects.after_publish(ctx)


def _lists(rows: Iterable[DocumentInsertRow]) -> dict[mirror_access_sets.Address, str]:
    """The access list each document row stores, by its address: what a mirror's copy
    rows take their access set from (`chunk_writes.insert_chunks`)."""
    return {mirror_access_sets.address(r): r["access_json"] for r in rows}


async def _store_text(
    p: PreparedText,
    admission: DocumentAdmission,
    doc_row: DocumentInsertRow,
    chunk_rows: list[ChunkInsertRow],
    head: DocumentRow | None,
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None,
    *,
    built_from: str,
    row: RowSent,
    held: screening.HeldWrite = screening.NO_HELD,
) -> None:
    """The new version's chunks and `held` rows first, then its document row over `head`,
    and only then the older versions' chunks retired: a store that fails or is busy leaves
    the current version searchable, not its chunks retired with no new version. The
    chunks of a row that did not land go before the error answers, and its held rows are
    taken back (`_undo_unlanded`). `built_from`: the `doc_id` of the live document the row
    carries columns from, '' for none. `row` takes what the row's insert sent."""
    body = p.body
    try:
        async with commit_guard() if commit_guard is not None else nullcontext():
            # Inside the cleanup: a chunk insert that timed out may land later.
            with traced("ch.insert.chunks", table="loom.chunks", chunk_count=len(chunk_rows)):
                await chunk_writes.insert_chunks(chunk_rows, lists=_lists([doc_row]))
            # Before the document row: a person's list of held values joins on its revision.
            await held.insert()
            with traced("ch.insert.documents", table="loom.documents"), row.sending():
                await documents_repo.insert_one(
                    doc_row,
                    admission=admission,
                    # Under the Postgres authority a write of the source that committed
                    # since the head was read refuses this one (`HeadMoved`).
                    over=documents_repo.version_of(head),
                    # An address serves one document: an add replaces the one it
                    # holds, as an upsert does.
                    retire_older=True,
                    built_from=built_from,
                    chunked=True,
                )
    except BaseException as e:  # re-raised: the chunks of a row that did not land go first
        own = [(body.source_uri, int(doc_row["version"]))]
        await _undo_unlanded(
            body.org, body.namespace, own, e, p.now, p.embedder.model_name, held, row
        )
        raise


@dataclass(frozen=True)
class _Rebuilt:
    """A write that stored no text (`unchanged`) and whose `derived_from` or `replaces`
    applied."""

    settled: write_outcome.Settled
    anchors: AnchorOutcome


def _rebuilds(r: object, links: LinkPlan | None) -> bool:
    return isinstance(r, write_outcome.Settled) and r.outcome == "unchanged" and links is not None


async def _rebuild(
    body: KnowledgeAddInput,
    links: LinkPlan,
    *,
    route: TextRoute,
    review_route: str,
    stamp: dict[str, str],
    kind: str | None,
    scope: LabelScope | None = None,
) -> write_outcome.Settled | _Rebuilt | drafts.DraftStored:
    """Under the source's claim: the head read again and judged as `review_route` with
    the documents the write's `replaces` names, first, as `commit_text` judges, since a
    rebuild changes the page's links. While the head still holds the text sent, the
    write's links apply to it as the live row (a rebuild), or for a write judged a draft
    are held with that text as the author's draft (`drafts.store_draft`, `unchanged` for
    links no draft carries, a bare `replaces: []`); a guarded write over a head that
    moved settles again (`conflict`). An unguarded write over a head that now holds other
    text is HeadMoved (409, retried): its text was never embedded, so there is nothing to
    store. `kind`: the writer's author kind, as the write settled first (`settle_text`).
    The head is read as `commit_text` reads it (`_seen_under_claim`), before any of that:
    one the request's label `scope` does not admit is read as none, one stored since the
    write read the address that its read would have refused is HeadMoved, and a head that
    moved to a version carrying a held `source:` tag the write does not send refuses it,
    guarded or not, where it would settle as a `conflict` or 409 (`_holds_kept`: 423, or
    422 `row_key_held` over a version the request is not served, decided from the holds
    the write read before its claim). No list applies to such a head, and a rebuild, which
    stores no revision, removes no document the request is not served."""
    # not served: a write's prior row; the write serves no text
    org, ns, uri = body.org, body.namespace, body.source_uri
    with own_write_reads():
        row = await documents_repo.get_one(org, ns, uri, include_superseded=True)
    head = (await _seen_under_claim(body, row, scope)).seen
    fresh = _fresh_original(body)
    verdict = await _verdict(review_route, body, stamp, head, None, links, fresh)
    settled = settle_text(body, head, stamp, fresh, kind=kind)
    if settled is None or head is None:
        raise HeadMoved(uri)
    if settled.outcome != "unchanged":
        return settled
    if verdict == "draft":
        return await drafts.store_draft(
            org=org,
            namespace=ns,
            source_uri=uri,
            prior=head,
            stamp=stamp,
            proposal=proposal_of(
                body, kind=kind, source_class=_stored_class(head, body, stamp, fresh)
            ),
            at=naive_utc_now_ms(),
        )
    ctx = WriteContext(org, ns, uri, route, stamp["actor"], head, head, None, links)
    return _Rebuilt(settled, await document_effects.after_publish(ctx))


def _claim_of(
    body: KnowledgeAddInput, moved_from: DocumentRow | None
) -> AbstractAsyncContextManager[None]:
    """The claim a text write of `body` holds: its source's, and with it the address of
    `moved_from`, the live document it replaces under another address. 503 `source_busy`
    when another write holds either past the wait; nothing is written then."""
    if moved_from is None:
        return source_claims.holding_source(body.org, body.namespace, body.source_uri)
    return source_claims.holding_sources(
        body.org, body.namespace, [body.source_uri, moved_from.source_uri]
    )


async def _commit_or_rebuild(
    p: PreparedText | write_outcome.Settled,
    body: KnowledgeAddInput,
    links: LinkPlan | None,
    *,
    route: TextRoute,
    stamp: dict[str, str],
    writer_kind: str | None,
    review_route: str = "",
    read_version: int | None = None,
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    turn_map: TurnMap | None = None,
    moved_from: DocumentRow | None = None,
    scope: LabelScope | None = None,
) -> CommitResult | write_outcome.Settled | _Rebuilt | drafts.DraftStored:
    """`commit_text` under the source's claim, and a write that settles `unchanged` with
    links rebuilt there, judged as `review_route` ('': `route`) and settled again for the
    writer's author kind `writer_kind`, as `prepare_text` took it; any other settled
    write takes no claim. A write that names `moved_from` holds that document's address
    with its own as one claim: it reads the document there and stores its sticky columns,
    so a user erasure that rewrote a name at that address waits for this write too.
    `scope`: the request's label scope of the target, which a rebuild reads its head
    through."""
    if isinstance(p, write_outcome.Settled) and not _rebuilds(p, links):
        return p
    async with _claim_of(body, moved_from):
        r = (
            p
            if isinstance(p, write_outcome.Settled)
            else await commit_text(
                p,
                read_version=read_version,
                commit_guard=commit_guard,
                turn_map=turn_map,
                moved_from=moved_from,
            )
        )
        if links is not None and _rebuilds(r, links):
            return await _rebuild(
                body,
                links,
                route=route,
                review_route=review_route or route,
                stamp=stamp,
                kind=writer_kind,
                scope=scope,
            )
        return r


def _with_decisions[I: (KnowledgeAddInput, KnowledgeUpsertInput)](
    input: I,
) -> tuple[I, tuple[Refused, ...]]:
    """`input` with its `decisions` merged into `content` (`frontmatter.merge_decisions`),
    before the review verdict, so a draft carries them; and the items not merged, which
    only the answer names. 422 decisions_need_text when it sends decisions with no text."""
    if not input.decisions:
        return input, ()
    if not input.content.strip():
        reason = "decisions_need_text"
        raise ValidationError(mark_notes.REFUSALS[reason], reason=reason)
    merged = merge_decisions(input.content, input.decisions, home_ns=input.namespace)
    return input.model_copy(update={"content": merged.text, "decisions": []}), merged.refused


async def _decision_warnings(
    body: KnowledgeAddInput, refused: Sequence[Refused], anchors: AnchorOutcome | None, actor: str
) -> list[DecisionWarningOut]:
    """What a write answers of its `decisions`: the argument items not merged, then the
    entries its effects stored but did not link (`anchors`, None when they did not run)."""
    out = decision_links.merge_warnings_out(refused)
    if anchors is not None:
        out += await document_effects.decision_warnings_out(
            anchors,
            org=body.org,
            namespace=body.namespace,
            loom_held=not owned_outside_loom(body.source_uri, body.tags, actor),
        )
    return out


async def _unstored[A: (KnowledgeAddOutput, KnowledgeUpsertOutput)](
    answer: type[A],
    body: KnowledgeAddInput,
    r: write_outcome.Settled | _Rebuilt,
    *,
    refused: Sequence[Refused],
    actor: str,
    **own: Any,
) -> A:
    """The `answer` of an add or an upsert that stored nothing: the live document's id and
    revision and, for a conflict, the live document and the sentence for the agent; for a
    rebuild, the marks its links settled and left open. `refused`: the `decisions`
    argument items not merged, by `actor`. `own`: the fields only `answer` has (an
    upsert's `chunks_superseded`)."""
    embedder = get_embedder()
    settled = r.settled if isinstance(r, _Rebuilt) else r
    anchors = r.anchors if isinstance(r, _Rebuilt) else None
    own["decision_warnings"] = await _decision_warnings(body, refused, anchors, actor)
    if isinstance(r, _Rebuilt):
        own |= {
            "marks_cleared": r.anchors.marks_cleared,
            "marks_open": r.anchors.marks_open,
            "link_warnings": document_effects.link_warnings_out(r.anchors),
        }
    current = settled.current
    note = _unpublished_note(settled, body.source_uri)
    if not note and current is not None and body.expected_revision is not None:
        note = mark_notes.conflict_note(body.source_uri, current, expected=body.expected_revision)
    return answer(
        doc_id=settled.live.doc_id,
        chunks_created=0,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        namespace=body.namespace,
        source_uri=body.source_uri,
        outcome=settled.outcome,
        revision=settled.live.revision,
        written=False,
        conflict=current is not None,
        current=current,
        note=note,
        **own,
    )


async def _drafted[A: (KnowledgeAddOutput, KnowledgeUpsertOutput)](
    answer: type[A],
    body: KnowledgeAddInput,
    d: drafts.DraftStored,
    *,
    refused: Sequence[Refused],
    **own: Any,
) -> A:
    """The `answer` of an add or an upsert held as a draft, or refused as a conflict with
    the author's drafts: nothing published, the live revision, the draft to build on and
    the sentence for the agent; a draft links nothing, so of its `decisions` only the
    argument items not merged (`refused`). `own`: the fields only `answer` has."""
    embedder = get_embedder()
    head, row = d.head, d.draft
    org, ns, uri = body.org, body.namespace, body.source_uri
    built = row if d.outcome == "draft" or d.conflict_reason == "own_draft" else None
    return answer(
        doc_id=head.doc_id,
        chunks_created=0,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        namespace=ns,
        source_uri=uri,
        outcome=d.outcome,
        revision=head.revision,
        written=False,
        conflict=d.outcome == "conflict",
        current=head.current() if d.outcome == "conflict" else None,
        note=drafts.stored_note(body.source_uri, d),
        marks_open=await anchoring_app.marks_open(org, ns, uri) if d.outcome == "draft" else [],
        draft_id=built.draft_id if built is not None else "",
        content_sha256=built.content_sha256 if built is not None else "",
        last_decision=drafts.stored_decision(d),
        decision_warnings=decision_links.merge_warnings_out(refused),
        **own,
    )


def _upsert_stamp(
    input: KnowledgeUpsertInput, stamp: dict[str, str] | None, *, author: str, drafted_by: str
) -> tuple[KnowledgeUpsertInput, dict[str, str]]:
    """The authorship an upsert stores: `stamp`, else the caller's, with the drafter's agent,
    and for a source worker's turn the sync worker's actor and the subject in its metadata."""
    stamp = dict(stamp) if stamp is not None else authorship(input)
    if drafted_by:
        stamp["agent"] = drafted_by
    if author:
        stamp["actor"] = SYNC_WORKER_ACTOR
        input = input.model_copy(
            update={"metadata": {**input.metadata, "source_worker_subject": author}}
        )
    return input, stamp


def _refuse_upsert_args(
    input: KnowledgeUpsertInput,
    stamp: dict[str, str] | None,
    author: str,
    moved_from: DocumentRow | None,
) -> None:
    """ValueError for in-process arguments `handle_knowledge_upsert` never takes together:
    a `stamp` beside an `author`, or a `moved_from` that is no live document of the
    write's org and namespace."""
    if stamp is not None and author:
        raise ValueError("stamp and author are exclusive")
    if moved_from is not None and (
        not _live_id(moved_from)
        or (moved_from.org, moved_from.namespace) != (input.org, input.namespace)
    ):
        raise ValueError("moved_from names a live document of the write's org and namespace")


def _apart(input: KnowledgeUpsertInput, label: LabelSet) -> KnowledgeUpsertInput:
    """`input` addressed to the derived shadow of its namespace, where a write labelled
    `label` is stored: each `derived_from` entry that names no namespace keeps naming the
    target. A write that sends `replaces` is refused (422): a document stored apart from
    the target retires and marks none of the target's."""
    if input.replaces:
        raise ValidationError(_REPLACES_APART)
    sources = input.derived_from
    if sources is not None:
        sources = [
            s.model_copy(update={"namespace": s.namespace or input.namespace}) for s in sources
        ]
    return input.model_copy(
        update={
            "namespace": write_labels.store_namespace(input.namespace, label),
            "derived_from": sources,
        }
    )


_REPLACES_APART: Final = (
    "replaces is not accepted on a write whose label names another namespace: the "
    "document is served only to readers of this namespace who also read every namespace "
    "it was derived from, so it replaces no document of this one; write it without replaces"
)


@dataclass(frozen=True, slots=True)
class _Labelled:
    """A document write with its label computed: the body to store (in the target's
    derived shadow for a label that names a namespace), the label, where the body is
    stored, and the authorship of a label that holds a person's entry (None for the
    caller's own)."""

    body: KnowledgeUpsertInput
    label: LabelSet
    stored_in: str
    stamp: dict[str, str] | None


def _refs(
    namespace: str, derived_from: Sequence[DerivedFromIn] | None
) -> tuple[write_labels.EvidenceRef, ...]:
    """The documents a write's `derived_from` cites, as label evidence."""
    return tuple(
        write_labels.EvidenceRef("knowledge", d.namespace or namespace, d.source_uri)
        for d in derived_from or ()
    )


async def _labelled(
    ctx: write_labels.WriteContext,
    input: KnowledgeUpsertInput,
    label: LabelSet,
    pair: Pair[DocumentRow],
) -> _Labelled:
    """`input` ready to store under `label` over the address's documents `pair`
    (`source_claims.document_pair`): a label that holds a person's entry makes the document
    that person's (`labels.person_user`), which its answer's `kept_in` names
    (`labels.stored_under`); each document under the other name than the one the write is
    stored under that the caller is served is judged as this write over it
    (`_judge_removed`), so a write stored apart from a protected or mirrored document is
    refused as a write over it is, but a kept write removes none and no write removes a kept
    document (`Pair.others`), and a write that would land on the other side of the address
    under its own name is refused (`labels.refuse_over_other_side`), as is one over a live
    document under that name that the caller is not served and a hold keeps, and, for a
    write stored in the shadow when the caller is served no live document there, one that
    would remove a live document under the target's name that it is not served and a hold
    keeps: over a hidden kept version, which only the shadow stores, every write is refused,
    one that settles or is held as a draft included, so a held one answers alike, before the
    same statements. Both are decided from the target's holds, which every write reads first
    (`_target_holds`), so it sends the statements a write at an empty address sends; a label
    that names a namespace addresses the body to the target's derived shadow (`_apart`,
    which refuses `replaces`), and the label's columns go on the body (`_label_columns`),
    with the documents judged here (`_replaced`): the write stores no weaker class than a
    copied class one of them names for the same text, and text one of them holds under no
    class Loom knows stays copied (`_stored_class`). They are read before the address's
    claim, so a write under the other name between that read and the claim is not among them
    and its class sets no floor. The documents under the other name that the write removes
    and the caller is not served go on the body too (`_unserved_elsewhere`): a hold on one
    of those not decided here, beside a served head, which a write of that head's text
    leaves `unchanged`, or under the shadow's name for a write stored in the target, and a
    hold on one judged here, refuse the write only once it would remove it
    (`_other_name_held`, from `prepare_text`)."""
    stamp = authorship(input)
    if person := await write_labels.person_user(ctx, label, stamp["user_id"]):
        stamp["user_id"] = person
        label = write_labels.stored_under(label, person)
    store_in = write_labels.store_namespace(input.namespace, label)
    held = await _target_holds(input.org, naming.target_of(store_in))
    head = next((d for d in pair.live if d.namespace == store_in), None)
    # A kept document leaves the shared one as it was, and no document removes a kept one.
    elsewhere = pair.others(store_in, kept=write_labels.is_kept(label))
    unserved = tuple(d for d in elsewhere if not pair.admitted((d,)))
    # With no head served in the shadow, where a kept version is stored, every write is
    # refused over a hidden kept version, one that settles or is held as a draft included:
    # so over a held hidden document too. In the target a 422 here says a hold anyway.
    if head is None or not pair.admitted((head,)):
        others = unserved if naming.is_shadow(store_in) else ()
        if any(_covers(held, d) for d in (head, *others) if d is not None):
            raise _row_key_held()
    write_labels.refuse_over_other_side(pair, head, label, document=True)
    served = pair.admitted(elsewhere)
    await _judge_removed(input.org, served, ctx.op.name)
    body = _apart(input, label) if store_in != input.namespace else input.model_copy()
    body._label_columns = write_labels.label_columns(label)
    body._replaced = served
    body._unserved_elsewhere = unserved
    return _Labelled(body, label, store_in, stamp if person else None)


async def _write_labelled(
    op: str, w: _Labelled, *, duplicate_hints: bool, review_route: str = ""
) -> KnowledgeUpsertOutput:
    """Store `w` as `op` stores a labelled write: its label set and removal entries once
    the write is judged and prepared, before anything of it is stored
    (`labels.record_write`); once it is published, the documents its caller is served
    under the other name go (`_supersede_other_name`) when the claim's read found one,
    the read whose documents a hold there refuses the write over
    (`CommitResult.other_name_served`), so whether that step runs depends on no document
    the caller cannot read: one there it is not served went under the write's claim
    (`commit_text`). A stored write is counted (`labels.count_stored`) and leaves one
    audit row with the label's fields and the documents it cites. A write committed but
    not yet published does all of it, its retirement under its own claim (`commit_text`),
    then answers its refusal, or the failure of the links it sent
    (`PublicationPending.unapplied`), which a repeat applies."""
    org, target = w.body.org, naming.target_of(w.body.namespace)

    async def record() -> None:
        await write_labels.record_write(org, target, w.label, actor=writer_actor() or "")

    try:
        out = await handle_knowledge_upsert(
            w.body,
            duplicate_hints=duplicate_hints,
            review_route=review_route,
            stamp=w.stamp,
            before_store=record,
            scope=await label_scope.scope(org, [target]),
        )
    except PublicationPending as e:
        if isinstance(e.answer, CommitResult):
            await _after_labelled(op, w, e.answer.revision)
        if e.unapplied is not None:
            raise e.unapplied from e
        raise
    if out.written or out.outcome == "draft":
        # What the claim's read found under the other name, where a hold refuses the write.
        if out.outcome == "published" and out._other_name_served:
            await _supersede_other_name(org, w.stored_in, w.body.source_uri)
        await _after_labelled(op, w, out.revision)
    return out


async def _after_labelled(op: str, w: _Labelled, revision: int | None) -> None:
    """A labelled write of `op` that stored `revision`, a draft's too, counted and audited
    (`_write_labelled`)."""
    org, target = w.body.org, naming.target_of(w.body.namespace)
    write_labels.count_stored(op, w.label)
    await audit.emit_unawaited(
        event_type=op,
        org=org,
        namespace=target,
        actor=writer_actor("-"),
        subject={
            "source_uri": w.body.source_uri,
            "revision": revision,
            **write_labels.audit_fields(w.label),
            # The stored document's label, which decides who is served this row.
            **audit_label.subject_field(w.body._label_columns, namespace=w.stored_in),
        },
    )


async def handle_knowledge_upsert_op(input: KnowledgeUpsertInput) -> KnowledgeUpsertOutput:
    """knowledge.upsert over the wire: the write's label is computed once, from the
    caller's reads and declarations, before any claim or retry, and stored with the
    document (`_labelled`, `_write_labelled`). A label that names a namespace stores the
    document in the target's derived shadow: its head, claim, rows and effects are the
    shadow's, its review and required suites the target's (`_verdict`,
    `_storable_and_admitted`), and its reply names the target.

    The address has one current document across the namespace and its derived shadow
    (`source_claims.document_pair`, read before the claim, as the label decides where the
    write is stored): the write keeps the label of the document its caller is served, and
    replaces each document under the other name than the one it is stored under. Each of
    those the caller is served is judged first, as this write over it (`_judge_removed`);
    once the write is published, they go (`_supersede_other_name`, which reads them again
    under the claim). A document under the name the write lands in that the caller is not
    served is written over as none, and one under the other name goes, both under the
    write's claim before its row (`commit_text`). The target's legal holds are read beside
    the address's documents (`_target_holds`), whatever the address holds; a hold on a
    document under the other name refuses only a write that goes on to remove it
    (`_other_name_held`): 423 for one the caller is served, 422 `row_key_held` for one it
    is not, which refuses every write stored in the shadow when the caller is served no
    live document there, as a hidden kept version does (`_labelled`). In an org that may
    hold a labelled row the answer carries no store part in its `Server-Timing`
    (`source_claims.document_pair`, `request_work.withhold_store_parts_in`), decided by the
    org alone: the statements it counts and the bytes they read follow the documents at its
    address, read before any refusal, which may be ones its caller is not served. A label
    scope that cannot tell the documents its caller reads from those it does not refuses
    the write before any of them is read (`write_scope`)."""
    # A list past its setting is refused before the label reads each of its sources.
    entry = link_targets.LinkEntry(input.source_uri, input.derived_from, input.replaces)
    link_targets.check_lengths([entry], bulk=False)
    # Refused on the scope alone before any row is read: it may hide rows the caller reads.
    await write_scope(input.org, input.namespace, [input.source_uri])
    ctx = write_labels.WriteContext.current(
        input.org,
        input.namespace,
        KNOWLEDGE_UPSERT,
        user_id=authorship(input)["user_id"],
        requested=input.per_item_outcome,
    )
    # The document the caller is served at the address, under the namespace or its derived
    # shadow: a revision keeps every namespace its text came from, and every item it was
    # drawn from (`labels.with_revised_items`).
    # The target's holds, which `_labelled` decides over, are read beside the documents.
    pair, _ = await asyncio.gather(
        source_claims.document_pair(input.org, input.namespace, input.source_uri),
        _target_holds(input.org, naming.target_of(input.namespace)),
    )
    label = await write_labels.label_for_write(
        ctx,
        write_labels.Declared.of(input, _refs(input.namespace, input.derived_from)),
        replaced=_row_label(pair.served),
    )
    label = await write_labels.with_revised_items(input.org, label, pair.served, ctx=ctx)
    w = await _labelled(ctx, input, label, pair)
    # A write stored apart answers no hint about the shadow's other documents.
    out = await _write_labelled(KNOWLEDGE_UPSERT, w, duplicate_hints=w.stored_in == input.namespace)
    # A write stored in a shadow answers under its target's name.
    shown: KnowledgeUpsertOutput = label_scope.present_answer(out, [w.stored_in])
    return shown.model_copy(update=write_labels.answer_fields(w.label, stored=bool(out.written)))


async def _judge_removed(org: str, docs: Sequence[DocumentRow], route: str) -> None:
    """Judge `route`'s act on each of `docs`, live documents of one address under a target
    or its derived shadow that the act removes and that its caller is served, as an act
    on that document: by the target's rules and the document's own protection and
    repository (`document_rules.judge`, which raises the refusal). A draft is refused
    403 `review_required`: no draft held under one name replaces a document under the
    other."""
    # not served: a write's prior rows; the write serves no text
    for doc in docs:
        target = naming.target_of(doc.namespace)
        verdict = await document_rules.judge(
            route,
            org=org,
            namespace=target,
            uri=doc.source_uri,
            actor=document_rules.review_actor(),
            prior=doc,
        )
        if verdict.decision == "draft":
            raise document_rules.review_required(route, target)


async def _supersede_other_name(org: str, stored_in: str, source_uri: str) -> None:
    """Remove the live document at `source_uri` under the other name than `stored_in`, a
    target or its derived shadow, once a write published its revision under `stored_in`
    over a document there that its caller is served, as the write's claim read it
    (`_write_labelled`): the address has one current document across both names. Under
    the address's claim, the write's own while it holds it (`_retire_beside`), the other
    name's document goes (`_remove_unserved`) when it is older than the head under
    `stored_in`, so a write since under the other name stays and reads resolve the two by
    the served one; one the caller is served is judged, again or, when only the claim's
    read found it, first, from the head read there (`_judge_removed`), and stays when
    refused. A failure is logged and left: the published revision stands. A hold refuses
    the write before its row when the request read it, before the claim or under it
    (`_other_name_held`, `_head_after_removing_unserved`), so one that leaves the document
    here was placed after the write read the holds under its claim."""
    # not served: a write's prior rows; the write serves no text
    target, shadow = naming.key_names(stored_in)
    other = shadow if stored_in == target else target
    try:
        with own_write_reads():
            async with source_claims.claim_or_held(
                org, stored_in, source_uri, wait_s=source_claims.SOURCE_WAIT_S
            ) as held:
                if not held:
                    raise source_claims.busy(source_uri)
                kept, head = await asyncio.gather(
                    documents_repo.get_one(
                        org, stored_in, source_uri, include_superseded=True, own_write=True
                    ),
                    documents_repo.get_one(org, other, source_uri, own_write=True),
                )
                if kept is None or head is None or head.version >= kept.version:
                    return
                scope = await write_labels.with_capped_kept(
                    org, await label_scope.scope(org, [target]), [head]
                )
                if label_rules.on_kept_side(head, scope) or write_labels.unjudged(head, scope):
                    # A person's kept document stays beside the shared one, and so does
                    # one stored since the write judged its address under another set.
                    return
                if label_scope.admits(head, scope):
                    await _judge_removed(org, [head], KNOWLEDGE_UPSERT)
                await _remove_unserved(org, head)
    except STORE_REFUSALS as e:  # a hold or a newer head keeps it, as designed
        log.info("knowledge.upsert: the other name's document was left: %s", error_summary(e))
    except Exception as e:  # noqa: BLE001 — the published revision stands; reads resolve the pair
        log.warning("knowledge.upsert: the other name's document was left: %s", error_summary(e))


async def _upsert_screened(
    input: KnowledgeUpsertInput,
    screened: screening.Screened | None,
    policy: screening.ScreenPolicy | None,
    scope: LabelScope | None,
    *,
    rewrite: bool,
) -> tuple[KnowledgeUpsertInput, screening.Screened]:
    """`input` as an upsert stores it, and its screen: `screened` when the caller already
    screened it, else `screened_body` under `policy` and `scope`, a rewrite with none
    under the policy of the source its tags name (`screening.owner_policy`)."""
    if screened is not None:
        return input, screened
    if policy is None and rewrite:
        policy = await screening.owner_policy(input.org, input.namespace, input.tags)
    return await screened_body(input, policy, scope=scope)


def _on_screen(
    screened: screening.Screened,
    hidden: hidden_text.HiddenMarks | None,
    turn_map: TurnMap | None,
    unfurled: unfurl.Sections | None | unfurl.Carry,
) -> tuple[hidden_text.HiddenMarks | None, TurnMap | None, unfurl.Sections | None | unfurl.Carry]:
    """An upsert's hidden passages, turn map and quoted sections, sent over the text it
    received, carried onto the text the screen left (`screened`). Sections left out stay
    left out: `prepare_text` then carries the head's."""
    if unfurled is not unfurl.CARRY:
        unfurled = on_screened_text(unfurled, screened)
    return screened.remapped(hidden), screened.turn_map(turn_map), unfurled


async def handle_knowledge_upsert(
    input: KnowledgeUpsertInput,
    *,
    read_version: int | None = None,
    permissions: access_list.AccessList = access_list.UNREAD,
    commit_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    author: str = "",
    duplicate_hints: bool = True,
    review_route: str = "",
    hidden: hidden_text.HiddenMarks | None = None,
    turn_map: TurnMap | None = None,
    drafted_by: str = "",
    stamp: dict[str, str] | None = None,
    carry_original: bool = True,
    moved_from: DocumentRow | None = None,
    embed_path: ReusePath = "upsert",
    reuse_vectors: bool = True,
    screen_policy: screening.ScreenPolicy | None = None,
    screened: screening.Screened | None = None,
    rewrite: bool = False,
    author_kind: str | None = None,
    before_store: Callable[[], Awaitable[None]] | None = None,
    scope: LabelScope | None = None,
    stored_original: Original | None = None,
    unfurled: unfurl.Sections | None | unfurl.Carry = unfurl.CARRY,
) -> KnowledgeUpsertOutput:
    """Insert new chunks for `source_uri` and supersede the previous chunks, which no
    search returns (`knowledge.get` reads a superseded version with `include_superseded=true`).

    Dedup is warn-don't-block: a canonical sha256 over content+title and over each chunk
    surfaces `duplicate_of_uri` (a live doc under a different `source_uri` with the same doc
    hash) and `duplicate_chunk_count` (newly-inserted chunks whose hash already lives under
    a different source_uri).

    The write is chunked and embedded first (`prepare_text`), then stored under the
    source's claim over the head read there (`commit_text`). With `expected_revision` it
    stores nothing when the document already holds what it sends (`unchanged`) or its
    live revision is another (`conflict`).

    `read_version`: the version an in-process caller built `input` from (a reindex, a
    rechunk); a source written since refuses the write under either authority
    (HeadMoved, 409), so the caller's copy never replaces a newer write.

    `permissions`: a mirrored document's permission list, for the sync's turn to pass;
    never a field of the op, so no request writes one.

    `commit_guard`: an internal source authority check held through storage writes,
    reacquired after embedding so a retired connection cannot publish late content.

    `author`: the worker subject whose proved turn of an assigned source uploads the
    document, for `source_worker_turns` alone to pass; never a field of the op, so no other
    request writes as the sync worker. The row's actor is then `SYNC_WORKER_ACTOR`, whatever
    the token, and its metadata names the subject (`source_worker_subject`).

    `duplicate_hints`: false for a sync write, whose answer no caller reads: it runs
    neither read over the namespace's hashes and answers no hint, so its reads do not
    grow with what other writers stored there. Never a field of the op.

    `review_route`: the internal route (`document_review.ROUTES`) an in-process writer's
    review judges the write as; '' judges it as `knowledge.upsert`. Never a field of the op.

    `hidden`: the hidden passages an extraction marked in `input.content`, for the source
    sync and an instance import to pass, counted once stored; None keeps the head's when
    the text is the same. Never a field of the op.

    `turn_map`: the turn map of a meeting or chat item the source sync writes
    (`discussion_writes.write_item`), which its windows snap to, stored after the row at
    the revision it lands as; None carries the head's when the text is the same. Never a
    field of the op.

    `drafted_by`: the agent an in-process drafter stamps on what it writes
    (`drafts.CODE_DRAFT_AGENT` for `code_drafts.write_code_draft`), whatever the token's
    agent; the actor stays the caller's. Never a field of the op, so no request sets it.

    `stamp`: the authorship an in-process rewrite (a speaker erasure's, as `process:erasure`
    with the head's identity) or a write whose label names a person (as that person) stores;
    None stamps the caller's (`authorship`). Only `rewrite` keeps the head's kind and, over
    the head's own text, its known class; else it stores the stricter of the stamp's class
    and the head's (`_stored_class`). Never a field of the op, and refused beside `author`.

    `carry_original`: false for a speaker erasure's rewrite, whose new version serves no
    original download (the head's bytes hold the removed turns). `stored_original`: a
    source worker's verified claim upload (`prepare_text`). Neither is a field of the op.

    `moved_from`: the live document of the same org and namespace this write replaces
    under another address, for the repository documents leg to pass: the write holds
    that address with its own as one claim (503 `source_busy` when another write holds
    either), and a write at an address that holds no live document reads it again under
    the claim and stores the sticky columns (`STICKY_COLUMNS`) it then holds, none when
    it is no longer a live document of the same writer, and a live document at the
    address keeps its own. The caller leaves out a document that was under legal hold, or
    that an erasure waited on, when it read the namespace's holds, and sends no `hidden`.
    Never a field of the op, so no request copies another document's settings.

    `embed_path`: the write path an in-process writer embeds as (`vector_reuse.ReusePath`,
    a metric label). `reuse_vectors`: false for a writer that must embed its text again
    whatever its chunks hold; by default a window whose embedding input the namespace's
    live chunks hold under the same model keeps that vector. Neither is a field of the op.

    `screen_policy`: the secret policy of the source a sync or a source worker writes for
    (`screening.policy_for`); None applies the deployment default. The text, title and
    description are screened before anything else reads them (`screened_body`), and
    `hidden`, `turn_map` and `unfurled` (as `prepare_text`'s, over the text received) are
    carried onto the screened text (`_on_screen`). `screened`: the screen a caller already
    ran, whose text, title and description `input` sends (a source worker's put hashes what
    the write stores). `rewrite`: an internal rewrite of a stored document (a speaker
    erasure's, a rechunk's, a reindex's, an instance import's), screened with no
    `screen_policy` under that of the source its tags name, where a refuse policy masks
    (`screening.owner_policy`). `author_kind`: a sync item's kind ('' for a worker's), else
    the writer's; a rewrite keeps the head's. `before_store`: run right before anything of a
    judged and prepared write is stored (a labelled write's label state), so a refused write
    leaves none. `scope`: the request's label scope of the target; a document at the address
    it does not admit is written over as none (`commit_text`). Before any row is read, a
    scope that cannot tell those documents apart refuses the write (`refuse_unjudged`), and
    the target's holds are read whatever the address holds (`_target_holds`), as a labelled
    write reads them beside the address, so a document the caller is not served costs no
    statement an empty address does not. None is a field of the op."""
    _refuse_upsert_args(input, stamp, author, moved_from)
    if scope is not None:
        refuse_unjudged(scope)
        await _target_holds(input.org, naming.target_of(input.namespace))
    input = input.model_copy(update={"metadata": folded_metadata(input)})
    input, refused = _with_decisions(input)
    stated = "" if author and author_kind is None else author_kind  # a worker's item: none
    input, stamp = _upsert_stamp(input, stamp, author=author, drafted_by=drafted_by)
    embedder = await chunk_embedder()
    writer_kind = await writer_author_kind(stamp, stated)
    input = await _building_on_draft(input, stamp)
    input, screened = await _upsert_screened(input, screened, screen_policy, scope, rewrite=rewrite)
    hidden, turn_map, unfurled = _on_screen(screened, hidden, turn_map, unfurled)
    carry_original = carry_original and not screened.drop_original
    org, ns, uri = input.org, input.namespace, input.source_uri
    links = await link_targets.resolve(
        org, ns, uri, derived_from=input.derived_from, replaces=input.replaces, tags=input.tags
    )
    p = await prepare_text(
        input,
        route="knowledge.upsert",
        embedder=embedder,
        stamp=stamp,
        commit_guard=commit_guard,
        permissions=permissions,
        review_route=review_route,
        hidden=hidden,
        links=links,
        carry_original=carry_original,
        turn_map=turn_map,
        embed_path=embed_path,
        reuse_vectors=reuse_vectors,
        screened=screened,
        keep_kind=rewrite,
        writer_kind=writer_kind,
        scope=scope,
        stored_original=stored_original,
        unfurled=unfurled,
    )
    duplicate_of_uri, superseded_count = await _prior_counts(input, p, duplicate_hints, scope)
    if isinstance(p, PreparedText) and before_store is not None:
        await before_store()
    r = await _commit_or_rebuild(
        p,
        input,
        links,
        route="knowledge.upsert",
        stamp=stamp,
        writer_kind=writer_kind,
        review_route=review_route,
        read_version=read_version,
        commit_guard=commit_guard,
        turn_map=turn_map,
        moved_from=moved_from,
        scope=scope,
    )
    if isinstance(r, drafts.DraftStored):
        return await _drafted(KnowledgeUpsertOutput, input, r, refused=refused, chunks_superseded=0)
    if not isinstance(r, CommitResult):
        return await _unstored(
            KnowledgeUpsertOutput,
            input,
            r,
            refused=refused,
            actor=stamp["actor"],
            chunks_superseded=0,
        )
    assert isinstance(p, PreparedText)  # a commit came from a prepared write
    await _retire_overtaken(org, ns, {uri: r.version}, p.now, p.embedder.model_name)
    return await _published(
        input,
        p,
        r,
        refused,
        duplicate_of_uri=duplicate_of_uri,
        duplicate_chunk_count=await _duplicate_chunks(input, r) if duplicate_hints else 0,
        superseded=superseded_count,
        actor=stamp["actor"],
    )


async def _published(
    input: KnowledgeUpsertInput,
    p: PreparedText,
    r: CommitResult,
    refused: Sequence[Refused],
    *,
    duplicate_of_uri: str,
    duplicate_chunk_count: int,
    superseded: int,
    actor: str,
) -> KnowledgeUpsertOutput:
    """The answer of a `knowledge.upsert` of `input` that published `r`, prepared as `p`:
    its duplicate hints (`duplicate_of_uri`, the document of the same text under another
    address, and `duplicate_chunk_count`, how many of its chunks another address holds),
    the `superseded` chunk count, and the warnings of its effects and of the `refused`
    decision items, by `actor`. It carries
    whether the claim's read found a served document under the other name, which the
    labelled write retires (`CommitResult.other_name_served`), off the wire."""
    out = KnowledgeUpsertOutput(
        doc_id=r.doc_id,
        chunks_created=len(r.chunk_hashes),
        chunks_superseded=superseded,
        embedding_model=p.embedder.model_name,
        embedding_dim=p.embedder.dim,
        duplicate_of_uri=duplicate_of_uri,
        duplicate_chunk_count=duplicate_chunk_count,
        namespace=input.namespace,
        source_uri=input.source_uri,
        outcome="published",
        revision=r.revision,
        written=True,
        anchor_warnings=document_effects.warnings_out(r.anchors),
        properties_skipped=r.anchors.properties_skipped,
        link_warnings=document_effects.link_warnings_out(r.anchors),
        decision_warnings=await _decision_warnings(input, refused, r.anchors, actor),
        marks_cleared=r.anchors.marks_cleared,
        marks_open=r.anchors.marks_open,
        note=mark_notes.warnings_note(r.anchors.warnings),
    )
    out._other_name_served = r.other_name_served
    return out


async def _duplicate_chunks(input: KnowledgeUpsertInput, r: CommitResult) -> int:
    """How many of the chunks a write stored a live chunk under another address also holds:
    the duplicate hint of its answer."""
    return await knowledge_repo.count_matching_chunk_hashes(
        input.org, input.namespace, r.chunk_hashes, excluding_source_uri=input.source_uri
    )


async def handle_knowledge_add(input: KnowledgeAddInput) -> KnowledgeAddOutput:
    """Store a document's text: chunked and embedded first (`prepare_text`), then stored
    under the source's claim over the head read there (`commit_text`); with
    `expected_revision`, only over that live revision. An earlier version at the
    address is retired, as an upsert retires it. The caller's label scope of the target,
    built once before any row is read and refused where it cannot tell the rows its
    caller reads from those it does not (`write_scope`), decides over the head before the
    claim and under it (`_seen`, `_seen_under_claim`: one the request is not served is
    written over as none), and the screen reads the decisions on its held values under
    it. The target's holds are read
    once before the claim whatever the address holds (`_target_holds`), as
    `knowledge.upsert` reads them over the wire: a head the request is not served is
    checked against them (`_holds_kept`), and a read sent only then would tell the caller
    it is there. In an org that may hold a labelled row the answer carries no store part
    in its `Server-Timing`, nor the ledger row its statement figures
    (`request_work.withhold_store_parts_in`), decided by the org before any read or
    refusal, as knowledge.upsert's: the reads of the address take the documents there,
    served or not, and their rows and bytes follow them."""
    await request_work.withhold_store_parts_in(input.org)
    target = naming.target_of(input.namespace)
    scope = await write_scope(input.org, input.namespace, [input.source_uri])
    input = input.model_copy(update={"metadata": folded_metadata(input)})
    input, refused = _with_decisions(input)
    stamp = authorship(input)
    embedder = await chunk_embedder()
    writer_kind = await writer_author_kind(stamp)
    input = await _building_on_draft(input, stamp)
    await _target_holds(input.org, target)
    input, screened = await screened_body(input, scope=scope)
    org, ns, uri = input.org, input.namespace, input.source_uri
    links = await link_targets.resolve(
        org, ns, uri, derived_from=input.derived_from, replaces=input.replaces, tags=input.tags
    )
    p = await prepare_text(
        input,
        route="knowledge.add",
        embedder=embedder,
        stamp=stamp,
        links=links,
        carry_original=not screened.drop_original,
        screened=screened,
        writer_kind=writer_kind,
        scope=scope,
    )
    try:
        r = await _commit_or_rebuild(
            p,
            input,
            links,
            route="knowledge.add",
            stamp=stamp,
            writer_kind=writer_kind,
            scope=scope,
        )
    except PublicationPending as e:  # the sent links that failed, which a repeat applies, first
        if e.unapplied is not None:
            raise e.unapplied from e
        raise
    if isinstance(r, drafts.DraftStored):
        return await _drafted(KnowledgeAddOutput, input, r, refused=refused)
    if not isinstance(r, CommitResult):
        return await _unstored(KnowledgeAddOutput, input, r, refused=refused, actor=stamp["actor"])
    assert isinstance(p, PreparedText)  # a commit came from a prepared write
    await _retire_overtaken(org, ns, {uri: r.version}, p.now, p.embedder.model_name)
    return KnowledgeAddOutput(
        doc_id=r.doc_id,
        chunks_created=len(r.chunk_hashes),
        embedding_model=p.embedder.model_name,
        embedding_dim=p.embedder.dim,
        namespace=ns,
        source_uri=uri,
        outcome="published",
        revision=r.revision,
        written=True,
        anchor_warnings=document_effects.warnings_out(r.anchors),
        properties_skipped=r.anchors.properties_skipped,
        link_warnings=document_effects.link_warnings_out(r.anchors),
        decision_warnings=await _decision_warnings(input, refused, r.anchors, stamp["actor"]),
        marks_cleared=r.anchors.marks_cleared,
        marks_open=r.anchors.marks_open,
        note=mark_notes.warnings_note(r.anchors.warnings),
    )


# ============================================================
# knowledge.delete — per-(namespace, source_uri) soft-delete
# ============================================================


async def handle_knowledge_delete(
    input: KnowledgeDeleteInput, *, review_route: str = "knowledge.delete"
) -> KnowledgeDeleteOutput:
    """Tombstone a live document, chunks or none; its publication retires the older chunk
    versions, and once its row is in the ones a write stored after that retirement go
    too, and are counted (`_retire_late_chunks`). A source with no document row has its
    chunks older than the orphan age retired (`_retire_orphans`), and answers how many.
    deleted=False for a source with nothing, one with no document row whose chunks are
    all younger than the orphan age, one already deleted with no active chunks, or none
    up to its tombstone (a newer ingest's still to commit; only its leftover datasets
    go), or one a write that takes no claim wrote again meanwhile (`_retire_leftovers`);
    an already-deleted source with leftover chunks has them retired up to its tombstone
    and answers deleted=True when any were.
    The delete holds the source's claim from its first read to its last retirement, and
    every read is sequentially consistent, as a restore's are, so a delete right after a
    write sees it on any replica. Under the Postgres authority the document read is not:
    the source's head answers for the caller's own write (`own_write` of
    `documents.get_many_by_uris`). With `expected_revision` a live document at another
    revision is kept and answered as a `conflict`. An agent's delete of a protected
    document is refused (423); `review_route` is the internal route
    (`document_review.ROUTES`) an in-process deleter is judged as. Never a field of the op.
    A live source's schema card is deleted by its cards writer alone (`LIVE_CARD_LOCKED`).
    A label scope that cannot tell the documents its caller reads from those it does not
    refuses the delete before any row is read (`write_scope`, 503
    `label_state_unavailable`): under it a document the caller reads would be removed as
    one it is not served, past its protection, and answered as a missing one.

    The address is one document across the namespace and its derived shadow
    (`source_claims.document_pair`): the delete acts on the one the caller is served,
    judged by the namespace's rules wherever it is stored, then removes the other name's
    (`_remove_unserved`) unless it kept the served one (a `conflict`). Another document
    the caller is served there is judged first, as the delete of it (`_judge_removed`),
    so a protected one refuses the call, and one left once the served one is deleted
    fails it, since reads would serve it next: a hold placed since the check (423),
    holds that cannot be read (503), a head that moved, or one ClickHouse does not hold
    (409). With none served it runs as for a missing document, where a head under the
    namespace that the caller is not served, live or deleted, reads as none and holds the
    address's chunks (`_delete`): the namespace's orphan chunks at the address go only when
    no such head holds them. Once the delete's own steps answered, or its tombstone
    committed with its publication owed (PublicationPending, raised after), still under the
    claim and before the answer goes out, it removes the documents the caller is not
    served, unless it kept the served one: each as private work (`_remove_hidden`), a hold
    on it keeping it and a failure logged and leaving it, then the other name's it reads
    (`_remove_rest`). So the answer, the audit row and every figure the request counts
    are those of the same delete with none of the first; only its time grows: by
    the removals and, under Postgres, by the confirm reads of a head in its state
    (`documents._confirm`, uncounted). A head the caller is not served that a writer taking
    no claim stored since the address was read is left, and the delete runs as for no
    document there: it answers as none and removes the other name's document. The
    namespace's legal holds cover the address under both names. They are checked before the
    claim on the address and the namespace's own head, read through the request's label
    scope, so a head the caller is not served reads as none and no refusal says more of it
    than of none; a served document under the shadow, deleted or removed with the one
    deleted, is checked again under the claim on its own source tags.
    """
    require_live_card_writer(input.source_uri, writer_actor())
    org, uri = input.org, input.source_uri
    scope = await write_scope(org, input.namespace, [uri])
    await legal_holds.assert_not_held(org, input.namespace, [uri], verb="delete", scope=scope)
    with own_write_reads():
        async with source_claims.holding_source(org, input.namespace, uri):
            pair = await source_claims.document_pair(org, input.namespace, uri)
            served = pair.served
            rest = _rest_of(pair)
            stored_in = input.namespace
            if served is not None:
                # The check before the claim read the target's head alone. A served document
                # under the shadow, deleted or removed with the one deleted, is checked on
                # its own source tags too: a removed one a hold kept would be served next.
                shadowed = [d for d in (served, *rest.admitted) if d.namespace != input.namespace]
                if shadowed:
                    names = {uri: frozenset(n for d in shadowed for n in source_names_of(d.tags))}
                    await legal_holds.assert_not_held(
                        org, input.namespace, [uri], verb="delete", prior_names=names, scope=scope
                    )
                await _judge_removed(org, rest.admitted, review_route)
                stored_in = served.namespace
            try:
                out = await _delete(input, review_route, stored_in, scope=scope)
            except PublicationPending:
                # Committed, its publication owed: the rest of the address goes as once the
                # delete answered, or reads would serve it once the tombstone is published.
                await _remove_rest(org, rest)
                raise
            if out.outcome != "conflict":
                await _remove_rest(org, rest)
            return out


class _Rest(NamedTuple):
    """What a delete of an address removes beside the document it deletes (`_rest_of`)."""

    admitted: tuple[DocumentRow, ...]  # the other name's the caller's labels admit
    hidden: tuple[DocumentRow, ...]  # those the caller is not served


def _rest_of(pair: Pair[DocumentRow]) -> _Rest:
    """What `knowledge.delete` and `knowledge.bulk_delete` remove at the address of `pair`,
    its live documents as the caller's label scope splits them, beside the document they
    delete: with one served, the other name's that the caller's labels admit, which reads
    would serve next, judged as the delete of each (`Pair.admitted`); and every one the
    caller is not served (`Pair.unserved`), at an address served none too. None beside a
    person's kept version the caller is served, and never a kept-side version
    (`Pair.others`)."""
    if pair.serves_kept:
        return _Rest((), ())
    served = pair.served
    admitted = pair.admitted(pair.others(served.namespace)) if served is not None else ()
    return _Rest(admitted, pair.unserved())


async def _remove_rest(org: str, rest: _Rest) -> None:
    """What `knowledge.delete` removes of an address once its own steps decided its answer
    (or committed with its publication owed), under the address's claim and before the
    answer goes out (`_rest_of`): the documents its caller is not served, as private work
    (`_remove_hidden`), a failure over one staying out of the answer; then the other
    name's its labels admit, a failure over one failing the call, since reads would serve
    it next (`_remove_unserved`)."""
    await _remove_hidden(org, rest.hidden)
    for doc in rest.admitted:
        await _remove_unserved(org, doc)


async def _remove_hidden(org: str, docs: Sequence[DocumentRow]) -> None:
    """`_remove_unserved` of `docs`, documents a delete's caller is not served, each on its
    own, once the delete's own steps decided its answer, under the address's claim and
    before the answer goes out, as private work (`labels.remove_unserved`), so the delete
    sends and counts what it does over none of them: a failure leaves the document and is
    logged for the operator from no request, never raised, since an error would tell the
    caller the address holds a document it cannot read. What stays goes with the next
    delete or write of the address; reads resolve the two names by the served one."""
    for doc in docs:
        await write_labels.remove_unserved(
            "knowledge.delete", 1, partial(_remove_unserved, org, doc)
        )


async def _remove_unserved(org: str, doc: DocumentRow, *, held: HeldSet | None = None) -> None:
    """Delete `doc`, a live document at an address under a target or its derived shadow
    that a write or delete of the address leaves behind (under the other name than the one
    it acted on, or not served to its caller), under the address's claim, which the caller
    holds: unjudged, and named in no answer, webhook, count or audit row's label
    (`audit_label.unnoted`), as a delete removes a version it does not serve. One erased
    since its read is gone. One that stays raises: LegalHoldError (423) for a legal hold on
    it, HoldsUnreadableError (503) for unread holds, HeadMoved (409) for a head moved since
    its read, its subclass HeadUnpublished for a head ClickHouse does not hold, and any
    other failure as raised. A caller that may leave the document catches
    `STORE_REFUSALS`: reads resolve the two names by the served one. `held`: the holds of
    the document's target as the caller read them under the claim, read here without."""
    # not served: a write's prior rows; the write serves no text
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        # No audit row of the request takes the label of a document left behind.
        with audit_label.unnoted():
            await _remove_document(org, doc, now, held=held)
    except DocumentErased:
        pass  # gone with its erasure


async def _remove_document(
    org: str, doc: DocumentRow, now: datetime, *, held: HeldSet | None = None
) -> None:
    """One document of `_remove_unserved`, refused as the store refuses a tombstone
    (`STORE_REFUSALS`), and before anything is written when a hold of its target covers
    it, by its address or its own source tags (`_covers`), or those holds cannot be read:
    the target's holds cover a document under either name. `held`, the caller's read of
    them under the claim, is not read again."""
    target = naming.target_of(doc.namespace)
    if held is None:
        held = await _holds_for_delete(org, target)
    if _covers(held, doc):
        raise LegalHoldError(
            "A namespace admin has preserved this document, so it can't be deleted or moved now.",
            namespace=target,
            source_uri=doc.source_uri,
            held=[doc.source_uri],
            held_count=1,
        )
    active = await knowledge_repo.count_active_for_doc(org, doc.namespace, doc.source_uri)
    address = KnowledgeDeleteInput(org=org, namespace=target, source_uri=doc.source_uri)
    try:
        async with _removal("knowledge.delete", org, doc.namespace, [doc.source_uri]):
            # A live document deleted unguarded: neither path that names a head runs.
            await _delete_found(address, doc.namespace, doc, active, now, scope=None)
    except PublicationPending:
        pass  # committed: the lanes publish it


async def _holds_for_delete(org: str, target: str) -> HeldSet:
    """What `target`'s active holds cover, read under a delete's claims for the documents
    it removes beside the one it deletes: 503 HOLDS_UNREADABLE, worded as a delete's own
    hold check, when they cannot be read."""
    try:
        return await legal_holds.held_set(org, target)
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("delete")) from e


# What the document store raises when it refuses a tombstone before it writes anything: a
# head that moved since its read, an erasure of the document, an unfinished erasure that
# may reach the namespace (`ErasureUnfinished`), a legal hold placed since the call's
# check, or holds it could not read. Such a removal removed nothing, so its governance
# record, which the store writes only once its refusals passed, is dropped
# (`removed_nothing`), and a move that met it takes its copy back.
STORE_REFUSALS: Final = (
    HeadMoved,
    DocumentErased,
    ErasureUnfinished,
    LegalHoldError,
    HoldsUnreadableError,
)


@asynccontextmanager
async def _removal(path: str, org: str, namespace: str, uris: list[str]) -> AsyncIterator[None]:
    """The governance removal of the sources at `uris`, named by their address hashes (a
    record per page of them), filed under `namespace`'s target, the name the caller asked
    for whichever name the documents are stored under. The document store writes its
    records with the tombstone, once its refusals passed: in the head's commit under the
    Postgres authority, right before the write under the ClickHouse one. A removal that
    writes before the tombstone, or makes none, writes them first
    (`governance_journal.record_pending`). An unfinished erasure that may reach the
    namespace refuses before the block (`ErasureUnfinished`), as the store refuses the
    tombstone: a delete that retires chunks before its tombstone records first, and a
    refusal at the tombstone would leave the record of a removal whose documents stayed."""
    await erasure_hold.hold(org, namespace, what="A document delete")
    async with governance_journal.removal(
        path,
        org=org,
        namespace=naming.target_of(namespace),
        body=governance_journal.paged("addresses", [address_sha256(u) for u in uris]),
        actor=writer_actor(),
        at_store_write=True,
    ):
        yield


def _delete_answer(
    doc: DocumentRow | None, *, deleted: bool, chunks: int, cleared: list[MarkRef] | None = None
) -> KnowledgeDeleteOutput:
    """`knowledge.delete`'s answer: `deleted` when it deleted anything, else `unchanged`,
    with the live revision of `doc`, the source's head the delete read last (0 after a
    delete), and the marks its tombstone closed (`cleared`)."""
    outcome: write_outcome.ChangeOutcome = "deleted" if deleted else "unchanged"
    return KnowledgeDeleteOutput(
        deleted=deleted,
        chunks_tombstoned=chunks,
        outcome=outcome,
        revision=0 if deleted else write_outcome.live_of(doc).revision,
        written=write_outcome.written(outcome),
        marks_cleared=cleared or [],
    )


def _delete_conflict(settled: write_outcome.Settled, uri: str) -> KnowledgeDeleteOutput:
    """`knowledge.delete`'s answer for the `conflict` `settled` of `uri`: the live
    revision is not the one it named, or a head above the row it read refused it
    (`_head_conflict`). The document is kept, and the note says when reading it again
    changes nothing (`_unpublished_note`)."""
    return KnowledgeDeleteOutput(
        deleted=False,
        chunks_tombstoned=0,
        outcome="conflict",
        revision=settled.live.revision,
        written=False,
        conflict=True,
        current=settled.current,
        note=_unpublished_note(settled, uri),
    )


async def _delete(
    input: KnowledgeDeleteInput, review_route: str, namespace: str, *, scope: LabelScope
) -> KnowledgeDeleteOutput:
    """The delete of `input`'s address as the document is stored under `namespace`, the
    input's own or its derived shadow, judged by the rules of that namespace's target.
    A head read here, live or deleted, that the request is not served under `scope`, its
    label scope of the target (`_seen`), reads as no document, and so does a tombstone a
    labelled write left when it moved the document into the derived shadow, which the
    request does not read the moved row of (`_moved_away`); the address's chunks there
    read as that head's, not orphans: the delete sends, judges, deletes and answers what it
    does over an address with nothing there, the head check under Postgres included, but for
    the confirm reads the Postgres authority sends for a head in its state
    (`documents._newest_rows`). A live one is the address's document the caller is not
    served, which the caller removes apart once this answered (`_remove_hidden`), or one a
    writer that takes no claim stored since the address was read under both names, which
    stays; a deleted one stays as it is. Under Postgres a head above the row read
    (`_heads_above`), one ClickHouse does not hold, is judged only where no live row is
    served: it refuses the delete when the request may be served it (`_may_serve_head`), and
    otherwise reads as none, so the delete runs over what ClickHouse holds below it as with
    no head there, but for the address's chunks, which it counts and retires none of: they
    may be that head's own at any version, as a metadata edit keeps an older version's and a
    deleted head can leave some below its tombstone, and stay for whoever is served it. Over
    a served live row the tombstone's commit refuses over any head above, one the request is
    not served too (`head_refusal`, or a `conflict` when guarded, whose note says reading
    again changes nothing where that refusal is HeadUnpublished): the address holds one
    head under the name, so the tombstone could land only by replacing that head, which no
    read serves, and answering `deleted` without it would leave the row served."""
    # not served: a write's prior row; the write serves no text
    now = datetime.now(UTC).replace(tzinfo=None)
    org, uri = input.org, input.source_uri

    active = await knowledge_repo.count_active_for_doc(org, namespace, uri)

    # The doc row regardless of chunk count: a doc whose chunks were never embedded still
    # needs its tombstone, or it lingers in the Documents list.
    doc = await documents_repo.get_one(org, namespace, uri, include_superseded=True, own_write=True)
    read = {uri: doc.version if doc else 0}
    seen = (await decided_head(org, namespace, uri, doc, scope, own_write=True)).seen
    if doc is not None and seen is None:
        doc, active = None, 0
    live = write_outcome.live_of(doc)
    if live.exists and (current := write_outcome.guard(input.expected_revision, live)):
        return _delete_conflict(write_outcome.Settled("conflict", live, current), uri)
    above = None if live.exists else (await _heads_above(org, namespace, read)).get(uri)
    if above is not None and _may_serve_head(above, namespace, scope):
        # A head above the row this delete read: nothing of the source is deleted or recorded.
        refusal = await head_refusal(org, namespace, uri)
        if input.expected_revision is None:
            raise refusal
        return _delete_conflict(_head_conflict(live, refusal), uri)
    if above is not None:
        # The address's newest head is one the caller is not served: the chunks there are
        # counted as none, so none is retired.
        active = 0
    if doc is None and active == 0:
        return _delete_answer(doc, deleted=False, chunks=0)
    if doc is not None and doc.superseded_at is None:
        # A document stored in a shadow is judged by its target's rules.
        await document_rules.judge(
            review_route,
            org=org,
            namespace=naming.target_of(namespace),
            uri=uri,
            actor=document_rules.review_actor(),
            prior=doc,
        )
    # Recorded once the source holds something to delete and the delete is allowed: a
    # conflict, a missing source or a refusal writes no record.
    async with _removal("knowledge.delete", org, namespace, [uri]):
        return await _delete_found(input, namespace, doc, active, now, scope=scope)


def _may_serve_head(head: documents_repo.DocumentHead, namespace: str, scope: LabelScope) -> bool:
    """Whether the request may be served `head`, the head above a delete's read of its
    address under `namespace`, as the address's pair would serve it: under the target, by
    its removal entries alone (`label_scope.removals_admit`, which is all the label scope
    judges of a target's row); under a derived shadow always, since a head read so carries
    no label set."""
    if naming.is_shadow(namespace):
        return True
    return label_scope.removals_admit(scope, namespace, head.reach_removed)


async def _delete_found(
    input: KnowledgeDeleteInput,
    namespace: str,
    doc: DocumentRow | None,
    active: int,
    now: datetime,
    *,
    scope: LabelScope | None,
) -> KnowledgeDeleteOutput:
    """`_delete` of a source with a document row or `active` chunks under `namespace`,
    once judged, inside its removal. `scope`: the request's label scope of the target,
    through which the answer names the head read when the tombstone's commit is refused or
    the address was written again meanwhile (`_seen`); None for a document no request is
    served (`_remove_document`), whose removal reaches neither."""
    # not served: a write's prior row; the write serves no text
    org, uri = input.org, input.source_uri
    if doc is None or doc.superseded_at is not None:
        # No tombstone to commit, whose transaction would carry the record: it goes first.
        await governance_journal.record_pending()
    if doc is None:
        # No document, chunks left (a failed write's cleanup that failed too, a crash, a
        # TTL that took the row): those old enough to belong to no write still to commit go.
        old = await _retire_orphans(org, namespace, [uri], now)
        n = old.get(uri, 0)
        return _delete_answer(doc, deleted=n > 0, chunks=n)

    # Re-delete of an already-deleted doc: deleted=False lets callers
    # distinguish a real first delete from a re-ask on something gone.
    if active == 0 and doc.superseded_at is not None:
        # A snapshot an earlier delete could not reach (one an approval wrote as it
        # ran, or one N-1 left) goes now; one catalog read when there is none.
        await datasets_repo.forget_published(org, namespace, {uri: doc.version})
        return _delete_answer(doc, deleted=False, chunks=0)

    cleared: list[MarkRef] = []
    if doc.superseded_at is None:
        # The tombstone retires the chunks once it is the source's head, so a delete
        # that loses the head to another write leaves that write's chunks alone.
        tombstone = documents_repo.version_past(doc.version)
        try:
            await documents_repo.insert_one(
                documents_repo.build_document_row(doc, version=tombstone, superseded_at=now),
                admission=NO_NEW_TEXT,
                over=doc.version,
                retire_older=True,
            )
        except PublicationPending:  # committed: its datasets go now, as on success
            await datasets_repo.forget_published(org, namespace, {uri: doc.version})
            raise
        except STORE_REFUSALS as refused:
            # The tombstone was refused before it wrote anything: no record.
            governance_journal.removed_nothing()
            if not isinstance(refused, HeadMoved):
                raise
            # The commit refused over a head above the row this delete read: say which.
            refusal = await head_refusal(org, namespace, uri)
            if input.expected_revision is None:
                raise refusal from refused
            # A head the caller's labels hide is named as none, as a deleted one is.
            moved = await _settled_after_head_moved(org, namespace, uri, scope=scope)
            return _delete_conflict(_head_conflict(moved.live, refusal), uri)
        effects = await document_effects.after_delete(
            WriteContext.deleted(doc, route="knowledge.delete", actor=writer_actor())
        )
        late = await _retire_late_chunks(org, namespace, {uri: tombstone})
        active += late.get(uri, 0)
        cleared = effects.marks_cleared
    elif active > 0:
        # Counted by what went: a newer write's chunks, still to commit, stay.
        left = await _retire_leftovers(org, namespace, uri)
        if left is None:  # written again meanwhile: nothing of it is deleted
            # A head the caller's labels hide answers as none.
            again = await documents_repo.get_one(org, namespace, uri, own_write=True)
            return _delete_answer(await _seen(again, scope), deleted=False, chunks=0)
        active = left
    # Unserved once the document is gone; deleted without waiting.
    await datasets_repo.forget_published(org, namespace, {uri: doc.version})

    # A re-ask on a deleted source whose only chunks are a newer write's still to commit
    # deleted nothing, as `active == 0` above.
    deleted = doc.superseded_at is None or active > 0
    return _delete_answer(doc, deleted=deleted, chunks=active, cleared=cleared)


# ============================================================
# knowledge.update_metadata — title / description / tags edit
# ============================================================


def _not_found(input: KnowledgeUpdateMetadataInput) -> Exception:
    from fastapi import HTTPException

    return HTTPException(
        status_code=404,
        detail={
            "code": "NOT_FOUND",
            "message": (
                f"no live document with source_uri={input.source_uri!r} "
                f"in {input.org}/{input.namespace}"
            ),
        },
    )


async def _masked_heads(input: KnowledgeUpdateMetadataInput, row: DocumentRow) -> dict[str, str]:
    """The new title and description the edit sends, screened as a write's are: each
    value masked, never held, but one an allow pattern of the source `row` is of
    (`screening.owner_policy`) matches whole; off the event loop, and nothing read when
    the edit sends neither."""
    edited = {"title": input.title, "description": input.description}
    sent = {k: v for k, v in edited.items() if v is not None}
    if not sent:
        return {}
    allow = (await screening.owner_policy(row.org, row.namespace, row.tags)).allow
    return dict(zip(sent, await screening.masked_all(list(sent.values()), allow), strict=True))


def _edits(
    input: KnowledgeUpdateMetadataInput,
    row: DocumentRow,
    heads: Mapping[str, str],
    shield: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """The title, description, tags, automatic-anchor switch, content-check switch and
    protection the edit leaves on `row` (None keeps the stored one; `heads`, the new title
    and description masked by `_masked_heads`; `shield`, the protection columns
    `protection.protection_fields` answered), and whether any changed. A change of a
    sync-written document's `source:*` tags is refused (`_require_source_tags_kept`)."""
    off = row.auto_anchors_off if input.auto_anchors is None else int(not input.auto_anchors)
    check_off = row.check_off if input.check is None else int(not input.check)
    stored = {
        "title": row.title,
        "description": row.description,
        "tags": list(row.tags),
        "auto_anchors_off": row.auto_anchors_off,
        "check_off": row.check_off,
        **protection.columns_of(row),
    }
    edited: dict[str, Any] = {
        **stored,
        **heads,
        "tags": list(row.tags if input.tags is None else input.tags),
        "auto_anchors_off": off,
        "check_off": check_off,
        **(shield or {}),
    }
    _require_source_tags_kept(row, writer_actor(), row.actor, edited["tags"])
    return edited, edited != stored


async def _title_admission(edited: dict[str, Any], row: DocumentRow) -> DocumentAdmission:
    """A changed title is new text under the address, which a required regression suite
    of its target holds; a description or tag edit keeps the head's hash and passes."""
    return await document_gate.require(
        row.org,
        naming.target_of(row.namespace),
        row.source_uri,
        _content_sha256(f"{edited['title']}\n{row.content}"),
    )


def _refuse_ingested_reindex(input: KnowledgeUpdateMetadataInput, row: DocumentRow) -> None:
    """422 for a reindex of an ingested document: its chunks were cut from the extracted
    artifact (keys, lines, blocks), and re-cutting the rendered text would turn it into
    a text document. A synced document a recheck stamped with its job's id keeps its
    text chunks, so the test is the format."""
    if input.reindex and row.format:
        raise ValidationError(
            "this document was ingested from a file: ingest it again (knowledge.ingest)"
            " to re-index it with the new title and description"
        )


@dataclass(frozen=True)
class _Edit:
    """What a metadata edit did under the source's claim."""

    # The document as the claim read it.
    live: DocumentRow
    edited: dict[str, Any]
    changed: bool
    # The version a reindex rewrites over: the edit's new row's, else `live`'s.
    version: int
    # The edit committed and its row is still owed to ClickHouse (Postgres authority).
    pending: PublicationPending | None = None
    # The edit stored nothing: `unchanged`, or a `conflict` with `expected_revision`.
    settled: write_outcome.Settled | None = None
    # What the stored row's effects did to the document's anchors and marks.
    anchors: AnchorOutcome | None = None
    # The call's `confirm`: on a conflict, nothing of the call was written.
    confirmed: marks_confirm.ConfirmPlan | None = None
    # The call's `hidden_visible`, planned over `live`: set only once the edit's row is
    # stored (published or still owed).
    shown: hidden_visible.VisibleEdit | None = None
    # When (monotonic) the source's claim ends that a send without an answer keeps held.
    held_until: float | None = None


async def _shown_plan(
    input: KnowledgeUpdateMetadataInput, live: DocumentRow
) -> hidden_visible.VisibleEdit | None:
    """The call's `hidden_visible` over `live`, planned from the chunks its revision
    serves: nothing is written yet."""
    # not served: the chunks' text is only located in the head's text, to flag them
    if input.hidden_visible is None:
        return None
    chunks = await knowledge_repo.revision_chunks(
        live.org,
        live.namespace,
        live.source_uri,
        revision=live.revision,
        upto_version=live.version,
        content=True,
    )
    return hidden_visible.plan_visible(
        live, input.hidden_visible, chunks, by=writer_actor(), at=naive_utc_now_ms()
    )


async def _store_edit(
    live: DocumentRow,
    row: DocumentInsertRow,
    admission: DocumentAdmission,
    flags: knowledge_repo.ChunkFlags | None,
    *,
    labels: tuple[int, Sequence[str]] | None = None,
) -> None:
    """The edit's row over `live`, under the source's claim, after the revision's chunks
    re-flagged (`flags`) or relabelled (`labels`) at its version when either is set, and
    the datasets of an ingested document carried to it (an ingest's publish and a dataset
    approval take the claim too, so none lands between the carry and the row): the edit
    keeps serving them, and the older versions' chunks are retired when it rechunked.
    Those chunks and datasets go again when the row did not land (`cleanup_unlanded`)."""
    org, ns, uri, version = live.org, live.namespace, live.source_uri, int(row["version"])
    rechunked = flags is not None or labels is not None
    carried = False
    sent = RowSent()
    try:
        if rechunked and not await chunk_writes.copy_revision(
            org,
            ns,
            uri,
            revision=live.revision,
            upto_version=live.version,
            to_namespace=ns,
            to_version=version,
            to_revision=live.revision,
            flags=flags,
            labels=labels,
        ):
            raise BackendUnavailableError(
                "the re-marked chunks did not all land",
                # A relabel is a declassification's (`relabel_in_place`).
                operation="knowledge.update_metadata"
                if labels is None
                else "governance.declassify",
            )
        if live.ingestion_id:
            documents_repo.check_storable([row])  # refused before the datasets are carried
            carried = True  # a carry that fails may have carried some
            await datasets.carry(org, ns, uri, live.version, version)
        with sent.sending():
            await documents_repo.insert_one(
                row,
                admission=admission,
                over=live.version,
                retire_older=rechunked,
                chunked=rechunked,
            )
    except BaseException as e:  # re-raised: what an edit that did not land wrote goes first

        async def undo(gone: list[tuple[str, int]], refusal: BaseException) -> None:
            if rechunked:
                now, model = naive_utc_now_ms(), get_embedder().model_name
                await _drop_own_chunks(org, ns, gone, refusal, now, model)
            if carried:
                await datasets_repo.forget(org, ns, [uri], only=version)

        if rechunked or carried:
            own = [(uri, version)]
            await cleanup_unlanded(org, ns, own, e, sent, undo, name="knowledge.edit.unlanded")
        raise


async def relabel_in_place(live: DocumentRow, label: Mapping[str, Any]) -> bool:
    """Store `live` again with the label columns `label` in its own namespace, its
    revision's chunks relabelled at the new version and the held values (`_relabel_held`)
    and the links, facet values and record it owns after it
    (`item_links_write.relabel_owner`), under the source's claim: a declassified document
    whose label still names a namespace. False, writing nothing,
    when another write has the source's claim, taken without waiting as a move takes its
    claims, or when the head moved since `live` was read. The target's regression suites
    admit the unchanged text first; a document they hold refuses."""
    # not served: a relabel copies rows; it serves no text
    org, ns, uri = live.org, live.namespace, live.source_uri
    async with source_claims.claim_source(org, ns, uri, wait_s=0) as held:
        if not held:
            return False
        heads = await source_claims.heads_under_claim(org, ns, {uri: live})
        now = heads.rows[uri]
        if now is None or now.superseded_at is not None or now.version != live.version:
            return False
        # A row stored in a shadow is held by its target's suites.
        admission = await document_gate.admit(
            org, naming.target_of(ns), [(uri, _content_sha256(f"{now.title}\n{now.content}"))]
        )
        if admission.held:
            raise document_gate.refusal(admission)
        version = documents_repo.version_past(now.version)
        row = documents_repo.build_document_row(now, version=version, **label)
        try:
            await _store_edit(
                now,
                row,
                admission,
                None,
                labels=(int(label["label_set_id"]), list(label["reach_removed"])),
            )
        except PublicationPending:  # committed: the delivery worker publishes it
            pass
        await _relabel_held(now, label)
        await item_links_write.relabel_owner(org, ns, uri, label)
    return True


async def _relabel_held(head: DocumentRow, label: Mapping[str, Any]) -> None:
    """The held rows of `head`, those at its address that carry its label set and no
    removal it lacks, taken to `label`, the label a relabel in place stored it with
    (`held_items.relabel`), so its decisions follow it to its new readers. A failure is
    logged and left: the rows keep the old label, whose decisions the new readers then do
    not read, and the relabelled head stands."""
    try:
        await held_items.relabel(head.org, head.namespace, head.source_uri, was=head, label=label)
    except Exception as e:  # noqa: BLE001 — a relabelled head must not fail on its held rows
        log.warning(
            "held values of a relabelled document in %s keep its old label: %s",
            head.org,
            type(e).__name__,
        )


async def store_edits(
    lives: Sequence[DocumentRow],
    rows: Sequence[DocumentInsertRow],
    admission: DocumentAdmission,
    *,
    route: str,
    actor: str,
) -> None:
    """One namespace's tag rewrites of sync and repository copies, each row over its head
    in `lives` (the same order), under the sources' claims: every revision's chunks copied
    to its row's version with the row's tags first, in one statement, then the rows in one
    insert that retires the older chunk versions, then their effects as `route` by `actor`.
    No text is embedded. No head is an ingested document, whose edit carries its datasets
    (`_store_edit`): the caller leaves one out. The copies of a row that did not land go
    again (`cleanup_unlanded`); a write left to the publication worker
    (`PublicationPending`) runs no effects here."""
    if not rows:
        return
    org, ns = lives[0].org, lives[0].namespace
    moves = [
        knowledge_repo.RevisionMove(
            live.source_uri, live.revision, live.version, int(row["version"]), list(row["tags"])
        )
        for live, row in zip(lives, rows, strict=True)
    ]
    sent = RowSent()
    try:
        if not await chunk_writes.copy_revisions(org, ns, moves):
            raise BackendUnavailableError("the retagged chunks did not all land", operation=route)
        with sent.sending():
            await documents_repo.insert_many(
                list(rows),
                admission=admission,
                over={live.source_uri: live.version for live in lives},
                retire_older={live.source_uri for live in lives},
                chunked=True,
            )
    except BaseException as e:  # re-raised: the copies of rows that did not land go first

        async def undo(gone: list[tuple[str, int]], refusal: BaseException) -> None:
            now, model = naive_utc_now_ms(), get_embedder().model_name
            await _drop_own_chunks(org, ns, gone, refusal, now, model)

        own = [(m.source_uri, m.to_version) for m in moves]
        await cleanup_unlanded(org, ns, own, e, sent, undo, name="knowledge.retag.unlanded")
        raise
    await document_effects.after_publish_many(
        [
            WriteContext.stored(row, route=route, actor=actor, prior=live, answers=False)
            for live, row in zip(lives, rows, strict=True)
        ]
    )


async def _confirm_plan(
    input: KnowledgeUpdateMetadataInput, live: DocumentRow
) -> marks_confirm.ConfirmPlan:
    """The call's `confirm` over `live`, planned: nothing is written yet."""
    actor = acting_actor()
    return await marks_confirm.plan_confirm(
        live,
        [
            marks_confirm.ConfirmEntry(
                i, c.section, c.seen_commit, c.seen_source, c.mark_id, c.seen_decision
            )
            for i, c in enumerate(input.confirm or [])
        ],
        note=input.note,
        actor=actor,
        channel=client_channel.resolve(input.client_channel, actor=actor),
        at=naive_utc_now_ms(),
    )


async def _edit_under_claim(
    input: KnowledgeUpdateMetadataInput,
    existing: DocumentRow,
    masked_heads: Mapping[str, str],
    admission: DocumentAdmission | None,
    links: LinkPlan | None,
) -> _Edit:
    """The edit inside the source's claim, which the caller holds: the document read
    again (404 once nothing is live, 422 for a reindex once an ingest published it), the
    edit made again over it (the source's locks refuse first), settled (`unchanged` with
    nothing to change, reindex or link, then a `conflict` with `expected_revision`), the
    `confirm` planned, and its row stored over it when anything changed, then the
    confirm: a refused or conflicting confirm, or a row the head refuses, writes nothing
    of the call. A row the commit refuses over a head above the one read answers the 409
    `head_refusal` chooses, or with `expected_revision` the `conflict` it marks
    (`_head_conflict`), whose note says that reading again changes nothing where that 409
    is HeadUnpublished, whether or not the request is served that head: the address holds
    one head under the name, so the row could land only by replacing it, and the reads
    that choose take no label scope. `masked_heads`: the new title and description
    `_masked_heads` gave for `existing`, masked again only when the live row names
    another source. `admission`: the suites' answer for the edit of `existing`, read
    again when the document moved since. `links`: the resolved `replaces`, applied to the
    live row when nothing else changed. The edit's row is stored under the name
    `existing` is, the namespace or its derived shadow, judged by the namespace's rules.
    The head read there is one the request's label scope admits (`_seen`): one another
    writer stored since under a label the caller does not read answers as a missing
    document, and a conflict names no such head. An edit not yet published raises its
    refusal with the edit (`pg_lease.answered`), and with the failure of the `replaces`
    or the `confirm` it sent (`_beside`)."""
    held_until = time.monotonic() + source_claims.SOURCE_CLAIM_S
    org, ns, uri = input.org, input.namespace, input.source_uri
    scope = await label_scope.scope(org, [ns])
    heads = await source_claims.heads_under_claim(org, existing.namespace, {uri: existing})
    live = await _seen(heads.rows[uri], scope)
    if live is None or live.superseded_at is not None:
        raise _not_found(input)
    _refuse_ingested_reindex(input, live)
    actor = document_rules.review_actor()
    channel = client_channel.resolve(input.client_channel, actor=actor)
    shield = await protection.protection_fields(
        input, live, actor=actor, channel=channel, at=naive_utc_now_ms()
    )
    if source_name_of(live.tags) != source_name_of(existing.tags):  # other allow patterns
        masked_heads = await _masked_heads(input, live)
    edited, changed = _edits(input, live, masked_heads, shield)
    shown = await _shown_plan(input, live)
    if shown is not None:
        edited |= shown.fields
        changed = changed or bool(shown.fields) or shown.flags is not None
    await legal_holds.assert_tags_kept(
        org, ns, {uri: (live, edited["tags"])}
    )  # a hold placed since
    settled = write_outcome.settle(
        input.expected_revision,
        write_outcome.live_of(live),
        unchanged=not changed and not input.reindex and not input.confirm and links is None,
    )
    if settled is not None:
        return _Edit(live, edited, changed, live.version, settled=settled)
    # A person passes; an agent's edit or confirm of a protected document, or a
    # `replaces` naming one, is refused.
    await document_rules.judge(
        "knowledge.update_metadata",
        org=org,
        namespace=ns,
        uri=uri,
        actor=actor,
        prior=live,
        confirm=bool(input.confirm),
        links=links,
    )
    if changed and (admission is None or uri in heads.moved):
        admission = await _title_admission(edited, live)  # refused before the confirm
    confirmed = await _confirm_plan(input, live) if input.confirm else None
    conflict = confirmed is not None and confirmed.conflict
    if not changed or conflict:
        # no row: no version piles up for an applied edit, and a conflicting confirm
        # writes nothing of the call (`apply` skips its plan)
        await marks_confirm.apply(confirmed)
        anchors = None
        if links is not None and not conflict:  # after the confirm: the effects read marks
            anchors = await _relinked(input, live, links)
        return _Edit(live, edited, changed, live.version, anchors=anchors, confirmed=confirmed)
    assert admission is not None  # read above for every changed edit
    version = documents_repo.version_past(live.version)
    row = documents_repo.build_document_row(live, version=version, **edited)
    pending: PublicationPending | None = None
    try:
        await _store_edit(live, row, admission, shown.flags if shown else None)
    except PublicationPending as e:  # committed: all that follows the row still runs
        pending = e
    except HeadMoved as refused:  # neither the row nor the confirm is written
        settled = await _refused_edit_conflict(input, live.namespace, refused, scope)
        return _Edit(live, edited, changed, live.version, settled=settled)
    if pending is None:  # stored: its audit rows come before any effect can fail
        await _audit_edit(input, live, edited, shown)
    # Before the effects, which read the marks it closes.
    await _beside(pending, marks_confirm.apply(confirmed), uri if confirmed else "")
    ctx = WriteContext.stored(
        row,
        route="knowledge.update_metadata",
        actor=writer_actor(),
        prior=live,
        client_channel=input.client_channel,
        links=links,
    )
    anchors = await _beside(pending, document_effects.after_publish(ctx), _linked([ctx]))
    return answered(
        _Edit(
            live,
            edited,
            changed,
            version,
            pending,
            anchors=anchors,
            confirmed=confirmed,
            shown=shown,
            held_until=held_until if rmt_carry.unanswered_claim_writes() else None,
        ),
        pending,
    )


async def _refused_edit_conflict(
    input: KnowledgeUpdateMetadataInput,
    namespace: str,
    refused: HeadMoved,
    scope: LabelScope | None,
) -> write_outcome.Settled:
    """The answer of an edit of `input` whose row, stored under `namespace`, the commit
    refused (`refused`) over a head above the row the edit read: the 409 `head_refusal`
    chooses, raised, or with `expected_revision` the `conflict` it marks
    (`_head_conflict`), naming the head read now as `scope` sees it."""
    org, uri = input.org, input.source_uri
    refusal = await head_refusal(org, namespace, uri)
    if input.expected_revision is None:
        raise refusal from refused
    moved = await _settled_after_head_moved(org, namespace, uri, scope=scope)
    return _head_conflict(moved.live, refusal)


async def _audit_edit(
    input: KnowledgeUpdateMetadataInput,
    live: DocumentRow,
    edited: Mapping[str, Any],
    shown: hidden_visible.VisibleEdit | None,
) -> None:
    """The audit rows of a stored edit of `live`: its change of the protection, and of a
    person's choice of hidden passages. An edit not yet published writes them once it left
    the claim, whose time its commit may have used up."""
    if bool(edited["protected_by"]) != bool(live.protected_by):
        actor = document_rules.review_actor()
        await audit.emit(
            "knowledge.protection",
            org=input.org,
            namespace=input.namespace,
            actor=actor,
            subject={
                "source_uri": input.source_uri,
                "from": bool(live.protected_by),
                "to": bool(edited["protected_by"]),
                "channel": client_channel.resolve(input.client_channel, actor=actor),
                **audit_label.subject_field(live),
            },
        )
    await _audit_shown(input, live, shown)


async def _audit_shown(
    input: KnowledgeUpdateMetadataInput, live: DocumentRow, shown: hidden_visible.VisibleEdit | None
) -> None:
    """The audit row of a stored edit that changed a person's choice of hidden passages:
    hashes, never text."""
    if shown is None or not shown.fields:
        return
    await audit.emit(
        "knowledge.hidden_visible",
        org=live.org,
        namespace=naming.target_of(live.namespace),
        actor=writer_actor(),
        subject={
            **audit_label.subject_field(live),
            "source_uri": live.source_uri,
            "revision": live.revision,
            "visible": list(shown.visible),
            "reviewed": len(shown.fields["hidden_reviewed"]),
            "all_current": input.hidden_visible == "all_current",
        },
    )


async def _relinked(
    input: KnowledgeUpdateMetadataInput, live: DocumentRow, links: LinkPlan
) -> AnchorOutcome:
    """`links` applied to the live row, which the edit leaves as it is (a rebuild)."""
    org, ns, uri = input.org, input.namespace, input.source_uri
    route, actor = "knowledge.update_metadata", writer_actor()
    ctx = WriteContext(org, ns, uri, route, actor, live, live, input.client_channel, links)
    return await document_effects.after_publish(ctx)


async def _reindex(input: KnowledgeUpdateMetadataInput, edit: _Edit) -> KnowledgeUpsertOutput:
    """Re-run upsert with unchanged content but the edited title and description, so each
    chunk's context (embedded and lexically scored) is current: over the version the edit
    left, so a write of the source since refuses it, under the name the document is stored
    under, the namespace or its derived shadow. Outside the edit's claim: the upsert takes
    its own, so an edit whose claim a send without an answer keeps held answers 503 with
    the time left of it, and a repeat reindexes."""
    if edit.held_until is not None:
        left = max(1, math.ceil(edit.held_until - time.monotonic()))
        raise OverloadedError(
            "the metadata was committed; its reindex did not run because a write of the edit"
            " that has no answer yet holds the source: call knowledge.update_metadata with"
            f" reindex=true again in {left} s",
            retry_after_s=left,
            reason="source_busy",
            committed=True,
        )
    upsert_in = KnowledgeUpsertInput(
        org=input.org,
        namespace=edit.live.namespace,
        source_uri=input.source_uri,
        content=edit.live.content,
        title=edit.edited["title"],
        description=edit.edited["description"],
        tags=edit.edited["tags"],
        metadata=(json.loads(edit.live.metadata) if edit.live.metadata else {}),
    )
    # The same text: `knowledge.upsert` keeps its author and the time of its text
    # (`_plan`), and screens it as the stored text it is (`rewrite`), under its source's
    # policy and allow patterns. The edit answers no duplicate hint, so none is read.
    try:
        return await handle_knowledge_upsert(
            upsert_in,
            read_version=edit.version,
            review_route="internal:reindex",
            rewrite=True,
            duplicate_hints=False,
        )
    except HeadMoved:
        if not edit.changed:  # this call wrote nothing
            raise
        # The edit committed (published or still owed): only the reindex was refused.
        raise PreconditionFailedError(
            "the metadata was committed; its reindex was refused because another write"
            " took the source since: call knowledge.update_metadata with reindex=true"
            " again"
        ) from None


def _confirm_conflict(
    edit: _Edit, p: marks_confirm.ConfirmPlan, shown: list[str] | None
) -> KnowledgeUpdateMetadataOutput:
    """`knowledge.update_metadata`'s answer when a confirmed section's code changed again
    since the commit its entry named: nothing of the call was written."""
    live = edit.live
    return KnowledgeUpdateMetadataOutput(
        updated=False,
        title=live.title,
        description=live.description,
        tags=list(live.tags),
        auto_anchors=not live.auto_anchors_off,
        check=not live.check_off,
        outcome="conflict",
        revision=live.revision,
        written=False,
        conflict=True,
        current=write_outcome.live_of(live).current(),
        marks_open=p.still_open,
        confirm_results=_confirm_results(p),
        note=p.moved_on,
        hidden_visible=shown,
        **_protection_of(live),
    )


def _confirm_results(p: marks_confirm.ConfirmPlan | None) -> list[ConfirmResultOut]:
    return [ConfirmResultOut(**asdict(r)) for r in p.results] if p is not None else []


def _visible_answer(input: KnowledgeUpdateMetadataInput, edit: _Edit) -> list[str] | None:
    """The answer's `hidden_visible` whenever the call sent it, as a server that applied
    the field always answers it (`APPLIED_FIELDS`): the passages served after the call,
    the edit's choice when its row was stored, else the one `live` holds."""
    if input.hidden_visible is None:
        return None
    return list(edit.shown.visible if edit.shown is not None else edit.live.hidden_visible)


def _metadata_settled(
    live: DocumentRow, settled: write_outcome.Settled, shown: list[str] | None
) -> KnowledgeUpdateMetadataOutput:
    """`knowledge.update_metadata`'s answer when it stored nothing: the document `live`,
    as the claim read it, and for a `conflict` the note that says when reading it again
    changes nothing (`_unpublished_note`)."""
    return KnowledgeUpdateMetadataOutput(
        updated=False,
        title=live.title,
        description=live.description,
        tags=list(live.tags),
        auto_anchors=not live.auto_anchors_off,
        check=not live.check_off,
        chunks_reindexed=0,
        outcome=settled.outcome,
        revision=settled.live.revision,
        written=False,
        conflict=settled.current is not None,
        current=settled.current,
        note=_unpublished_note(settled, live.source_uri),
        hidden_visible=shown,
        **_protection_of(live),
    )


def _protection_of(row: DocumentRow) -> dict[str, Any]:
    """The protection fields of an update_metadata answer that left `row` as it is."""
    return {
        "protected": bool(row.protected_by),
        "protected_by": row.protected_by,
        "protected_at": row.protected_at,
    }


async def handle_knowledge_update_metadata(
    input: KnowledgeUpdateMetadataInput,
) -> KnowledgeUpdateMetadataOutput:
    """Update doc-level metadata without touching chunks.

    Insert a new ReplacingMergeTree(version) row on `documents` with
    edited fields applied and existing fields carried forward. Chunks
    stay untouched: their stored context (the old title and description)
    and their embeddings remain as-is, so both search legs keep matching
    the old context until `reindex=True` or a re-upload (`knowledge.upsert`).
    The row is written under the source's claim, over the document read there; with
    `expected_revision`, only when that is the live revision. A live source's schema card
    is refused (`LIVE_CARD_LOCKED`). The answer's echo of the document's title,
    description and tags is masked for the caller's field classes, as a fetch's is, and
    whole where they cannot be read: the write is stored (`field_masking.mask_written`).
    """
    out = await _update_metadata(input)
    stored = (input.namespace, input.source_uri)
    await field_masking.mask_written(input.org, [(stored, out)], "metadata")
    return out


async def _update_metadata(input: KnowledgeUpdateMetadataInput) -> KnowledgeUpdateMetadataOutput:
    # not served: a write's prior row; the write serves no text
    require_live_card_writer(input.source_uri, writer_actor())
    if input.hidden_visible is not None:
        await hidden_visible.require_person_on_fleet()
    # The document the caller is served under the namespace or its derived shadow
    # (`source_claims.document_pair`), noted for the call's audit rows, an unchanged
    # answer's too; one it is not served answers as a missing one.
    pair = await source_claims.document_pair(input.org, input.namespace, input.source_uri)
    existing = pair.served
    if existing is None:
        raise _not_found(input)
    replaces = input.replaces
    if existing.namespace != input.namespace:
        # Stored apart from the target, it replaces none of the target's documents and
        # holds no `replaces` link: an empty list, as a labelled write's, changes nothing.
        if replaces:
            raise ValidationError(_REPLACES_APART)
        replaces = None
    _refuse_ingested_reindex(input, existing)
    masked_heads = await _masked_heads(input, existing)
    edited, changed = _edits(input, existing, masked_heads)
    await legal_holds.assert_tags_kept(
        input.org, input.namespace, {input.source_uri: (existing, edited["tags"])}
    )
    links = await link_targets.resolve(
        input.org,
        input.namespace,
        input.source_uri,
        derived_from=None,
        replaces=replaces,
        tags=edited["tags"],
    )
    # Held before the claim, the datasets' carry and the row.
    admission = await _title_admission(edited, existing) if changed else None
    with own_write_reads():
        try:
            async with source_claims.holding_source(input.org, input.namespace, input.source_uri):
                edit = await _edit_under_claim(input, existing, masked_heads, admission, links)
        except PublicationPending as e:
            if not isinstance(e.answer, _Edit):
                raise
            edit = e.answer
            await _audit_edit(input, edit.live, edit.edited, edit.shown)
            if e.unapplied is not None:  # a repeat applies it, and runs the reindex
                raise e.unapplied from e
    shown = _visible_answer(input, edit)
    if edit.settled is not None:
        return _metadata_settled(edit.live, edit.settled, shown)
    confirmed = edit.confirmed
    if confirmed is not None and confirmed.conflict:
        return _confirm_conflict(edit, confirmed, shown)
    # A retry after a reindex that did not finish completes it.
    reindexed = await _reindex(input, edit) if input.reindex else None
    if edit.pending is not None:
        raise edit.pending
    cleared, still = _marks_answer(edit)
    updated = edit.changed or (edit.anchors is not None and edit.anchors.links_changed)
    # a confirm whose sections had no open mark, with nothing else to do, stored nothing
    stored = updated or reindexed is not None or bool(cleared)
    return KnowledgeUpdateMetadataOutput(
        updated=updated,
        title=edit.edited["title"],
        description=edit.edited["description"],
        tags=edit.edited["tags"],
        auto_anchors=not edit.edited["auto_anchors_off"],
        check=not edit.edited["check_off"],
        chunks_reindexed=0 if reindexed is None else reindexed.chunks_superseded,
        outcome="updated" if stored else "unchanged",
        revision=edit.live.revision if reindexed is None else reindexed.revision,
        written=stored,
        marks_cleared=cleared,
        marks_open=still,
        confirm_results=_confirm_results(confirmed),
        hidden_visible=shown,
        protected=bool(edit.edited["protected_by"]),
        protected_by=edit.edited["protected_by"],
        protected_at=edit.edited["protected_at"],
    )


def _marks_answer(edit: _Edit) -> tuple[list[MarkRef], list[MarkRef]]:
    """The marks an edit settled (its confirm's, then its effects') and those open after
    it: as its effects read them once the row was stored, else (no row, or effects
    deferred) as its confirm left them."""
    confirmed, anchors = edit.confirmed, edit.anchors
    cleared = [
        *(confirmed.cleared if confirmed else []),
        *(anchors.marks_cleared if anchors else []),
    ]
    if anchors is not None and not anchors.deferred:
        return cleared, anchors.marks_open
    return cleared, confirmed.still_open if confirmed is not None else []


# ============================================================
# knowledge.bulk_add — batched ingestion
# ============================================================


def _bulk_plans(
    input: KnowledgeBulkAddInput,
    entries: list[_KnowledgeBulkEntry],
    seen: Mapping[str, DocumentRow],
    stamp: dict[str, str],
    kind: str | None,
    past: Mapping[str, DocumentRow],
) -> dict[str, _Plan]:
    """Each of `entries`' plan over its row as the call decides over it (`seen`, by
    source_uri: `_Bulk.seen`), its revision numbered past the row read before the claims
    (`past`: `_Bulk.priors`), as written by a writer of author kind `kind`
    (`writer_author_kind`), once the entry passed the checks a single add makes: a
    sync-written document keeps its `source:*` tags and `source_*` metadata, and the
    row's key columns are storable."""
    plans = {
        e.source_uri: _plan(
            seen.get(e.source_uri), e, stamp, kind=kind, past=past.get(e.source_uri)
        )
        for e in entries
    }
    documents_repo.check_storable(
        [
            {**plan.author, "org": input.org, "namespace": input.namespace, "source_uri": uri}
            for uri, plan in plans.items()
        ]
    )
    return plans


def _guarded_reads(entries: list[_KnowledgeBulkEntry]) -> AbstractContextManager[None]:
    """Sequentially consistent reads when one of `entries` is guarded: it may answer
    `unchanged` or `conflict` from them, so they read every write that landed."""
    guarded = any(e.expected_revision is not None for e in entries)
    return own_write_reads() if guarded else nullcontext()


def _leaves_as_is(
    entry: _KnowledgeBulkEntry, head: DocumentRow, stamp: dict[str, str], kind: str | None
) -> bool:
    """Whether a replacing load's `entry`, written as `stamp` (of author kind `kind`), would
    leave the live `head` as it is: an unguarded one when `head` holds the fields an entry
    sends and the class it would store, whatever its original, as the `replace` field
    promises; a guarded one by the rule of every guarded write
    (`write_outcome.is_unchanged`)."""
    proposed = _proposed(entry, kind=kind, source_class=_stored_class(head, entry, stamp))
    if entry.expected_revision is None:
        return write_outcome.holds_fields(head, proposed)
    return write_outcome.is_unchanged(head, proposed)


async def _unchanged(
    org: str,
    namespace: str,
    entries: list[_KnowledgeBulkEntry],
    heads: Mapping[str, DocumentRow | None],
    embedding_model: str,
    stamp: dict[str, str],
    kind: str | None,
) -> set[str]:
    """The sources a replacing load leaves as they are: the live document (of `heads`)
    holds the entry's title, description, content, tags and metadata under the class the
    entry would store (`_leaves_as_is`), and the source's live chunks under
    `embedding_model` are that document version's alone. A source with an older version
    still live, with no chunks under the model, or whose row a metadata edit rewrote
    without its chunks is written again, which retires the rest."""
    same = {
        e.source_uri: head.version
        for e in entries
        if (head := heads.get(e.source_uri)) is not None and _leaves_as_is(e, head, stamp, kind)
    }
    with _guarded_reads(entries):
        live = await knowledge_repo.live_versions_by_uri(
            org, namespace, list(same), embedding_model=embedding_model
        )
    return {uri for uri, version in same.items() if live.get(uri) == {version}}


async def _retire_overtaken(
    org: str,
    namespace: str,
    own: dict[str, int],
    now: datetime,
    embedding_model: str,
    *,
    replacing: bool = False,
) -> None:
    """Under the ClickHouse authority, retire a write's chunks (`own`: the version it
    wrote of each source) at the sources where it finds, once its row is in, a tombstone
    newer than that version and, for a `replacing` load, a newer live row. That delete
    or write retired what loom.chunks held when it ran, which misses chunks this write
    inserted after; its row is newer, so this write reads it here, once, sequentially
    consistent: it may have landed on another replica. Under the Postgres authority the
    second of two writes of a source is refused, and drops its own chunks.

    A newer tombstone retires them while they are live: the ones its delete retired stay
    that delete's alone, which a restore brings back. A newer live row retires a
    replacing load's when it holds chunks of its own version; one that holds none is a
    metadata edit of the load's document, whose chunks stay."""
    # not served: a write's prior row; the write serves no text
    if pg.enabled():
        return
    try:
        with own_write_reads():
            live = await documents_repo.live_versions(org, namespace, list(own))
            # The rest have no live row and are read whatever their state. That read
            # takes each row's text, so it reads them alone: none, unless a delete raced.
            rest = await documents_repo.get_many_by_uris(
                org, namespace, [u for u in own if u not in live], include_superseded=True
            )
            # The version whose live chunks decide: under a tombstone, this write's own.
            decides = {
                d.source_uri: own[d.source_uri]
                for d in rest
                if d.superseded_at is not None and d.version > own[d.source_uri]
            }
            if replacing:
                # One written again between the two reads is live by now.
                live |= {d.source_uri: d.version for d in rest if d.superseded_at is None}
                decides |= {u: v for u, v in live.items() if v > own[u]}  # the newer row's
            chunked = await knowledge_repo.live_versions_by_uri(
                org, namespace, list(decides), embedding_model=embedding_model
            )
        with governance_journal.not_journalled("knowledge.reingest"):
            await knowledge_repo.retire_versions(
                org,
                namespace,
                [(uri, own[uri]) for uri, v in decides.items() if v in chunked.get(uri, ())],
                embedding_models=[embedding_model],
                when=now,
            )
    except Exception as e:  # any failure: the rows are in, and the caller must know
        raise documents_repo.OlderNotRetired(e) from e


@dataclass
class _Bulk:
    """One bulk write, a `knowledge.bulk_add` call or a source worker's batch
    (`store_source_batch`, which sets `source`), as it stands before its sources' claims.
    Under them `_store_bulk_under_claim` updates its dicts: a moved source's plan in
    `plans`, and in `outcomes` each entry it settles, `unchanged` or `conflict`. The
    answer is built from `outcomes`."""

    input: KnowledgeBulkAddInput
    stamp: dict[str, str]
    embedder: Embedder
    # Each source's newest row read before the claims: the revision and the version an
    # entry's row are numbered past, and the holds on its source tags.
    priors: dict[str, DocumentRow]
    # Each source's newest row as the call decides over it (`_seen_all` under `scope`):
    # one the caller is not served is absent, so an entry over it settles, is judged,
    # inherits and answers as over no document. So is a tombstone a labelled write left
    # when it moved the document into the derived shadow, which the caller does not read
    # the moved row of (`documents.moved_away`): its source is in `moved_away`.
    seen: dict[str, DocumentRow]
    moved_away: frozenset[str]
    # Each source's head version read before `priors` (`documents.head_versions`); none
    # for a source worker's batch, whose commit decides.
    committed: dict[str, int]
    # Each entry's resolved `derived_from` and `replaces` (`link_targets.resolve_many`);
    # None: neither sent.
    links: dict[str, LinkPlan | None]
    plans: dict[str, _Plan] = field(default_factory=dict)
    admission: DocumentAdmission = NO_NEW_TEXT
    outcomes: dict[str, _KnowledgeBulkEntryOutcome] = field(default_factory=dict)
    # The turn map of each entry that stores its prior's own turn-mapped text again, read
    # before the claims (`discussion_writes.carried_maps`): its windows snap to it.
    carried: dict[str, TurnMap] = field(default_factory=dict)
    # What the screen made of each entry's text, by source_uri (`_screened_entries`).
    screens: dict[str, screening.Screened] = field(default_factory=dict)
    # The writer's author kind (`writer_author_kind`); None writes none.
    writer_kind: str | None = None
    # A source worker's batch (`store_source_batch`); None for knowledge.bulk_add.
    source: SourceBatch | None = None
    # The caller's label scope of the target (knowledge.bulk_add); None for a source
    # worker's batch, which decides over each row as read.
    scope: LabelScope | None = None
    # Whether the call may decide over a document of the target it is not served, whatever
    # its addresses hold: its scope leaves one out (`LabelScope.leaves_out`), or the target
    # may hold a tombstone a labelled write left (`documents.judges_deleted_heads`). Only
    # then does the call read the target's holds to decide over a head it is not served.
    hides_heads: bool = False
    # When the call's entries were embedded; None before.
    embedded_at: datetime | None = None
    # The refusal of a commit not yet published (Postgres authority), which
    # `handle_knowledge_bulk_add` raises once the rest of the call is written. A source
    # worker's batch raises none: its entries answer `published`.
    unpublished: PublicationPending | None = None

    @property
    def now(self) -> datetime:
        """The time that stamps the call's versions: when its entries were embedded, as a
        single write stamps its version once embedded."""
        if self.embedded_at is None:
            raise RuntimeError("a bulk write's time is read before its embedding")
        return self.embedded_at

    @property
    def route(self) -> str:
        """The route the review judges the entries as and their effects name."""
        return self.source.review_route if self.source is not None else "knowledge.bulk_add"

    def unserved(self, uri: str) -> bool:
        """Whether the row read at `uri` before the claims is one the call is not served
        (absent from `seen`), as a single write decides from its prior
        (`source_claims.heads_under_claim`'s `unserved`)."""
        return self.priors.get(uri) is not None and uri not in self.seen

    def hidden(self, uri: str) -> hidden_text.HiddenMarks | None:
        """The hidden passages an extraction marked in the text of the entry at `uri`, on
        the text the screen left; None for none (only a source worker's batch sends
        them)."""
        if self.source is None or (marks := self.source.hidden.get(uri)) is None:
            return None
        screened = self.screens.get(uri)
        return screened.remapped(marks) if screened is not None else marks

    def unfurled(self, uri: str, head: DocumentRow | None, content: str) -> unfurl.Sections | None:
        """The quoted sections of the entry at `uri`, whose text is `content`: in a source
        worker's batch those its write appended, on the text the screen left, and none
        for an entry that appended none, whatever its copy quoted; else those of `head`
        that the entry's text left as they were (`unfurl.carried`)."""
        if self.source is not None:
            return on_screened_text(self.source.unfurled.get(uri), self.screens.get(uri))
        return unfurl.carried(head, content)


@dataclass(frozen=True)
class SourceBatch:
    """What a source worker's batch adds to a bulk write; never fields of an op. Each
    mapping is by source_uri."""

    # The worker subject whose turn uploads the documents, as `handle_knowledge_upsert`'s
    # `author`: the rows' actor is `SYNC_WORKER_ACTOR`, and their metadata names it.
    author: str
    # The route the review judges the entries as (`document_review.ROUTES`).
    review_route: str
    # The turn's proof, held around the inserts, as `handle_knowledge_upsert`'s.
    commit_guard: Callable[[], AbstractAsyncContextManager[None]]
    # What the screen made of each entry, whose text, title and description the entry
    # sends: the write screens none again.
    screens: Mapping[str, screening.Screened]
    # A mirrored source's copy's access list, as its row stores it (`access_list.to_json`).
    access_json: Mapping[str, str] = field(default_factory=dict)
    # The hidden passages an extraction marked in an entry's text, before the screen.
    hidden: Mapping[str, hidden_text.HiddenMarks] = field(default_factory=dict)
    # The quoted sections the worker's write appended to an entry's text
    # (`unfurl_app.apply`), before the screen; an entry left out quotes none.
    unfurled: Mapping[str, unfurl.Sections] = field(default_factory=dict)
    # The entries a source under a rolling window derives at this write: a stored vector
    # is of a copy derived earlier, so each of their windows is embedded again.
    derived_anew: frozenset[str] = frozenset()
    # Run with the addresses about to be stored, once every check passed and the entries
    # are embedded, right before anything of them is stored: a raise stores nothing.
    before_store: Callable[[Sequence[str]], Awaitable[None]] | None = None


@dataclass(frozen=True)
class SourceBatchStored:
    """A source worker's batch as the bulk write left it: each entry's outcome, none for an
    entry after the one a check refused (each entry before that one is `refused` with
    MODEL_CALL_REFUSED when the model gateway refused the embedding call), and the
    admission of the entries checked."""

    outcomes: dict[str, _KnowledgeBulkEntryOutcome]
    admission: DocumentAdmission


def _applied_links(b: _Bulk) -> list[LinkPlan]:
    """The link plans of the entries written or rebuilt."""
    return [
        p
        for u, p in b.links.items()
        if p is not None and (b.outcomes[u].written or b.outcomes[u].outcome == "unchanged")
    ]


@dataclass(frozen=True)
class _BulkStored:
    """One entry's version as `_store_bulk_under_claim` stores it."""

    entry: _KnowledgeBulkEntry
    doc_row: DocumentInsertRow
    chunk_rows: list[ChunkInsertRow]
    # The version of the head it is written over; 0 for none.
    over: int
    built_from: str
    chunks: list[Chunk]  # the windows `chunk_rows` were built from
    # The `keys` digest its chunks were keyed under (`_Embedded.keys_digest`).
    keys_digest: str


def _entry_outcome(
    uri: str,
    outcome: write_outcome.BulkOutcome,
    revision: int,
    refused: _KnowledgeEntryRefusal | None = None,
    anchors: AnchorOutcome | None = None,
) -> _KnowledgeBulkEntryOutcome:
    anchored = anchors if anchors is not None else AnchorOutcome()
    return _KnowledgeBulkEntryOutcome(
        source_uri=uri,
        outcome=outcome,
        revision=revision,
        written=write_outcome.written(outcome),
        refused=refused,
        anchor_warnings=document_effects.warnings_out(anchored),
        properties_skipped=anchored.properties_skipped,
        link_warnings=document_effects.link_warnings_out(anchored),
        marks_cleared=anchored.marks_cleared,
        marks_open=anchored.marks_open,
    )


def _entry_settled(uri: str, settled: write_outcome.Settled) -> _KnowledgeBulkEntryOutcome:
    """The outcome of an entry that stored nothing: `unchanged`, or a `conflict` naming
    the live document, whose note says when reading it again changes nothing
    (`_unpublished_note`)."""
    return _KnowledgeBulkEntryOutcome(
        source_uri=uri,
        outcome=settled.outcome,
        revision=settled.live.revision,
        written=False,
        conflict=settled.current is not None,
        current=settled.current,
        note=_unpublished_note(settled, uri),
    )


def _settle_entry(
    replace: bool,
    entry: _KnowledgeBulkEntry,
    head: DocumentRow | None,
    same: Collection[str],
    stamp: dict[str, str],
    kind: str | None,
) -> write_outcome.Settled | None:
    """`settle_text` for a bulk entry over `head`, written as `stamp` (of author kind
    `kind`); with `replace`, `unchanged` is a source of `same` (`_unchanged`), guarded or
    not."""
    if not replace:
        return settle_text(entry, head, stamp, kind=kind)
    return write_outcome.settle(
        entry.expected_revision,
        write_outcome.live_of(head),
        unchanged=entry.source_uri in same,
    )


def _refuse_repeated(uris: list[str]) -> None:
    """One row per source per commit (`pg_documents.commit` refuses a repeat): refused
    before anything is written."""
    repeated = sorted(u for u, n in Counter(uris).items() if n > 1)
    if repeated:
        named = ", ".join(repeated[:5])
        more = f" and {len(repeated) - 5} more" if len(repeated) > 5 else ""
        raise ValidationError(f"entries name a source_uri more than once: {named}{more}")


async def _kept_back(
    input: KnowledgeBulkAddInput,
    entries: list[_KnowledgeBulkEntry],
    priors: Mapping[str, DocumentRow],
    embedding_model: str,
    stamp: dict[str, str],
    kind: str | None,
    held: Collection[str] = (),
) -> tuple[dict[str, _KnowledgeBulkEntryOutcome], DocumentAdmission]:
    """The entries of `entries`, written as `stamp` (of author kind `kind`), not to write,
    each with its outcome, before any is chunked: those that settle (`_settle_entry`: with
    `replace`, those the live document already holds, `unchanged`; a guarded one the
    document holds, `unchanged`, or whose revision is not live, `conflict`); then, from
    one read of the required regression suites over the rest, those a suite holds
    (`refused`, `CHECKS_REQUIRED`), which are listed while the rest are written. The
    entries `held` as drafts are not read against the suites: a draft's publish is."""
    org, ns = input.org, input.namespace
    same = (
        await _unchanged(org, ns, entries, priors, embedding_model, stamp, kind)
        if input.replace
        else set()
    )
    outcomes = {
        e.source_uri: _entry_settled(e.source_uri, settled)
        for e in entries
        if (settled := _settle_entry(input.replace, e, priors.get(e.source_uri), same, stamp, kind))
    }
    admission = await document_gate.admit(
        org,
        ns,
        [
            (e.source_uri, _content_sha256(f"{e.title}\n{e.content}"))
            for e in entries
            if e.source_uri not in outcomes and e.source_uri not in held
        ],
    )
    for kept in admission.held:
        uri = kept.source_uri
        outcomes[uri] = _entry_outcome(
            uri,
            "refused",
            write_outcome.live_of(priors.get(uri)).revision,
            _KnowledgeEntryRefusal(code=ChecksRequiredError.code),
        )
    return outcomes, admission


@dataclass(frozen=True)
class _Judged:
    """The review's verdicts on a batch's entries: those it refuses, each with its
    outcome, and those it holds as drafts."""

    refused: dict[str, _KnowledgeBulkEntryOutcome]
    drafts: frozenset[str]


async def _judged(
    input: KnowledgeBulkAddInput,
    entries: list[_KnowledgeBulkEntry],
    heads: Mapping[str, DocumentRow | None],
    actor: str,
    links: Mapping[str, LinkPlan | None],
    *,
    route: str = "knowledge.bulk_add",
) -> _Judged:
    """The entries of `entries` the review refuses over their heads (`document_rules.judge`:
    new text on a repository's document, an agent's on a protected one) or for a protected
    document their `replaces` or their text's frontmatter names
    (`document_rules.replaced_refusals`), each `refused` with the refusal's code, reason,
    refused action and named entry, and those it holds as drafts (an agent's under Agent
    drafts); an entry judged a draft that sends a `replaces` no draft holds
    (`drafts.holds_replaces`) is refused `review_required`. The others are written. The
    rules are read once, for an agent, and so are the fields `replaces: []` would end.
    `route`: the route the review judges the entries as."""
    refused: dict[str, _KnowledgeBulkEntryOutcome] = {}
    drafted: list[tuple[_KnowledgeBulkEntry, DocumentRow | None]] = []
    org, ns = input.org, input.namespace
    plans = [links[e.source_uri] for e in entries]
    if document_review.rules_decide(route, actor=actor):
        declared = await asyncio.gather(
            *(link_targets.declared_of((ns, e.source_uri), e.tags, e.content) for e in entries)
        )
        plans = await link_targets.judged(org, declared, plans)
    rules = await document_rules.rules_of_writes(
        route, org=org, namespace=ns, plans=plans, actor=actor
    )
    replaced = await document_rules.replaced_refusals(
        org, plans, route_name=route, actor=actor, rules=rules
    )
    for e, plan, by_replaced in zip(entries, plans, replaced, strict=True):
        uri, head = e.source_uri, heads.get(e.source_uri)
        no: DocumentLockedError | AuthInsufficientError | None = by_replaced
        try:
            verdict = await document_rules.judge(
                route,
                org=org,
                namespace=ns,
                uri=uri,
                actor=actor,
                prior=head,
                write_tags=e.tags,
                rules=rules.get(ns, document_review.NO_RULES),
                replaces_existing=document_rules.replaces_live(plan),
            )
        except DocumentLockedError as own:
            no = own  # the entry's own document answers first, as for a single write
        else:
            if verdict.decision == "draft" and no is None:
                drafted.append((e, head))
        if no is not None:
            refused[uri] = _entry_refused(uri, head, no)
    holds = await drafts.holds_replaces(org, [(e.replaces, head) for e, head in drafted])
    held: set[str] = set()
    for (e, head), ok in zip(drafted, holds, strict=True):
        if ok:
            held.add(e.source_uri)
        else:
            no = document_rules.review_required(route, ns)
            refused[e.source_uri] = _entry_refused(e.source_uri, head, no)
    return _Judged(refused, frozenset(held))


def _entry_refused(
    uri: str, head: DocumentRow | None, no: DocumentLockedError | AuthInsufficientError
) -> _KnowledgeBulkEntryOutcome:
    """The outcome of an entry the review refuses with `no`."""
    why = _KnowledgeEntryRefusal(
        code=no.code,
        reason=str(no.extra.get("reason") or ""),
        refused_action=str(no.extra.get("refused_action") or ""),
        declared=str(no.extra.get("declared") or ""),
    )
    return _entry_outcome(uri, "refused", write_outcome.live_of(head).revision, why)


def _entry_drafted(uri: str, d: drafts.DraftStored) -> _KnowledgeBulkEntryOutcome:
    """The outcome of an entry held as a draft, or refused as a conflict with the author's
    drafts."""
    built = d.draft if d.outcome == "draft" or d.conflict_reason == "own_draft" else None
    conflict = d.outcome == "conflict"
    return _KnowledgeBulkEntryOutcome(
        source_uri=uri,
        outcome=d.outcome,
        revision=d.head.revision,
        written=False,
        conflict=conflict,
        current=d.head.current() if conflict else None,
        draft_id=built.draft_id if built is not None else "",
        content_sha256=built.content_sha256 if built is not None else "",
    )


def _drafts_entry(b: _Bulk, judged: _Judged, uri: str) -> bool:
    """Whether the entry at `uri`, judged a draft, is held as one under the claims: none
    of the steps before answered it, or it settled as a rebuild (`_rebuilds_entry`)."""
    return uri in judged.drafts and (uri not in b.outcomes or _rebuilds_entry(b, uri))


async def _decide_drafts(
    b: _Bulk,
    entries: list[_KnowledgeBulkEntry],
    heads: Mapping[str, DocumentRow | None],
    *,
    unserved: Mapping[str, DocumentRow],
) -> drafts.DraftBatch:
    """Under the claims: each of `entries` decided as its author's draft over its head (or
    `unchanged`, when the head holds it and it sends no links a draft carries), the drafts
    limits counted over the batch, its outcome kept in `b.outcomes`; an entry past the
    limits is `refused` DRAFT_LIMIT. An entry at an address of `unserved`, whose row there
    the call is not served, is decided as at an address that holds nothing, and its draft
    records that row (`DraftBatch.store`'s `unserved`). Nothing is written: the batch's
    `flush` writes every draft version in one insert."""
    batch = drafts.DraftBatch(
        b.input.org,
        b.input.namespace,
        [e.source_uri for e in entries],
        stamp=b.stamp,
        at=naive_utc_now_ms(),
    )
    for e in entries:
        uri, head = e.source_uri, heads.get(e.source_uri)
        try:
            proposal = proposal_of(
                e,
                b.screens.get(uri),
                kind=b.writer_kind,
                source_class=_stored_class(head, e, b.stamp),
            )
            d = await batch.store(uri, head, proposal, unserved=unserved.get(uri))
        except DraftLimitError as no:
            why = _KnowledgeEntryRefusal(code=no.code, reason=str(no.extra.get("reason") or ""))
            b.outcomes[uri] = _entry_outcome(
                uri, "refused", write_outcome.live_of(head).revision, why
            )
            continue
        if isinstance(d, write_outcome.Settled):
            b.outcomes[uri] = _entry_settled(uri, d)
        else:
            b.outcomes[uri] = _entry_drafted(uri, d)
    return batch


class _Windows(NamedTuple):
    """The windows one bulk entry is cut into (`_entry_windows`)."""

    # With its source profile's key outputs (`_keyed`).
    chunks: list[Chunk]
    # The indexes of the windows that hold a held value's placeholder: never embedded.
    held: frozenset[int]
    # The digest of the profile whose key outputs keyed them (`_Embedded.keys_digest`).
    keys_digest: str


async def _entry_windows(
    org: str,
    namespace: str,
    i: int,
    entry: _KnowledgeBulkEntry,
    embedder: Embedder,
    prior: DocumentRow | None,
    plan: _Plan,
    carried: TurnMap | None,
    screened: screening.Screened | None,
    hidden: hidden_text.HiddenMarks | None = None,
    unfurled: unfurl.Sections | None = None,
) -> _Windows:
    """The windows `entry`, the call's `i`th, is cut into over `prior`, keyed by its plan's
    source profile (`_keyed`): its hidden passages and quoted sections (`unfurled`) kept
    apart (`_marks`: an extraction's `hidden`, else its head's for the head's own text,
    with the screen's), snapped to the head's turns (`carried`) and windowed by the
    original its plan carries. ValidationError past the chunk cap."""
    marks = _marks(hidden, prior, entry.content, screened)
    chunks = await plan_text(
        entry.content,
        what=f"entries[{i}] ({entry.source_uri})",
        marks=marks,
        shape=shape_of(entry, _original_of(prior, plan.author), carried),
        counter=embedder,
        unfurled=unfurled,
    )
    keyed = await _keyed(org, namespace, entry, plan, chunks, marks)
    return _Windows(keyed.chunks, _held_chunks(_chunk_marks(marks, chunks, prior)), keyed.digest)


async def _embed_entries(
    b: _Bulk,
    entries: list[_KnowledgeBulkEntry],
    windows: Sequence[_Windows] | None = None,
) -> list[tuple[_KnowledgeBulkEntry, _Embedded]]:
    """Every entry chunked before any is embedded, so one past the chunk cap refuses the
    batch, then every entry's windows embedded in one call before any version is stamped,
    a window whose stored vector is reused left out (`vector_reuse.embed_reusing`). Only
    the addresses that hold a live document the call decides over (`b.seen`) are read for
    stored vectors: a new address holds none, and reading it would still cost a granule.
    Each entry is cut over that document, as its head. In a mirror, the copies the
    other sources keep of every entry's item are read too. An entry that sends its head's
    text keeps its hidden passages apart (`_marks`) and its windows snap to the head's
    turns (`b.carried`, by source_uri), and it is windowed by the original it carries
    (`_bulk_version`). The screen's hidden spans join each entry's marks (`b.screens`, by
    source_uri), and a chunk that holds a held value's placeholder is not embedded. An
    entry whose row keeps the sync as its author (`b.plans`) takes its source profile's
    key outputs (`_keyed`), each source's profile read once for the batch
    (`key_outputs.profiles_kept`).

    A source worker's batch (`b.source`) sends the `windows` it cut each entry into,
    entry by entry (`_entry_windows`), reuses no stored vector for an entry its rolling
    source derives anew (`SourceBatch.derived_anew`), and embeds as its own write path:
    its embedding call's length answer, Loom's or the provider's (`length_refusal`), is
    raised as EmbedderInputTooLarge, whichever window it was, the one place the batch
    reads one."""
    org, namespace, embedder, seen = b.input.org, b.input.namespace, b.embedder, b.seen
    if windows is None:
        with key_outputs.profiles_kept():
            windows = [
                await _entry_windows(
                    org,
                    namespace,
                    i,
                    entry,
                    embedder,
                    seen.get(entry.source_uri),
                    b.plans[entry.source_uri],
                    b.carried.get(entry.source_uri),
                    b.screens.get(entry.source_uri),
                    unfurled=b.unfurled(
                        entry.source_uri, seen.get(entry.source_uri), entry.content
                    ),
                )
                for i, entry in enumerate(entries)
            ]
    cut = [w.chunks for w in windows]
    held = [w.held for w in windows]
    keys = [w.keys_digest for w in windows]
    live = [e.source_uri for e in entries if _live_id(seen.get(e.source_uri))]
    path: ReusePath = "bulk_add" if b.source is None else "worker_put_batch"
    anew = b.source.derived_anew if b.source is not None else frozenset()
    sent: list[str] = []
    reuse: list[bool] = []  # of each input: whether a stored vector may stand for it
    for entry, chunks, skip in zip(entries, cut, held, strict=True):
        texts = [text for i, text in enumerate(embedding_texts(chunks)) if i not in skip]
        sent += texts
        reuse += [entry.source_uri not in anew] * len(texts)
    with traced("embed.chunks", model=embedder.model_name, chunk_count=len(sent)):
        try:
            got = await vector_reuse.embed_reusing(
                org,
                namespace,
                embedder,
                sent,
                source_uris=live,
                copies_of=[e.source_uri for e in entries],
                path=path,
                reuse=reuse,
            )
        except Exception as e:  # re-raised: a batch's length answer under its own type
            if b.source is None or not length_refusal(e):
                raise
            raise EmbedderInputTooLarge(
                "the embedder refused a window of this batch as too long"
            ) from e
    vectors = iter(got.vectors)
    return [
        (
            entry,
            _Embedded(
                chunks,
                with_held(list(islice(vectors, len(chunks) - len(skip))), len(chunks), skip),
                digest,
            ),
        )
        for entry, chunks, skip, digest in zip(entries, cut, held, keys, strict=True)
    ]


def _bulk_version(
    b: _Bulk,
    entry: _KnowledgeBulkEntry,
    text: _Embedded,
    head: DocumentRow | None,
    over_row: DocumentRow | None,
) -> _BulkStored:
    """The entry's new version over `head`, the document the call decides over at its
    address (`_seen_all`), stored above `over_row`, the address's row under the claim.
    Like knowledge.add without fresh bytes: a re-added URI keeps the head's download
    (blob columns carry forward)."""
    plan = b.plans[entry.source_uri]
    screened = b.screens.get(entry.source_uri)
    # A text the screen changed serves no original: the head's bytes may hold the value.
    dropped = screened is not None and screened.drop_original
    carried = None if dropped else _original_of(head, plan.author)
    original: Original = (
        (carried.blob_path, carried.blob_size, carried.blob_content_type, carried.original_filename)
        if carried is not None and documents_repo.serves_original(carried)
        else ("", 0, "", "")
    )
    over = documents_repo.version_of(over_row)
    doc_row, chunk_rows = _version_rows(
        b.input.org,
        b.input.namespace,
        entry,
        text,
        prior=head,
        plan=plan,
        # Stamped under the claims, once embedded, as a single write's.
        version=documents_repo.version_past(over),
        original=original,
        embedder=b.embedder,
        now=b.now,
        access_json=b.source.access_json.get(entry.source_uri, "") if b.source else "",
        marks=_marks(b.hidden(entry.source_uri), head, entry.content, screened),
        tag_runs=screened.tag_runs if screened is not None else 0,
        turn_map=b.carried.get(entry.source_uri),
        unfurled=b.unfurled(entry.source_uri, head, entry.content),
    )
    return _BulkStored(
        entry, doc_row, chunk_rows, over, _live_id(head), text.chunks, text.keys_digest
    )


def _rebuilds_entry(b: _Bulk, uri: str) -> bool:
    """Whether the entry at `uri` settled `unchanged` with `derived_from` or `replaces`:
    its lists apply to the live row (a rebuild)."""
    settled = b.outcomes.get(uri)
    return b.links[uri] is not None and settled is not None and settled.outcome == "unchanged"


def _rebuilt(b: _Bulk, uri: str, head: DocumentRow | None) -> WriteContext:
    """The effects context of rebuilding the entry at `uri` over its live `head`."""
    assert head is not None  # an entry settles `unchanged` only over a live head
    actor, links = b.stamp["actor"], b.links[uri]
    return WriteContext(
        b.input.org, b.input.namespace, uri, b.route, actor, head, head, None, links
    )


async def _store_bulk(
    b: _Bulk,
    writing: list[tuple[_KnowledgeBulkEntry, _Embedded]],
    rebuilding: list[_KnowledgeBulkEntry],
    held: list[_KnowledgeBulkEntry],
) -> list[_BulkStored]:
    """`_store_bulk_under_claim` under the claims of the entries' sources, answering the
    entries stored for a commit not yet published too, whose refusal `b.unpublished`
    keeps."""
    claimed = [e.source_uri for e in [*(e for e, _ in writing), *rebuilding, *held]]
    try:
        async with source_claims.holding_sources(b.input.org, b.input.namespace, claimed):
            return await _store_bulk_under_claim(b, writing, rebuilding, held)
    except PublicationPending as e:
        if b.unpublished is not e:
            raise
        stored: list[_BulkStored] = e.answer
        return stored


async def _moved_under_claim(
    b: _Bulk, rows: Mapping[str, DocumentRow | None], seen: Mapping[str, DocumentRow]
) -> frozenset[str]:
    """The sources of `rows`, the heads a bulk write read under its claims, whose head is a
    tombstone the call reads as none (`_Bulk.moved_away`): one it read as none before the
    claims while that tombstone is still the head, and one stored since at an address
    where the call is served no live document, judged again (`documents.moved_away`)."""
    version_of = documents_repo.version_of
    still = {u for u, head in rows.items() if version_of(head) == version_of(b.priors.get(u))}
    again = [u for u in rows if u not in still and not _live_id(seen.get(u))]
    org, ns = b.input.org, b.input.namespace
    return (b.moved_away & still) | await documents_repo.moved_away(
        org, ns, again, b.scope, own_write=True
    )


async def _bulk_heads_under_claim(
    b: _Bulk, every: Sequence[_KnowledgeBulkEntry], heads: source_claims.Heads
) -> tuple[dict[str, DocumentRow], dict[str, _KnowledgeBulkEntryOutcome]]:
    """The heads a bulk write read under its claims (`heads.rows`) that the call decides
    over, by source_uri (`_seen_all` under `b.scope`, less a tombstone it reads as none,
    `_moved_under_claim`), and the `refused` outcome of each of `every` that the target's
    holds keep over a head it is not served (`_unserved_held`). A hold placed since the
    check before the claims counts: a call that may decide over a head it is not served
    (`_Bulk.hides_heads`) reads the holds again whatever its entries are over, and the
    removal decides from them. Every entry's source tags are then checked against the
    holds (`_entries_holds_kept`), the refusal counting every entry of the batch, so a
    refused one changes no word of it."""
    org, ns = b.input.org, b.input.namespace
    seen = await _seen_all(org, heads.rows, b.scope)
    moved = await _moved_under_claim(b, heads.rows, seen)
    seen = {uri: head for uri, head in seen.items() if uri not in moved}
    held_out: dict[str, _KnowledgeBulkEntryOutcome] = {}
    if b.hides_heads:
        held_out = _unserved_held(every, heads.rows, seen, await _holds_under_claim(org, ns))
    await _entries_holds_kept(org, ns, every, heads.rows, seen, named=len(b.input.entries))
    return seen, held_out


async def _store_bulk_under_claim(
    b: _Bulk,
    writing: list[tuple[_KnowledgeBulkEntry, _Embedded]],
    rebuilding: list[_KnowledgeBulkEntry],
    held: list[_KnowledgeBulkEntry],
) -> list[_BulkStored]:
    """The entries of `writing` stored, those of `rebuilding` rebuilt and those `held` as
    drafts before the claims (not embedded) stored as drafts, inside their sources'
    claims, which the caller holds: each source's head read again; every entry judged
    again over its head (`_judged`, first, as before the claims), a rebuild too; the plan
    of one that moved made again over it, and the entry settled again over it
    (`_settle_moved_entries`), a rebuild that no longer settles `unchanged` there refusing
    the batch (HeadMoved: its text was not embedded), as does an entry to store whose new
    plan gives the sync's authorship or takes it away (`_keyed_alike`: its chunks were
    keyed for the first plan's author); the entries judged drafts stored as
    drafts (`_decide_drafts`), a rebuild among them with the live text and its links, and
    one held before the claims that would now publish refused `OVERLOADED`
    `rules_changed`, having no embedding; then one insert of every
    chunk and one of every document row, each over its head (`_insert_bulk`), and the
    effects of the committed entries and of every entry not judged a draft that settles
    `unchanged` with `derived_from` or `replaces` (`_committed_effects`), which their
    `published` and `unchanged` outcomes answer. Answers the entries committed. The
    entries of a commit not yet published answer `published` with their effects run
    (`_beside`), and its refusal, which `b.unpublished` keeps, is raised with the entries
    stored.

    Each entry decides over its head as the caller is served it (`_seen_all` under
    `b.scope`), as a single write does (`commit_text`): over a head the caller is not
    served it settles, is judged, inherits and answers as over no document, a draft is
    decided as at an address that holds nothing (`_decide_drafts`), and once decided to
    store, or answered a stored draft, that head, when live, is removed unserved before
    any draft is written, and the row lands above what the address then holds
    (`_over_unserved`), with none of what a deleted document there left
    (`_hidden_lineage_ended`) and none of its held rows placed again (`_held_rows`'
    `carried`); once the row is in, that document's held rows go but those of the values
    the entry's own screen held (`_rows_in`). The head's whole-row read under the claims
    (`heads_under_claim`'s `unserved`), the removals, the end and that retirement run as
    private work apart from the request, as a single write's (`labels.unserved_apart`); the
    confirm reads the Postgres authority sends for a head in its state run as private work
    inside the request, as in every read by address (`documents._confirm`, and the read
    again of `document_heads`), so for an entry that stores its row the request counts the
    statements a call at addresses that hold nothing counts, and fills, notes and logs
    alike. A call whose scope may hide a head and that holds a draft over no head it is
    served is refused while an unfinished erasure holds a document write of the target back
    (`_refuse_draft_held`), as a single write's draft is. An entry over such a head that
    the target's holds keep, read again under the claims whatever the entries are over when
    the call may decide over such a head (`_Bulk.hides_heads`, `_holds_under_claim`), is
    refused 422 `row_key_held` and stores nothing (`_unserved_held`); one whose head's
    removal is refused stores nothing and answers as a single write does (`_head_stayed`);
    the other entries go on. No head here is a kept version: the batch reads the target alone, and a
    kept version is stored apart. A tombstone a labelled write left when it moved the
    document into the derived shadow, which the caller does not read the moved row of, is a
    head it is not served (`_moved_under_claim`).

    A source worker's batch (`b.source`) writes none of `writing` after the first entry
    the review refuses here. The entries of a commit whose rows are in answer `published`
    after OlderNotRetired too: their effects do not run then, and the older versions stay,
    as after a single write. Its extraction marks are counted once stored
    (`hidden_reads.count_marked`)."""
    org, ns = b.input.org, b.input.namespace
    every = [e for e, _ in writing] + rebuilding + held
    heads = await source_claims.heads_under_claim(
        org,
        ns,
        {e.source_uri: b.priors.get(e.source_uri) for e in every},
        unserved=[e.source_uri for e in every if b.unserved(e.source_uri)],
    )
    # `heads.rows` holds each address's row, which a version goes above; `seen` the ones
    # the call decides over.
    seen, held_out = await _bulk_heads_under_claim(b, every, heads)
    if held_out:
        b.outcomes.update(held_out)
        writing = [(e, text) for e, text in writing if e.source_uri not in held_out]
        rebuilding = [e for e in rebuilding if e.source_uri not in held_out]
        held = [e for e in held if e.source_uri not in held_out]
        every = [e for e, _ in writing] + rebuilding + held
    judged = await _judged(b.input, every, seen, b.stamp["actor"], b.links, route=b.route)
    b.outcomes.update(judged.refused)
    if b.source is not None:
        n = _cut_at([e for e, _ in writing], judged.refused)
        for e, _ in writing[n + 1 :]:
            b.outcomes.pop(e.source_uri, None)
        writing = writing[:n]
        every = [e for e, _ in writing] + rebuilding + held
    await _settle_moved_entries(b, writing, rebuilding, every, judged, heads, seen)
    # The entries judged drafts are decided first, so a removal runs only under one the
    # call answers stored; the heads the entries to store and those drafts go over are
    # removed next, before any draft is written, so holds that cannot be read or an
    # unfinished erasure refuse the call with none written. A draft whose head stays is
    # not written.
    storing = [
        (entry, text)
        for entry, text in writing
        if entry.source_uri not in b.outcomes and entry.source_uri not in judged.drafts
    ]
    drafting = [e for e in every if _drafts_entry(b, judged, e.source_uri)]
    if any(e.source_uri not in seen for e in drafting):  # over no head the call is served
        await _refuse_draft_held(org, ns, b.scope)
    # The row at an address that the call is not served, live or deleted before.
    unserved = {
        uri: head
        for uri, head in ((e.source_uri, heads.rows[e.source_uri]) for e in drafting)
        if uri not in seen and head is not None
    }
    batch = await _decide_drafts(b, drafting, seen, unserved=unserved)
    drafted = [e for e in drafting if b.outcomes[e.source_uri].outcome == "draft"]
    over = await _over_unserved(b, [entry for entry, _ in storing] + drafted, heads.rows, seen)
    storing = [(entry, text) for entry, text in storing if entry.source_uri not in b.outcomes]
    batch.withdraw({e.source_uri for e in drafted if b.outcomes[e.source_uri].outcome != "draft"})
    # A draft over a live row the call is not served records the deleted row its removal
    # left there in that row's place.
    batch.over_removed({u: over[u] for u in unserved if u in over})
    await batch.flush()
    for e in held:
        if e.source_uri not in b.outcomes:  # held before the claims, would publish now
            why = _KnowledgeEntryRefusal(code=OverloadedError.code, reason="rules_changed")
            revision = write_outcome.live_of(seen.get(e.source_uri)).revision
            b.outcomes[e.source_uri] = _entry_outcome(e.source_uri, "refused", revision, why)
    stored = [
        _bulk_version(b, entry, text, seen.get(entry.source_uri), over[entry.source_uri])
        for entry, text in storing
    ]
    # The heads whose own text an entry stores again keep their turns: a head that did not
    # move keeps the map read before the claims, and one read covers the heads that did.
    carried = {u: m for u, m in b.carried.items() if u not in heads.moved}
    carried |= await discussion_writes.carried_maps(
        [
            (seen.get(s.entry.source_uri), s.entry.content, s.entry.metadata)
            for s in stored
            if s.entry.source_uri in heads.moved
        ]
    )
    # The deleted document the call is not served at an address an entry stores over, by
    # source_uri, as under a single write: none of its held rows is placed again, what it
    # left ends right before the store, and its held rows retire once the row is in.
    stored_at = {entry.source_uri for entry, _ in storing}
    left = {u: h for u, h in over.items() if u in stored_at and _left_behind(h, seen.get(u))}
    values = await screening.held_write(
        [
            row
            for st in stored
            for row in await _held_rows(
                b.screens.get(st.entry.source_uri),
                org=org,
                namespace=ns,
                source_uri=st.entry.source_uri,
                revision=b.plans[st.entry.source_uri].revision,
                chunks=st.chunks,
                author=b.plans[st.entry.source_uri].author,
                actor=b.stamp["actor"],
                at=b.now,
                doc_row=st.doc_row,
                scope=b.scope,
                carried=st.entry.source_uri not in left,
            )
        ]
    )
    row = RowSent()
    async with _hidden_lineage_ended(list(left.values()), row):
        stored, committed = await _insert_answered(b, stored, carried, seen, left, values, row)
    if committed is None:
        return stored
    not_drafts = [e for e in every if e.source_uri not in judged.drafts]
    return await _committed_effects(b, stored, committed, not_drafts, seen)


async def _settle_moved_entries(
    b: _Bulk,
    writing: Sequence[tuple[_KnowledgeBulkEntry, _Embedded]],
    rebuilding: Sequence[_KnowledgeBulkEntry],
    every: Sequence[_KnowledgeBulkEntry],
    judged: _Judged,
    heads: source_claims.Heads,
    seen: Mapping[str, DocumentRow],
) -> None:
    """Under the claims (`_store_bulk_under_claim`): each of `every` whose head moved since
    its read and that `judged` did not refuse, planned again over that head as the call is
    served it (`seen`) and settled again over it (`_settle_entry`), its outcome kept in
    `b.outcomes`. A rebuild that no longer settles refuses the batch (HeadMoved: its text
    was not embedded), as does an entry to store, not judged a draft, whose new plan gives
    the sync's authorship or takes it away (`_keyed_alike`: its chunks were keyed for the
    first plan's author). The source's locks refuse the batch here, as before the
    claims."""
    org, ns = b.input.org, b.input.namespace
    moved = [e for e in every if e.source_uri in heads.moved and e.source_uri not in judged.refused]
    # The plans the embedded entries' chunks were keyed for, before the claims.
    keyed_for = {e.source_uri: b.plans[e.source_uri] for e, _ in writing}
    for entry in moved:
        uri = entry.source_uri
        b.plans[uri] = _plan(
            seen.get(uri), entry, b.stamp, kind=b.writer_kind, past=heads.rows[uri]
        )
    same = (
        await _unchanged(org, ns, moved, seen, b.embedder.model_name, b.stamp, b.writer_kind)
        if b.input.replace
        else set()
    )
    unembedded = {e.source_uri for e in rebuilding}
    for entry in moved:
        uri = entry.source_uri
        head = seen.get(uri)
        if settled := _settle_entry(b.input.replace, entry, head, same, b.stamp, b.writer_kind):
            b.outcomes[uri] = _entry_settled(uri, settled)
        elif uri in unembedded or (
            uri in keyed_for
            and uri not in judged.drafts
            and not _keyed_alike(keyed_for[uri], b.plans[uri])
        ):
            raise HeadMoved(uri)


async def _committed_effects(
    b: _Bulk,
    stored: list[_BulkStored],
    committed: Sequence[_BulkStored],
    not_drafts: Sequence[_KnowledgeBulkEntry],
    seen: Mapping[str, DocumentRow],
) -> list[_BulkStored]:
    """After the batch's commit (`_store_bulk_under_claim`): the extraction marks of the
    `committed` entries counted (`hidden_reads.count_marked`), and the effects of those
    entries and of each of `not_drafts`, the entries not judged drafts, that rebuilds its
    links (`_rebuilds_entry`; a draft's links apply only at its publish) run over their
    heads as the call is served them (`seen`); their `published` and `unchanged` outcomes
    answer them. Answers `stored`, raising the refusal of a commit not yet published
    (`b.unpublished`) once its effects ran (`_beside`)."""
    for s in committed:
        if (marks := b.hidden(s.entry.source_uri)) is not None:
            head = seen.get(s.entry.source_uri)
            hidden_reads.count_marked(marks.spans, head.hidden_visible if head else ())
    published = [
        WriteContext.stored(
            s.doc_row,
            route=b.route,
            actor=b.stamp["actor"],
            prior=seen.get(s.entry.source_uri),
            links=b.links[s.entry.source_uri],
            keys_digest=s.keys_digest,
        )
        for s in committed
    ]
    rebuilt = [
        _rebuilt(b, e.source_uri, seen.get(e.source_uri))
        for e in not_drafts
        if _rebuilds_entry(b, e.source_uri)
    ]
    ctxs = published + rebuilt
    effects = document_effects.after_publish_many(ctxs)
    anchors = await _beside(b.unpublished, effects, _linked(ctxs))
    if anchors is None:
        return answered(stored, b.unpublished)
    for i, (c, a) in enumerate(zip(ctxs, anchors, strict=True)):
        how: write_outcome.BulkOutcome = "published" if i < len(published) else "unchanged"
        assert c.row is not None  # a stored or rebuilt entry has its row
        b.outcomes[c.source_uri] = _entry_outcome(c.source_uri, how, c.row.revision, anchors=a)
    return answered(stored, b.unpublished)


async def _insert_answered(
    b: _Bulk,
    stored: list[_BulkStored],
    carried: Mapping[str, TurnMap],
    seen: Mapping[str, DocumentRow],
    left: Mapping[str, DocumentRow],
    held: screening.HeldWrite,
    row: RowSent,
) -> tuple[list[_BulkStored], list[_BulkStored] | None]:
    """`_insert_bulk`: the entries stored, and those of them whose effects are to run. With
    PUBLICATION_PENDING, whose refusal is left in `b.unpublished`, the rows are in: their
    entries answer `published` and their effects run, as after a single write. A source
    worker's answer so after OlderNotRetired too, with no effect to run (None)."""
    try:
        committed = await _insert_bulk(b, stored, carried, seen, left, held, row=row)
        return committed, committed
    except (PublicationPending, documents_repo.OlderNotRetired) as e:
        if isinstance(e, PublicationPending):
            b.unpublished = e
        elif b.source is None:
            raise
    # An entry the commit left out has its outcome.
    stored = [s for s in stored if s.entry.source_uri not in b.outcomes]
    for s in stored:
        uri = s.entry.source_uri
        b.outcomes[uri] = _entry_outcome(uri, "published", int(s.doc_row["revision"]))
    return stored, stored if b.unpublished is not None else None


async def _over_unserved(
    b: _Bulk,
    entries: Sequence[_KnowledgeBulkEntry],
    heads: Mapping[str, DocumentRow | None],
    seen: Mapping[str, DocumentRow],
) -> dict[str, DocumentRow | None]:
    """The row each of `entries`, decided and about to be stored or held as a draft, goes
    above, by source_uri: its address's row under the claim (`heads`), or, over a live
    document the call is not served (absent from `seen`) and no hold keeps
    (`_unserved_held`), what the address holds once those documents are removed unserved
    together (`_remove_unserved_many`), read again at once, the entry's revision numbered
    past it, as a single write's (`commit_text`). An entry over one that stays stores
    nothing and answers as a single write whose removal is refused (`_head_stayed`): a row
    above a document that stays would leave its open marks and edges under it, and a draft
    of a new address over it would read outdated to every reader. So does one whose address
    still reads its document live once removed, HeadMoved: an erasure under way took it
    (its Postgres step ran, its ClickHouse step not yet), as a single write's removal
    (`_remove_landed_over`). The removals and the read after them run as private work
    apart from the request, as a single write's (`labels.unserved_apart`): a call whose
    addresses hold nothing sends none of them, so the request's counted statements, spans,
    metrics, memos and `degraded` notes leave them out, and what they log is logged once
    they end from no request. The outcome of an entry whose head stayed is decided after
    them, under the call's label scope (`b.scope`), built before them."""
    org, ns = b.input.org, b.input.namespace
    over = {e.source_uri: heads[e.source_uri] for e in entries}
    hidden = [h for u, h in over.items() if h is not None and u not in seen and _live_id(h)]
    if not hidden:
        return over
    # not served: the rows the versions and revisions go above; the write serves no text
    with write_labels.unserved_apart(), own_write_reads():
        stay = await _remove_unserved_many(org, ns, hidden)
        gone = [d.source_uri for d in hidden if d.source_uri not in stay]
        now = await documents_repo.get_many_by_uris(org, ns, gone, include_superseded=True)
    found = {d.source_uri: d for d in now}
    # an erasure under way: its ClickHouse step has yet to drop the row
    stay |= {u: HeadMoved(u) for u in gone if _live_id(found.get(u))}
    by_uri = {e.source_uri: e for e in entries}
    for uri, refusal in stay.items():
        b.outcomes[uri] = await _head_stayed(b, by_uri[uri], refusal)
    for uri in (u for u in gone if u not in stay):
        over[uri] = found.get(uri)
        b.plans[uri] = replace(b.plans[uri], revision=next_revision(over[uri]))
    return over


async def _head_stayed(
    b: _Bulk, entry: _KnowledgeBulkEntry, refusal: HeadMoved | LegalHoldError
) -> _KnowledgeBulkEntryOutcome:
    """The outcome of `entry`, whose head the call is not served stayed, refused by
    `refusal` (`_remove_unserved_many`, or a row an erasure under way left live,
    `_over_unserved`), as a single write's whose removal is refused (`commit_text`): a
    head moved since the claim's read, one ClickHouse does not hold, or one an erasure
    left live (HeadMoved), answers a guarded entry's `conflict`, naming the head as the
    caller is served it (`_settled_after_head_moved`), and refuses any other entry with
    its own 409; a hold keeping it refuses the entry 422 `row_key_held`
    (`_head_after_removing_unserved`)."""
    uri = entry.source_uri
    if not isinstance(refusal, HeadMoved):
        return _refused_as_alone(uri, _row_key_held())
    if entry.expected_revision is None:
        return _refused_as_alone(uri, refusal)
    settled = await _settled_after_head_moved(b.input.org, b.input.namespace, uri, scope=b.scope)
    return _entry_settled(uri, settled)


async def _remove_unserved_many(
    org: str, namespace: str, docs: Sequence[DocumentRow]
) -> dict[str, HeadMoved | LegalHoldError]:
    """`_remove_unserved` of `docs`, live documents of `namespace` that a bulk write
    leaves unserved, or that a bulk delete's caller is not served (`_unheld_removed`), at
    addresses whose claims the caller holds and that no hold keeps, at once: one commit of
    their tombstones with their effects and chunks (`_delete_stored`), unjudged and named
    in no answer, count or audit row's label. Answers the refusal of each one that stays,
    by source_uri (`_removed_unserved`). A refusal of that commit that names one of them,
    which wrote nothing, has each one removed alone, so a document that stays keeps no
    other there; one that no removal of the namespace passes raises, and the documents
    removed alone before it stay removed."""
    with suppress(DocumentErased):  # one of several erased since: which one is not known
        if (refusal := await _removed_unserved(org, namespace, docs)) is None:
            return {}
        if len(docs) == 1:
            return {docs[0].source_uri: refusal}
    stay: dict[str, HeadMoved | LegalHoldError] = {}
    for doc in docs:
        if (alone := await _removed_unserved(org, namespace, [doc])) is not None:
            stay[doc.source_uri] = alone
    return stay


async def _removed_unserved(
    org: str, namespace: str, docs: Sequence[DocumentRow]
) -> HeadMoved | LegalHoldError | None:
    """The refusal, logged (from no request, as `_over_unserved` runs it), that kept
    `docs` from going in one removal of `_remove_unserved_many`, which wrote nothing, or
    None once they went: a hold keeping one, placed since the claim's read of the holds
    (LegalHoldError), or a head moved since the claim's read or one ClickHouse does not
    hold (HeadMoved). A lone document erased since is gone with its erasure, as
    `_remove_unserved` takes it; of several, DocumentErased raises, which one went not
    being known. Holds the store cannot read (503 HOLDS_UNREADABLE, worded as the write's
    own hold check) and an unfinished erasure that may reach the namespace
    (ErasureUnfinished, worded as the write's own store words it, as at an address with no
    such document) raise, as from a single write's removal (`_remove_landed_over`): no
    removal there could pass. A bulk delete's removal runs as private work, where what
    raises reaches only the operator's log, as its type and status, never its words."""
    uris = [d.source_uri for d in docs]
    try:
        # No audit row of the request takes the label of a document left behind.
        with audit_label.unnoted():
            async with _removal("knowledge.delete", org, namespace, uris):
                await _delete_stored(org, namespace, uris, list(docs), route="knowledge.delete")
    except PublicationPending:
        pass  # committed: the lanes publish it
    except HoldsUnreadableError as e:
        raise HoldsUnreadableError(unreadable_message("retag")) from e
    except ErasureUnfinished as e:  # the delete's wording would name a removal
        raise erasure_hold.write_refused(whole_namespace=e.whole_namespace) from None
    except DocumentErased:
        if len(docs) > 1:
            raise
    except (HeadMoved, LegalHoldError) as e:
        log.info("knowledge: another label's document stays: %s", error_summary(e))
        return e
    return None


async def _insert_bulk(
    b: _Bulk,
    stored: list[_BulkStored],
    carried: Mapping[str, TurnMap],
    seen: Mapping[str, DocumentRow],
    left: Mapping[str, DocumentRow],
    held: screening.HeldWrite = screening.NO_HELD,
    *,
    row: RowSent,
) -> list[_BulkStored]:
    """The chunks and `held` rows first, then the document rows in one commit
    (`_commit_bulk_rows`), then for the rows that are in their turn maps `carried` and
    what follows their screens over the heads they decided over (`seen`) and the deleted
    documents they were not served (`left`), by source_uri (`_rows_in`); the entries
    committed. A commit that answers PUBLICATION_PENDING is published by the delivery
    worker, which publishes the document rows alone. The chunks of rows that did not land
    go before the error answers, and their held rows are taken back (`_undo_unlanded`),
    but for an entry the commit left out, whose chunks and held rows went already. `row`
    follows what the commit's insert sent and the addresses it found moved."""
    if not stored:
        return []
    pending = list(stored)  # `_commit_bulk_rows` takes out each entry it leaves out
    try:
        # A source worker's turn proved again around the inserts, as a single write's.
        async with b.source.commit_guard() if b.source is not None else nullcontext():
            # Inside the cleanup: a chunk insert that timed out may land later.
            await chunk_writes.insert_chunks(
                [r for s in pending for r in s.chunk_rows],
                lists=_lists([s.doc_row for s in pending]),
            )
            # Before the document rows: a person's list of held values joins on their
            # revisions.
            await held.insert()
            await _commit_bulk_rows(b, pending, held, row=row)
    except BaseException as e:  # re-raised: the chunks of rows that did not land go first
        if isinstance(e, PublicationPending | documents_repo.OlderNotRetired):  # rows in
            unpublished = e if isinstance(e, PublicationPending) else None
            await _beside(unpublished, _rows_in(b, pending, carried, seen, left))
        if pending:
            own = [(s.entry.source_uri, int(s.doc_row["version"])) for s in pending]
            await _undo_unlanded(
                b.input.org, b.input.namespace, own, e, b.now, b.embedder.model_name, held, row
            )
        raise
    # After the try: the rows are in, so nothing past here takes their chunks back.
    await _rows_in(b, pending, carried, seen, left)
    return pending


async def _rows_in(
    b: _Bulk,
    pending: list[_BulkStored],
    carried: Mapping[str, TurnMap],
    seen: Mapping[str, DocumentRow],
    left: Mapping[str, DocumentRow],
) -> None:
    """What follows the document rows of `pending` once they are in, as a single write's
    (`_after_text_row_in`): their windows counted, their turn maps `carried`, and what
    follows their screens over `seen`, the heads they decided over, by source_uri
    (`screening.after_stored`). A deleted document of `left`, at an address the call is
    not served, has its held rows retired but those of the values the entry's own screen
    held, in one statement for all such documents, as private work apart from the request
    (`screening.retire_unserved`). Never raises."""
    org, ns = b.input.org, b.input.namespace
    for s in pending:
        metrics.record_knowledge_windows(s.chunks[0].content_class, len(s.chunks))
    await discussion_writes.record_turn_maps(_carried_pairs(pending, carried))
    uris = [s.entry.source_uri for s in pending]
    await screening.after_stored(org, ns, {u: (b.screens.get(u), seen.get(u)) for u in uris})
    await screening.retire_unserved(
        org, ns, {u: (b.screens.get(u), left[u]) for u in uris if u in left}
    )


def _carried_pairs(
    pending: list[_BulkStored], carried: Mapping[str, TurnMap]
) -> list[tuple[DocumentInsertRow, TurnMap]]:
    return [
        (s.doc_row, carried[s.entry.source_uri]) for s in pending if s.entry.source_uri in carried
    ]


async def _commit_bulk_rows(
    b: _Bulk,
    pending: list[_BulkStored],
    held: screening.HeldWrite = screening.NO_HELD,
    *,
    row: RowSent,
) -> None:
    """The document rows of `pending` in one commit, each over its head, `row` taking what
    the last insert sent. Under the Postgres authority the commit is refused whole when a
    writer that takes no claim (an older build's) moved one of the heads (`HeadMoved`): a
    guarded entry there answers `conflict` and is taken out of `pending`, its address in
    `row.moved`, its chunks dropped and its `held` rows taken back (`_undo_unlanded`), and
    the rest are committed again; an unguarded one refuses the call. The conflict names
    the head read then as the caller is served it (`b.scope`)."""
    org, ns = b.input.org, b.input.namespace
    while pending:
        uris = {s.entry.source_uri for s in pending}
        try:
            with row.sending():
                await documents_repo.insert_many(
                    [s.doc_row for s in pending],
                    admission=b.admission,
                    over={s.entry.source_uri: s.over for s in pending},
                    built_from=[s.built_from for s in pending if s.built_from],
                    retire_older=uris,  # with `replace` or without, as an add's
                    chunked=True,
                )
            return
        except HeadMoved as moved:
            gone = next((s for s in pending if s.entry.source_uri == moved.source_uri), None)
            if gone is None or gone.entry.expected_revision is None:
                raise
            pending.remove(gone)
            row.moved.add(moved.source_uri)
            own = [(moved.source_uri, int(gone.doc_row["version"]))]
            await _undo_unlanded(org, ns, own, moved, b.now, b.embedder.model_name, held, row)
            # A head the caller's labels hide is named as none, as a deleted one is.
            settled = await _settled_after_head_moved(org, ns, moved.source_uri, scope=b.scope)
            b.outcomes[moved.source_uri] = _entry_settled(moved.source_uri, settled)


def _refuse_access_lists(entries: Sequence[Any]) -> None:
    """Refuse the whole call, before any read, for an entry that carries an access list:
    only a mirrored source's upload stores one, and a bulk write names no source."""
    for i, entry in enumerate(entries):
        if entry.access is not None:
            raise ValidationError(
                f"entries[{i}].access: a bulk write names no source, and only an upload "
                "to a mirrored source stores an access list",
                field="source",
                reason="access_needs_source",
            )


async def _screened_entries(
    org: str,
    namespace: str,
    entries: Sequence[_KnowledgeBulkEntry],
    scope: LabelScope | None,
) -> tuple[list[_KnowledgeBulkEntry], dict[str, screening.Screened]]:
    """Each entry with its text, title and description as the screen stores them, and
    what the screen made of each, by source_uri, screened together under the deployment
    default (`screening.screen_texts`), the decisions on its held values read under
    `scope`, the caller's label scope each entry decides over its head with (None: every
    row). An entry the policy refuses refuses the whole call (SecretRefusedError naming
    the entry), as one past the chunk cap does."""
    texts = [(e.source_uri, e.content, e.title, e.description) for e in entries]
    screened = await screening.screen_texts(org, namespace, texts, None, scope)
    out = [
        e.model_copy(update={"content": s.content, "title": s.title, "description": s.description})
        for e, s in zip(entries, screened, strict=True)
    ]
    return out, {e.source_uri: s for e, s in zip(entries, screened, strict=True)}


async def handle_knowledge_bulk_add(
    input: KnowledgeBulkAddInput,
) -> KnowledgeBulkAddOutput:
    """One CH insert for documents, one for all chunks (across all entries).
    Chunking + embedding still per-doc per the configured policy. Each entry replaces
    the document at its source, as an add does; with `replace` an entry its live
    document already matches (`_unchanged`) is neither embedded nor written; so is an
    entry with `expected_revision` the document already holds or whose revision is not
    live. An entry of new text on a repository's document is refused (`_judged`), the
    others proceed. The entries written are stored under their sources' claims, held
    together (`_store_bulk_under_claim`); every entry answers its outcome. Each entry is
    screened first (`_screened_entries`). Each entry decides over the document at its
    address as the caller's label scope of the target serves it (`_Bulk.seen`): one the
    caller is not served is written over as none, under a scope refused where it cannot
    tell the documents its caller reads from those it does not (`write_scope`). A commit
    not yet published raises its refusal with the answer (`pg_lease.answered`), and with
    the failure of the links the call sent (`PublicationPending.unapplied`)."""
    scope = await write_scope(input.org, input.namespace, [e.source_uri for e in input.entries])
    b, stored = await _bulk_write(input, scope=scope)
    input = b.input
    uris = [e.source_uri for e in input.entries]
    applied = _applied_links(b)
    out = KnowledgeBulkAddOutput(
        written=[
            _KnowledgeBulkEntryResult(
                source_uri=s.entry.source_uri,
                doc_id=str(s.doc_row["doc_id"]),
                chunks_created=len(s.chunk_rows),
            )
            for s in stored
        ],
        unchanged=[u for u in uris if input.replace and b.outcomes[u].outcome == "unchanged"],
        skipped_checks_required=[
            DocumentChecksHeld(**entry) for entry in document_gate.held_wire(b.admission)
        ],
        outcomes=[b.outcomes[u] for u in uris],
        sources_linked=sum(len(p.derived_from or ()) for p in applied),
        replaces_linked=sum(len(p.replaces or ()) for p in applied),
        embedding_model=b.embedder.model_name,
        embedding_dim=b.embedder.dim,
    )
    return answered(out, b.unpublished)


async def store_source_batch(
    input: KnowledgeBulkAddInput, source: SourceBatch
) -> SourceBatchStored:
    """A source worker's batch, `input`'s entries in their order, written as
    knowledge.bulk_add writes its entries, with `source`'s additions (`_bulk_write`): the
    entries after the first one it refuses are left out, and nothing else of the call is
    written when the write fails."""
    b, _ = await _bulk_write(input, source)
    return SourceBatchStored(b.outcomes, b.admission)


async def _bulk_write(
    input: KnowledgeBulkAddInput,
    source: SourceBatch | None = None,
    *,
    scope: LabelScope | None = None,
) -> tuple[_Bulk, list[_BulkStored]]:
    """knowledge.bulk_add's write: the call as `_store_bulk_under_claim` left it, with the
    entries stored. `scope`: the caller's label scope of the target, under which each
    entry decides over the document at its address (`_Bulk.seen`); None decides over each
    as read.

    With a `source`, `input` is a source worker's batch, and only then: the rows are written
    as the worker's (`SYNC_WORKER_ACTOR`, the subject in each entry's metadata, as
    `handle_knowledge_upsert`'s `author` writes them); their prior rows are read with
    sequential consistency, and `source.screens` stands for the write's own screen; the
    review judges the entries as `source.review_route`; each check that concerns one entry
    is made in entry order and cuts the batch at the first entry it refuses
    (`_source_checks`), which keeps a `refused` outcome with its error's code while those
    after it get none; the embedding call's length answer is raised as
    EmbedderInputTooLarge, and the model gateway's refusal of it, a wait apart, writes
    nothing and answers each entry to write `refused` with MODEL_CALL_REFUSED, and a call
    not sent for its endpoint is raised (ModelEndpointInsecure); each row stores its access
    list and its extraction's marks; `source.before_store` runs right before anything is
    stored; the inserts run inside `source.commit_guard()`; and the entries of a commit
    whose rows are in answer `published`. A failure of the whole call
    (the turn's guard, a store, the provider, the org's documents limit) raises with nothing
    written. Without a `source`, each of those checks refuses the whole call."""
    _refuse_access_lists(input.entries)
    stamp = authorship(input)
    if source is not None:
        stamp["actor"] = SYNC_WORKER_ACTOR
    uris = [e.source_uri for e in input.entries]
    _refuse_repeated(uris)
    org, ns = input.org, input.namespace
    embedder = await chunk_embedder()
    drafted = await _draft_links(org, ns, stamp, input.entries)
    folded = [
        e.model_copy(
            update={
                "metadata": _worker_stamped(folded_metadata(e), source),
                **drafted.get(e.source_uri, {}),
            }
        )
        for e in input.entries
    ]
    if source is None:
        folded, screens = await _screened_entries(org, ns, folded, scope)
    else:
        screens = _prescreened(folded, source.screens)
    input = input.model_copy(update={"entries": folded})
    sent = [
        link_targets.LinkEntry(e.source_uri, e.derived_from, e.replaces, e.tags)
        for e in input.entries
    ]
    links = dict(zip(uris, await link_targets.resolve_many(org, ns, sent), strict=True))
    # The heads' versions first, as a single write reads them (`prepare_text`). A source
    # worker's batch reads none: its commit decides.
    committed = await documents_repo.head_versions(org, ns, uris) if source is None else {}
    priors = await _bulk_priors(input, uris, source)
    seen, moved, hides = await _bulk_heads_before_claims(org, ns, uris, priors, scope)
    # A worker's item states no author kind, as its put's write (`handle_knowledge_upsert`).
    kind = await writer_author_kind(stamp, "" if source is not None else None)
    b = _Bulk(
        input=input,
        stamp=stamp,
        embedder=embedder,
        priors=priors,
        seen=seen,
        moved_away=moved,
        committed=committed,
        links=links,
        screens=screens,
        writer_kind=kind,
        source=source,
        scope=scope,
        hides_heads=hides,
    )
    # Every entry is checked before any is chunked or embedded: a refusal writes nothing.
    # The review's refusals come first, as for a single write, and refuse only their entry;
    # the entries it holds as drafts are not embedded.
    if source is not None:
        writing, held, windows = await _source_checks(b)
    else:
        (writing, held), windows = await _bulk_checks(b), None
    try:
        embedded = await _embed_entries(b, writing, windows)
    except ModelCallRefused as no:  # re-raised but for a source worker's batch
        if source is None or isinstance(no, ModelCallDeferred | ModelEndpointInsecure):
            raise  # a wait, and a call not sent for its endpoint, end the batch with their code
        # Each entry to write answers the gateway's refusal, as its put would, and the
        # entry the checks cut keeps its own.
        refused = _KnowledgeEntryRefusal(code=ModelCallRefused.code)
        for e in writing:
            revision = write_outcome.live_of(seen.get(e.source_uri)).revision
            b.outcomes[e.source_uri] = _entry_outcome(e.source_uri, "refused", revision, refused)
        return b, []
    b.embedded_at = datetime.now(UTC).replace(tzinfo=None)
    rebuilding = [e for e in input.entries if _rebuilds_entry(b, e.source_uri)]
    stored: list[_BulkStored] = []
    if writing or rebuilding or held:
        if source is not None and source.before_store is not None:
            await source.before_store([e.source_uri for e in (*writing, *rebuilding, *held)])
        stored = await _store_bulk(b, embedded, rebuilding, held)
    own = {s.entry.source_uri: int(s.doc_row["version"]) for s in stored}
    try:
        await _retire_overtaken(org, ns, own, b.now, embedder.model_name, replacing=input.replace)
    except documents_repo.OlderNotRetired:
        if source is None:
            raise
        # The rows are in: the batch's entries are written, as a single write's would be.
    return b, stored


async def _bulk_heads_before_claims(
    org: str,
    ns: str,
    uris: Sequence[str],
    priors: Mapping[str, DocumentRow],
    scope: LabelScope | None,
) -> tuple[dict[str, DocumentRow], frozenset[str], bool]:
    """A bulk write's heads before its claims: of `priors`, the newest row at each of its
    entries' addresses `uris` that holds one, by source_uri, those the call decides over
    (`_Bulk.seen`: `_seen_all` under `scope`), the addresses whose tombstone it reads as
    none (`_Bulk.moved_away`), and whether it may decide over a head it is not served
    (`_Bulk.hides_heads`). Every address of `uris` where the call is served no live
    document is judged, whatever it holds, an empty one included: a tombstone a labelled
    write left there is none (`documents.moved_away`). The call may decide over such a
    head when its scope leaves a row of the target out or the target may hold such a
    tombstone (`documents.judges_deleted_heads`), decided by no row."""
    seen = await _seen_all(org, priors, scope)
    none = [u for u in uris if not _live_id(seen.get(u))]
    moved = frozenset(await documents_repo.moved_away(org, ns, none, scope))
    seen = {uri: head for uri, head in seen.items() if uri not in moved}
    hides = scope is not None and (
        scope.leaves_out(ns) or await documents_repo.judges_deleted_heads(org, ns)
    )
    return seen, moved, hides


async def _bulk_priors(
    input: KnowledgeBulkAddInput, uris: list[str], source: SourceBatch | None
) -> dict[str, DocumentRow]:
    """Each entry's newest row, superseded included, by source_uri, from one read: a
    source worker's batch's with sequential consistency, so a replica behind the turn's
    own writes answers no older row, else under the entries' guards (`_guarded_reads`)."""
    # not served: a write's prior rows; the write serves no text
    with own_write_reads() if source is not None else _guarded_reads(input.entries):
        return {
            d.source_uri: d
            for d in await documents_repo.get_many_by_uris(
                input.org, input.namespace, uris, include_superseded=True
            )
        }


async def _bulk_checks(b: _Bulk) -> tuple[list[_KnowledgeBulkEntry], list[_KnowledgeBulkEntry]]:
    """knowledge.bulk_add's checks before any entry is embedded, setting `b.plans`,
    `b.outcomes`, `b.admission` and `b.carried`: when the call may decide over a head it is
    not served (`_Bulk.hides_heads`), the entries over a document the caller is not served that a
    hold keeps (`_unserved_held`, from the target's holds, which such a call reads
    whatever its entries are over, `_target_holds`), then the review's refusals
    (`_judged`), each refusing only its entry, the plans, the held tags, the required
    suites (`_kept_back`) and the org's documents limit, the last three refusing the
    whole call. Answers the entries to write and those held as drafts. Each entry is
    decided over its row in `b.seen`; the held tags and the revision it numbers read its
    row as read."""
    input, seen, stamp = b.input, b.seen, b.stamp
    org, ns = input.org, input.namespace
    unserved: dict[str, _KnowledgeBulkEntryOutcome] = {}
    if b.hides_heads:
        holds = await _target_holds(org, naming.target_of(ns))
        unserved = _unserved_held(input.entries, b.priors, seen, holds)
    entries = [e for e in input.entries if e.source_uri not in unserved]
    judged = await _judged(input, entries, seen, stamp["actor"], b.links)
    kept = [e for e in entries if e.source_uri not in judged.refused]
    b.plans = _bulk_plans(input, kept, seen, stamp, b.writer_kind, b.priors)
    await _entries_holds_kept(org, ns, kept, b.priors, seen, named=len(input.entries))
    b.outcomes, b.admission = await _kept_back(
        input, kept, seen, b.embedder.model_name, stamp, b.writer_kind, judged.drafts
    )
    b.outcomes.update(judged.refused)
    b.outcomes.update(unserved)
    held = [e for e in kept if e.source_uri in judged.drafts and e.source_uri not in b.outcomes]
    writing = [
        e for e in kept if e.source_uri not in b.outcomes and e.source_uri not in judged.drafts
    ]
    # Before any entry is embedded: an entry over a head the read left out is not written.
    b.outcomes.update(await _entries_left_out(org, ns, b.committed, writing, b.priors, seen))
    writing = [e for e in writing if e.source_uri not in b.outcomes]
    new_sources = sum(documents_repo.new_source(seen.get(e.source_uri)) for e in writing)
    await org_quota.refuse(org, org_quota.DOCUMENTS, new_sources)
    b.carried = await discussion_writes.carried_maps(
        [(seen.get(e.source_uri), e.content, e.metadata) for e in writing]
    )
    return writing, held


def _worker_stamped(metadata: dict[str, Any], source: SourceBatch | None) -> dict[str, Any]:
    """`metadata` naming the worker subject a source worker's batch writes for, as
    `_upsert_stamp` names a put's; as it is for any other bulk write."""
    if source is None:
        return metadata
    return {**metadata, "source_worker_subject": source.author}


def _prescreened(
    entries: Sequence[_KnowledgeBulkEntry], screens: Mapping[str, screening.Screened]
) -> dict[str, screening.Screened]:
    """A source worker's screens of `entries`, by source_uri, each entry sending the text
    its screen left. An entry with none, or with other text, is a caller's error: the
    batch never embeds a text it did not screen."""
    out: dict[str, screening.Screened] = {}
    for e in entries:
        s = screens.get(e.source_uri)
        if s is None or s.content != e.content:
            raise RuntimeError("a source batch entry is not the text its screen left")
        out[e.source_uri] = s
    return out


def _cut_at(entries: Sequence[_KnowledgeBulkEntry], refused: Collection[str]) -> int:
    """The index of the first of `entries` named in `refused`; their count for none."""
    return next((i for i, e in enumerate(entries) if e.source_uri in refused), len(entries))


def _refused_by(
    uri: str, head: DocumentRow | None, no: LoomServerError
) -> _KnowledgeBulkEntryOutcome:
    """The `refused` outcome of the entry at `uri` that `no` refuses alone."""
    why = _KnowledgeEntryRefusal(code=no.code, reason=str(no.extra.get("reason") or ""))
    return _entry_outcome(uri, "refused", write_outcome.live_of(head).revision, why)


async def _source_checks(
    b: _Bulk,
) -> tuple[
    list[_KnowledgeBulkEntry],
    list[_KnowledgeBulkEntry],
    list[_Windows],
]:
    """A source worker's batch checked in entry order before any entry is embedded,
    setting `b.plans`, `b.outcomes`, `b.admission` and `b.carried`: the review's refusals
    (`_judged`), each entry's plan and storable row (`_plan`, `check_storable`), the
    held-tag check, read only for an entry that drops a `source:*` tag of its prior row,
    the required suites (`_kept_back`, CHECKS_REQUIRED) and the chunk cap. The batch is
    cut at the first entry a check refuses, which answers `refused` with its error's
    code; the entries after it are dropped with no outcome. The org's documents limit
    refuses the whole call. Answers the entries to write, those held as drafts and the
    windows of each entry to write, aligned. A worker's batch has no label scope, so it
    decides over each row as read (`b.seen` holds every row of `b.priors`)."""
    input, priors, stamp = b.input, b.priors, b.stamp
    org, ns = input.org, input.namespace
    # Each check cuts the batch at an entry and drops every entry after it, so `kept` is
    # always the call's first entries: `cut` and the windows' cut index it by an entry's
    # place in the call, which a check that dropped one entry alone would break.
    kept = list(input.entries)
    place = {e.source_uri: i for i, e in enumerate(kept)}  # the call's order

    def cut(i: int, outcome: _KnowledgeBulkEntryOutcome) -> None:
        for e in kept[i + 1 :]:
            b.outcomes.pop(e.source_uri, None)
        b.outcomes[kept[i].source_uri] = outcome
        del kept[i:]

    judged = await _judged(input, kept, priors, stamp["actor"], b.links, route=b.route)
    if (i := _cut_at(kept, judged.refused)) < len(kept):
        cut(i, judged.refused[kept[i].source_uri])
    for i, e in enumerate(kept):
        uri, prior = e.source_uri, priors.get(e.source_uri)
        try:
            b.plans[uri] = _plan(prior, e, stamp, kind=b.writer_kind)
            documents_repo.check_storable(
                [{**b.plans[uri].author, "org": org, "namespace": ns, "source_uri": uri}]
            )
            await legal_holds.assert_tags_kept(org, ns, {uri: (prior, e.tags)})
        except (ValidationError, LegalHoldError) as no:
            cut(i, _refused_by(uri, prior, no))
            break
    settled, b.admission = await _kept_back(
        input, kept, priors, b.embedder.model_name, stamp, b.writer_kind, judged.drafts
    )
    b.outcomes.update(settled)
    held_back = {u for u, o in settled.items() if o.outcome == "refused"}
    if (i := _cut_at(kept, held_back)) < len(kept):
        cut(i, settled[kept[i].source_uri])
    held = [e for e in kept if e.source_uri in judged.drafts and e.source_uri not in b.outcomes]
    writing = [
        e for e in kept if e.source_uri not in b.outcomes and e.source_uri not in judged.drafts
    ]
    new_sources = sum(documents_repo.new_source(priors.get(e.source_uri)) for e in writing)
    await org_quota.refuse(org, org_quota.DOCUMENTS, new_sources)
    b.carried = await discussion_writes.carried_maps(
        [(priors.get(e.source_uri), e.content, e.metadata) for e in writing]
    )
    windows: list[_Windows] = []
    for e in writing:
        uri = e.source_uri
        try:
            windows.append(
                await _entry_windows(
                    org,
                    ns,
                    place[uri],
                    e,
                    b.embedder,
                    priors.get(uri),
                    b.plans[uri],
                    b.carried.get(uri),
                    b.screens.get(uri),
                    b.hidden(uri),
                    b.unfurled(uri, priors.get(uri), e.content),
                )
            )
        except ValidationError as no:
            cut(place[uri], _refused_by(uri, priors.get(uri), no))
            break
    writing = writing[: len(windows)]
    held = [e for e in held if place[e.source_uri] < len(kept)]
    return writing, held, windows


async def handle_knowledge_bulk_add_op(input: KnowledgeBulkAddInput) -> KnowledgeBulkAddOutput:
    """knowledge.bulk_add over the wire: each entry labelled on its own before anything is
    written, from one read of the request's run evidence (`labels.one_call`) and the label
    of the document the caller is served at its address (version and label columns
    only). An entry whose label a write of it alone would refuse answers `refused` with
    that refusal's code, reason and message, and the others are stored. An entry whose
    label names no namespace and drops none is written with the rest
    (`handle_knowledge_bulk_add`); one whose label does is written alone, as
    knowledge.upsert stores a labelled write (`_bulk_entry_alone`), `labels.ALONE_AT_ONCE`
    at once: the first `labels.ALONE_MAX` of them, each one past them refused
    `labelled_entries_over_limit`. The link counts, `unchanged` and
    `skipped_checks_required` take in the entries written alone, in request order, and
    `labels_applied` counts the entries whose `labels` were applied. The batch leaves one
    audit row (`_audit_batch`), each entry written alone its own. A failed read refuses
    the whole call before any write, the target's holds that every entry written alone
    decides over included (`_target_holds`, read once for them), and so does a label
    scope that cannot tell the documents its caller reads from those it does not, before
    any of them is read (`write_scope`); a 5xx of an entry
    written alone fails the call once the batch and every other entry written alone have
    ended, which a retry restates. A write committed but not yet published stops no
    other: once every entry has ended and none failed, the call answers its refusal, which
    names the entries refused. Links of an entry that failed to apply beside it are such
    a failure. In an org that may hold a labelled row the answer carries no store part in
    its `Server-Timing` (`request_work.withhold_store_parts_in`), as knowledge.upsert's:
    the entries' reads of their addresses read the documents there, served or not."""
    await request_work.withhold_store_parts_in(input.org)
    _refuse_access_lists(input.entries)
    uris = [e.source_uri for e in input.entries]
    _refuse_repeated(uris)
    # A list past its setting is refused before the labels read each entry's sources.
    link_targets.check_lengths(
        [link_targets.LinkEntry(e.source_uri, e.derived_from, e.replaces) for e in input.entries],
        bulk=True,
    )
    # Refused on the scope alone before any row is read: it may hide rows the caller reads.
    await write_scope(input.org, input.namespace, uris)
    served = await source_claims.served_documents(input.org, input.namespace, uris)
    ctx = write_labels.WriteContext.current(
        input.org,
        input.namespace,
        KNOWLEDGE_BULK_ADD,
        user_id=authorship(input)["user_id"],
        requested=input.per_item_outcome,
    )
    with write_labels.one_call():
        found = [
            await write_labels.entry_label(
                ctx,
                write_labels.Declared.of(e, _refs(input.namespace, e.derived_from)),
                replaced=_row_label(served.get(e.source_uri)),
                served=served.get(e.source_uri),
            )
            for e in input.entries
        ]
    outcomes, plain, apart = _split_bulk_entries(input.entries, found)
    if apart:  # once, before any write: the entries written alone run side by side
        await _target_holds(input.org, naming.target_of(input.namespace))
    batch = input.model_copy(update={"entries": [e for e, _ in plain]})
    out, unpublished = await _write_batch(batch, [f for _, f in plain])
    # A label that carries items is stored apart, so a batch entry's `written` row answers
    # no per-item outcome.
    batch_labels = {e.source_uri: f for e, f in plain}
    for o in out.outcomes or ():
        if o.written or o.outcome == "draft":
            write_labels.count_stored(KNOWLEDGE_BULK_ADD, batch_labels[o.source_uri])
        update = write_labels.reply_fields(batch_labels[o.source_uri], stored=o.written)
        outcomes[o.source_uri] = o.model_copy(update=update)
    written = {w.source_uri: w for w in out.written}
    ended = await bounded_gather(
        write_labels.ALONE_AT_ONCE,
        [_bulk_entry_alone(ctx, input, e, label, written) for e, label in apart],
        return_exceptions=True,
    )
    unapplied = unpublished.unapplied if unpublished is not None else None
    _raise_failed([unapplied, *ended])
    unpublished = next((e for e in ended if isinstance(e, PublicationPending)), unpublished)
    held = list(out.skipped_checks_required)
    for (e, _), got in zip(apart, ended, strict=True):
        if isinstance(got, BaseException):
            continue  # committed and not yet published: the call answers its refusal
        o, entry_held = got
        held.extend(entry_held)
        outcomes[e.source_uri] = o
        if o.written or o.outcome == "unchanged":
            # As the batch counts the links of an entry written or rebuilt.
            out.sources_linked = (out.sources_linked or 0) + len(e.derived_from or ())
            out.replaces_linked = (out.replaces_linked or 0) + len(e.replaces or ())
    if unpublished is not None:
        known = not plain or out.outcomes is not None
        raise _naming_refused(unpublished, uris, outcomes) if known else unpublished
    out.written = [written[u] for u in uris if u in written]
    out.outcomes = [outcomes[u] for u in uris]
    place = {u: n for n, u in enumerate(uris)}
    out.skipped_checks_required = sorted(held, key=lambda h: place[h.source_uri])
    out.unchanged = [u for u in uris if input.replace and outcomes[u].outcome == "unchanged"]
    out.labels_applied = sum(
        e.labels is not None and isinstance(f, LabelSet)
        for e, f in zip(input.entries, found, strict=True)
    )
    out.applied = write_labels.per_item_applied(f for f in found if isinstance(f, LabelSet))
    return out


def _split_bulk_entries(
    entries: Sequence[_KnowledgeBulkEntry], found: Sequence[LabelSet | ValidationError]
) -> tuple[
    dict[str, _KnowledgeBulkEntryOutcome],
    list[tuple[_KnowledgeBulkEntry, LabelSet]],
    list[tuple[_KnowledgeBulkEntry, LabelSet]],
]:
    """The refused entries' outcomes, the entries written with the batch, and the first
    `labels.ALONE_MAX` entries whose label stores them alone; each one past those is
    refused `labelled_entries_over_limit`."""
    outcomes: dict[str, _KnowledgeBulkEntryOutcome] = {}
    plain: list[tuple[_KnowledgeBulkEntry, LabelSet]] = []
    apart: list[tuple[_KnowledgeBulkEntry, LabelSet]] = []
    for e, f in zip(entries, found, strict=True):
        if isinstance(f, ValidationError):
            outcomes[e.source_uri] = _refused_as_alone(e.source_uri, f)
        else:
            (apart if write_labels.carries_label(f) else plain).append((e, f))
    past = write_labels.past_alone_max()
    for e, _ in apart[write_labels.ALONE_MAX :]:
        outcomes[e.source_uri] = _refused_as_alone(e.source_uri, past)
    return outcomes, plain, apart[: write_labels.ALONE_MAX]


async def _write_batch(
    batch: KnowledgeBulkAddInput, found: Sequence[LabelSet]
) -> tuple[KnowledgeBulkAddOutput, PublicationPending | None]:
    """`batch`, whose entries are labelled `found`, on the batch path with its audit row
    (`_audit_batch`), and its refusal when it is committed but not yet published: the
    answer then has no outcomes when the refusal does not know them. No entries write
    nothing."""
    unpublished: PublicationPending | None = None
    out: KnowledgeBulkAddOutput | None = None
    if batch.entries:
        try:
            out = await handle_knowledge_bulk_add(batch)
        except PublicationPending as e:
            out, unpublished = e.answer, e
    if out is None:
        embedder = get_embedder()
        return KnowledgeBulkAddOutput(
            written=[],
            sources_linked=0,
            replaces_linked=0,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dim,
        ), unpublished
    await _audit_batch(batch, out, found)
    return out, unpublished


def _raise_failed(ended: Sequence[object]) -> None:
    """Raise the first failure in `ended` that is no refusal of a write committed but not yet
    published: its entry is not stored, or its links are not applied, and that refusal, which
    the call would answer instead, forbids the retry that does it."""
    for got in ended:
        if isinstance(got, BaseException) and not isinstance(got, PublicationPending):
            raise got


def _naming_refused(
    unpublished: PublicationPending,
    uris: Sequence[str],
    outcomes: Mapping[str, _KnowledgeBulkEntryOutcome],
) -> PublicationPending:
    """`unpublished` naming the entries that stored nothing: each one refused, by its reason
    or code (`labels.refusal_word`), and each `conflict`."""

    def why(o: _KnowledgeBulkEntryOutcome) -> str:
        no = o.refused
        return write_labels.refusal_word(no.code, no.reason) if no is not None else o.outcome

    return unpublished.naming(
        (i, u, why(o))
        for i, u in enumerate(uris)
        if (o := outcomes.get(u)) is not None and o.outcome in ("refused", "conflict")
    )


def _row_label(row: DocumentRow | Mapping[str, Any] | None) -> RowLabel | None:
    """The label of a served document (its row, or its version and label columns), None
    for none."""
    return None if row is None else label_rules.row_label(row)


async def _audit_batch(
    batch: KnowledgeBulkAddInput, out: KnowledgeBulkAddOutput, found: Sequence[LabelSet]
) -> None:
    """The one audit row of the entries of `batch` (each labelled `found`) the batch path
    stored, published or held as a draft, as memory.bulk_set leaves for its batch: the
    addresses and revisions of the first `labels.AUDITED_ENTRIES` of them, the writer rule
    and kind and, by address, the other label fields of each of those whose label is not
    computed from the writer's reads alone (`labels.bulk_audit_fields`), and the labels
    the request noted at the address of every one it counts (`audit_label.noted_labels`),
    so the row is served only to a reader of each. None when it stored nothing."""
    revisions = {
        o.source_uri: o.revision for o in out.outcomes or () if o.written or o.outcome == "draft"
    }
    stored = [
        (e, f) for e, f in zip(batch.entries, found, strict=True) if e.source_uri in revisions
    ]
    if not stored:
        return
    named = stored[: write_labels.AUDITED_ENTRIES]
    subject: dict[str, Any] = {
        "count": len(stored),
        "source_uris": [e.source_uri for e, _ in named],
        "revisions": [revisions[e.source_uri] for e, _ in named],
        **write_labels.bulk_audit_fields([(e.source_uri, f) for e, f in named]),
    }
    # The labels noted at every address `count` counts, named or not.
    every = {**subject, "source_uris": [e.source_uri for e, _ in stored]}
    subject[audit_label.FIELD] = audit_label.noted_labels(batch.org, batch.namespace, every)
    await audit.emit(
        event_type=KNOWLEDGE_BULK_ADD,
        org=batch.org,
        namespace=batch.namespace,
        actor=writer_actor() or "-",
        subject=subject,
    )


def _refused_as_alone(uri: str, e: HTTPException | LoomServerError) -> _KnowledgeBulkEntryOutcome:
    """The outcome of an entry its label, or its write alone, refused with the 4xx `e`: the
    code, reason and message it would answer alone, the message as the request's transport
    words it (`labels.refused_detail`)."""
    detail = write_labels.refused_detail(e)
    return _KnowledgeBulkEntryOutcome(
        source_uri=uri,
        outcome="refused",
        revision=0,
        written=False,
        refused=_KnowledgeEntryRefusal(
            code=str(detail.get("code", "")),
            reason=str(detail.get("reason", "")),
            refused_action=str(detail.get("refused_action", "") or "bulk_add"),
            message=str(detail.get("message", "")),
        ),
    )


async def _bulk_entry_alone(
    ctx: write_labels.WriteContext,
    input: KnowledgeBulkAddInput,
    e: _KnowledgeBulkEntry,
    label: LabelSet,
    written: dict[str, _KnowledgeBulkEntryResult],
) -> tuple[_KnowledgeBulkEntryOutcome, list[DocumentChecksHeld]]:
    """`e` written alone under `label` as knowledge.upsert stores a labelled write
    (`_labelled` over the address's documents under both names, `_write_labelled`), its
    result added to `written`, with how its per-item reads stored it
    (`write_labels.per_item_fields`), when it stored the document: its outcome, which says
    it for an entry held as a draft, and a required suite's hold, which the caller lists
    where the batch lists it. A 4xx refusal of it (a required suite, a protected document,
    the review, an invalid field) answers as the batch answers one. A 5xx fails the call."""
    from fastapi import HTTPException
    from pydantic import ValidationError as InvalidBody

    try:
        body = KnowledgeUpsertInput.model_validate(
            {
                **input.model_dump(include=_BULK_CALL_FIELDS),
                **e.model_dump(include=_BULK_ENTRY_FIELDS),
            }
        )
    except InvalidBody as err:
        refused = ValidationError(validation_error_text(err.errors()))
        return _refused_as_alone(e.source_uri, refused).model_copy(
            update=write_labels.reply_fields(label, stored=False)
        ), []
    try:
        pair = await source_claims.document_pair(input.org, input.namespace, e.source_uri)
        w = await _labelled(ctx, body, label, pair)
        r = await _write_labelled(
            KNOWLEDGE_BULK_ADD, w, duplicate_hints=False, review_route=KNOWLEDGE_BULK_ADD
        )
    except (HTTPException, LoomServerError) as err:
        if err.status_code >= 500:
            raise
        held = (
            [DocumentChecksHeld(**h.wire(narrowed=err.narrowed)) for h in err.held]
            if isinstance(err, ChecksRequiredError)
            else []
        )
        return _refused_as_alone(e.source_uri, err).model_copy(
            update=write_labels.reply_fields(label, stored=False)
        ), held
    if r.written:
        written[e.source_uri] = _KnowledgeBulkEntryResult(
            source_uri=e.source_uri,
            doc_id=r.doc_id,
            chunks_created=r.chunks_created,
            **write_labels.per_item_fields(w.label),
        )
    return _KnowledgeBulkEntryOutcome(
        source_uri=e.source_uri,
        outcome=_bulk_outcome(r),
        revision=r.revision or 0,
        written=bool(r.written),
        conflict=r.conflict,
        current=r.current,
        # Only the note an entry of the batch carries: an upsert's has others.
        note=r.note if r.note == _unpublished_text(e.source_uri) else "",
        draft_id=r.draft_id,
        content_sha256=r.content_sha256,
        anchor_warnings=r.anchor_warnings,
        properties_skipped=r.properties_skipped,
        link_warnings=r.link_warnings,
        marks_cleared=r.marks_cleared,
        marks_open=r.marks_open,
        **write_labels.reply_fields(w.label, stored=bool(r.written)),
        # A draft has no `written` row, so its outcome says how it is kept.
        **(write_labels.per_item_fields(w.label) if r.outcome == "draft" else {}),
    ), []


def _bulk_outcome(r: KnowledgeUpsertOutput) -> write_outcome.BulkOutcome:
    """An upsert's outcome as a bulk entry answers it; an upsert answers no other."""
    match r.outcome:
        case "published" | "unchanged" | "conflict" | "draft" as outcome:
            return outcome
        case _:
            raise AssertionError(f"knowledge.upsert answered outcome {r.outcome!r}")


# The fields of a bulk add's call and of its entry that a labelled entry's write alone
# takes as its own.
_BULK_CALL_FIELDS: Final[set[str]] = set(KnowledgeUpsertInput.model_fields) & (
    set(KnowledgeBulkAddInput.model_fields) - {"entries"}
)
_BULK_ENTRY_FIELDS: Final[set[str]] = set(KnowledgeUpsertInput.model_fields) & set(
    _KnowledgeBulkEntry.model_fields
)


# ============================================================
# knowledge.bulk_delete — batched tombstone
# ============================================================


async def handle_knowledge_bulk_delete(
    input: KnowledgeBulkDeleteInput,
    *,
    review_route: str = "knowledge.bulk_delete",
    over: Mapping[str, int] | None = None,
) -> KnowledgeBulkDeleteOutput:
    """Delete the listed sources: one tombstone row per live document in a single
    commit, whose publication retires each source's chunks up to its tombstone, as
    `knowledge.delete` does, chunks or none, with its second look once the rows are in
    (`_retire_late_chunks`). First it retires the leftovers of an already-deleted
    source up to that tombstone (`_retire_leftovers`; one written again meanwhile by a
    write that takes no claim counts 0), and a source with no document row's old enough chunks
    (`_retire_orphans`), as `knowledge.delete` does. Answers per-uri chunk counts, and deletes
    the datasets of the versions the tombstones retire. It holds every source's claim, as
    `knowledge.delete` holds one, and every read is sequentially consistent, as
    `knowledge.delete`'s. A document under legal hold refuses the whole call first, and
    an agent's call naming a protected document is refused whole before anything goes
    (423, naming up to ten refused sources); `review_route` as `knowledge.delete`'s.
    `over` is, for an in-process deleter that decided on a read of its own before the
    call, the version of each source's newest row it read, a deleted one included, as
    `insert_many`'s `over` names it; a source `over` does not name counts 0, as one with
    no row does. A source whose newest row under the claim is at another version refuses
    the call (`HeadMoved`, 409, the least such address) before anything is recorded,
    retired or deleted. Never a field of the op. It reads and deletes the documents of
    `input.namespace` whatever a reader may see: the in-process removals call it, and the
    op's caller goes through `handle_knowledge_bulk_delete_op`."""
    uris = list(dict.fromkeys(input.source_uris))  # a source named twice is deleted once
    writer = writer_actor()
    for uri in uris:  # a live source's schema card refuses the whole call
        require_live_card_writer(uri, writer)
    await legal_holds.assert_not_held(input.org, input.namespace, uris, verb="delete")
    with own_write_reads():
        async with source_claims.holding_sources(input.org, input.namespace, uris):
            return await _bulk_delete(input, uris, review_route, over)


async def handle_knowledge_bulk_delete_op(
    input: KnowledgeBulkDeleteInput,
) -> KnowledgeBulkDeleteOutput:
    """knowledge.bulk_delete over the wire: `handle_knowledge_bulk_delete` of each
    address as the caller's label scope of the target serves it, removing at each address
    what `knowledge.delete` removes there. A scope that cannot tell the documents its
    caller reads from those it does not refuses the call before any row is read
    (`write_scope`, 503 `label_state_unavailable`): under it a document the caller reads
    would be taken for one it is not served, removed unjudged and answered as a missing
    one. An address is one document across the namespace and its derived shadow
    (`write_labels.document_pairs`): the call deletes the live one its caller is served,
    under the name it is stored under, judged by the namespace's rules, and counts that
    name's chunks. An older document under the other name that the caller's labels admit,
    which reads would serve next, is judged with it, so a protected one refuses the call
    first, and goes once the call's passes went, uncounted (`_remove_unserved`): one that
    stays fails the call. Beside a person's kept version the
    caller is served, nothing else goes. An address where the caller is served no live
    document answers as a missing one: a document there the caller is not served is
    neither judged nor counted, a deleted head of the namespace's that the caller is not
    served is not deleted again (its leftover chunks and datasets stay), and no chunk of
    the namespace's at an address whose newest head there, live or deleted, the caller is
    not served is answered, retired or taken for an orphan: those chunks are left for
    whoever is served that head. Under the Postgres authority such a head ClickHouse does
    not hold refuses nothing at an address where the caller is served no live document,
    which goes as it goes without that head but for its chunks (`_bulk_delete_served`).
    Once the passes decided the answer, still under the claims and before the answer goes
    out, the live documents the caller is not served at the named addresses, beside a
    document it is served or at an address served none, go as private work
    (`_remove_hidden_many`), a hold on one keeping it and a failure logged and leaving it:
    the answer, the audit row and every figure the request counts are those of the call
    with none of them. In an org that may hold a labelled row the request holds its store
    figures back from its first statement (`request_work.withhold_store_parts_in`), as
    `knowledge.bulk_add`'s does: the hold check before the claims and the namespace's
    read under them take each address's head whatever label columns it carries, counted
    in the request, and the decision rests on the org alone. The namespace's legal holds
    are checked before the claims on the namespace's heads, read through the caller's
    label scope (a hold reaches a document the caller is not served only by its address,
    as it reaches a missing one), and again under the claims on the own source tags of
    each served shadow document and each shadow document removed with a served one. The
    governance record names every address and is filed under the namespace; each removal
    after the passes files its own, as `knowledge.delete`'s do. The served shadow
    documents are deleted in a commit of their own, before the namespace's: a refusal of
    the second leaves the first in place and removes nothing after them, so the call can
    partly succeed, and a resend of it then deletes the namespace's document at an address
    whose shadow document went, which `knowledge.delete` removes in its first call. A pass
    whose publication is owed (PublicationPending) still lets what follows it run, the
    removals after the passes included, then is raised; a refused namespace pass answers
    its own refusal instead."""
    await request_work.withhold_store_parts_in(input.org)
    uris = list(dict.fromkeys(input.source_uris))  # a source named twice is deleted once
    org = input.org
    writer = writer_actor()
    for uri in uris:  # a live source's schema card refuses the whole call
        require_live_card_writer(uri, writer)
    scope = await write_scope(org, input.namespace, uris)
    await legal_holds.assert_not_held(org, input.namespace, uris, verb="delete", scope=scope)
    with own_write_reads():
        async with source_claims.holding_sources(org, input.namespace, uris):
            return await _bulk_delete_served(input, uris, scope)


async def _bulk_delete_served(
    input: KnowledgeBulkDeleteInput, uris: list[str], scope: LabelScope
) -> KnowledgeBulkDeleteOutput:
    """`handle_knowledge_bulk_delete_op` under its claims: each address's live documents under the
    namespace and under its derived shadow, read whatever `scope`, the caller's label scope of
    the target, reads there, split by that scope; the served ones in the shadow deleted first,
    then the served ones in the namespace and the addresses served none, as `_bulk_delete`
    deletes them (`_bulk_passes`), then what `knowledge.delete` removes beside them at each
    address (`_rest_of`, `_remove_rests`). An address whose namespace head, live or deleted, the
    caller is not served, with none served, is read, checked and counted as a missing one is,
    and the figures dropped: no statement the call sends depends on that head. So is one whose
    head is a tombstone a labelled write left when it moved the document into the shadow, which
    the caller does not read the moved row of (`documents.moved_away`, which judges every
    address served none). An address whose head under the namespace is one the read leaves out
    (`_heads_above`, under the Postgres authority) that the caller is not served
    (`_may_serve_head`), with no live document served there, goes as it goes with no head above
    it, no refusal telling that head from none and a deleted head the caller is served deleted
    again, but for its chunks: they are counted with the rest's and the figures dropped, and
    none is retired, as under a head the caller is not served that the read answered."""
    # not served: a write's prior rows; the write serves no text
    org, ns = input.org, input.namespace
    target = naming.target_of(ns)
    shadow = naming.shadow_of(target)  # where every served document `apart` is stored
    latest = await documents_repo.get_many_by_uris(org, ns, uris, include_superseded=True)
    # Whatever the scope reads there, as `knowledge.delete` reads it: uncounted in the
    # request (`documents._newest`).
    shadowed = await documents_repo.get_many_by_uris(org, shadow, uris)
    groups: dict[str, list[DocumentRow]] = {}
    for d in (*latest, *shadowed):
        if d.superseded_at is None:
            groups.setdefault(d.source_uri, []).append(d)
    pairs = await write_labels.document_pairs(org, groups, scope)
    served = {uri: head for uri, p in pairs.items() if (head := p.served) is not None}
    # What `knowledge.delete` removes at each address beside the document it deletes: the
    # other name's copy the caller reads, and the documents it is not served, at an address
    # served none too.
    rests = {u: _rest_of(pairs[u]) for u in uris if u in pairs}
    # The namespace's deleted heads at addresses served none, as the caller is served them.
    deleted = {
        d.source_uri: d
        for d in latest
        if d.superseded_at is not None and d.source_uri not in served
    }
    seen = await _seen_all(org, deleted, scope)
    # A tombstone a labelled write left is no head the caller is served: every address
    # served none is judged, whatever it holds.
    none = [u for u in uris if u not in served]
    moved = await documents_repo.moved_away(org, ns, none, scope, own_write=True)
    seen = {uri: head for uri, head in seen.items() if uri not in moved}
    # Each address served none whose namespace head, live or deleted, the caller is not
    # served, at that head's version: it is left as it is, and its chunks are no orphans.
    hidden = {
        uri: d.version
        for uri, p in pairs.items()
        if uri not in served
        for d in p.hidden
        if d.namespace == ns
    } | {uri: d.version for uri, d in deleted.items() if uri not in seen}
    apart = [served[u] for u in uris if u in served and served[u].namespace != ns]
    here = [u for u in uris if u not in hidden and (u not in served or served[u].namespace == ns)]
    # The check before the claims read the namespace's heads alone: each served shadow
    # document and each one removed with a served one is checked on its own source tags.
    if checked := [*apart, *(d for r in rests.values() for d in r.admitted if d.namespace != ns)]:
        names = {d.source_uri: frozenset(source_names_of(d.tags)) for d in checked}
        await legal_holds.assert_not_held(
            org, ns, list(names), verb="delete", named=len(uris), prior_names=names, scope=scope
        )
    acted = set(here)
    rows = [d for d in latest if d.source_uri in acted]
    # Every address the namespace's pass deletes, live ones too, as `_bulk_delete` reads,
    # and each hidden one at the version read.
    read = dict.fromkeys(here, 0) | hidden | {d.source_uri: d.version for d in rows}
    above = await _heads_above(org, ns, read)
    # A head above the read that the caller is not served, at an address with no live
    # document it is served under the namespace, refuses nothing, and the address goes as it
    # goes with no head above it, but its chunks are neither answered nor retired: they are
    # left for whoever is served that head.
    unseen = {
        u for u, head in above.items() if u not in served and not _may_serve_head(head, ns, scope)
    }
    if kept := min(above.keys() - unseen, default=None):
        raise await head_refusal(org, ns, kept)
    unserved = sorted(hidden.keys() | unseen)
    if apart and (
        kept := await unpublished_head(org, shadow, {d.source_uri: d.version for d in apart})
    ):
        raise await head_refusal(org, shadow, kept)
    await document_rules.judge_all(
        "knowledge.bulk_delete",
        org=org,
        namespace=target,
        targets=[(u, d) for u in uris if u in served for d in (served[u], *rests[u].admitted)],
        actor=document_rules.review_actor(),
    )
    counts, pending = await _bulk_passes(
        org, ns, uris, rows, apart=(shadow, apart), here=here, unserved=unserved
    )
    # The passes decided the answer, as `knowledge.delete`'s own steps decide its.
    await _remove_rests(org, target, [rests[u] for u in uris if u in rests])
    if pending is not None:
        raise pending
    return _bulk_delete_answer(input, counts)


async def _bulk_passes(
    org: str,
    ns: str,
    uris: list[str],
    rows: list[DocumentRow],
    *,
    apart: tuple[str, list[DocumentRow]],
    here: list[str],
    unserved: list[str],
) -> tuple[dict[str, int], PublicationPending | None]:
    """The deletes of `_bulk_delete_served` inside the call's one removal, whose record
    names every address of `uris`: the served documents of `apart`, all under the
    namespace's derived shadow it names, in a commit of their own, then the namespace's
    addresses `here`, whose latest rows are `rows`, with `unserved`'s chunks counted and
    their figures dropped (`_delete_stored`). Answers the chunks each address's delete
    retired, and the PublicationPending of a pass committed with its publication owed,
    which lets what follows it run; any other refusal raises, a shadow commit before it
    staying."""
    counts: dict[str, int] = {}
    pending: PublicationPending | None = None
    shadow, docs_apart = apart
    # Recorded once the call is allowed, every named address found or not.
    async with _removal("knowledge.bulk_delete", org, ns, uris):
        # The shadow's first: a namespace pass with no live document writes the record
        # before anything else, which a refused shadow commit after it would leave for a
        # call that removed nothing.
        if docs_apart:
            uris_apart = [d.source_uri for d in docs_apart]
            try:
                counts |= await _delete_stored(org, shadow, uris_apart, docs_apart)
            except PublicationPending as e:  # committed: the lanes publish it
                pending = e
        if here or unserved:
            try:
                counts |= await _delete_stored(org, ns, here, rows, unserved=unserved)
            except PublicationPending as e:  # committed: the lanes publish it
                pending = e
    return counts, pending


async def _remove_rests(org: str, target: str, rests: Sequence[_Rest]) -> None:
    """`_remove_rest` of each of `rests`, a bulk delete's addresses under `target` and its
    derived shadow once its passes decided its answer, under their claims: the documents
    its caller is not served at all of them together (`_remove_hidden_many`), a failure
    staying out of the answer, then each one under the other name that its labels admit,
    from one read of the target's holds, a failure over one failing the call, since reads
    would serve it next (`_remove_unserved`)."""
    await _remove_hidden_many(org, [d for r in rests for d in r.hidden])
    if not (admitted := [d for r in rests for d in r.admitted]):
        return
    held = await _holds_for_delete(org, target)
    for doc in admitted:
        await _remove_unserved(org, doc, held=held)


async def _remove_hidden_many(org: str, docs: Sequence[DocumentRow]) -> None:
    """`_remove_hidden` of `docs`, the live documents a bulk delete's caller is not served
    at the addresses it named, under their claims, which the caller holds: with one read
    of the target's holds and one removal per name (`_unheld_removed`), as private work
    (`labels.remove_unserved`), so the call sends and counts what it does over none of
    them. A document a hold covers stays, and a failure is logged from no request and
    leaves what it did not remove, as a single delete's does: the log counts those still
    to go when it stopped, none a hold keeps or a removal before it took."""
    if not docs:
        return
    left = list(docs)
    await write_labels.remove_unserved(
        "knowledge.bulk_delete",
        len(docs),
        partial(_unheld_removed, org, left),
        left=lambda: f"{len(left)} document(s) the request is not served stay",
    )


async def _unheld_removed(org: str, left: list[DocumentRow]) -> None:
    """Remove `left`, live documents under a target and its derived shadow, unjudged, but
    those a hold of the target covers by their address or their own source tags
    (`_covers`), which leave `left` at once: each name's in one commit of their
    tombstones, under a governance removal of its own, each removed alone when a refusal
    names one (`_remove_unserved_many`). Each one that went leaves `left`, so what it holds
    when a removal raises is what the failure left. Holds that cannot be read raise
    before anything is removed."""
    held = await legal_holds.held_set(org, naming.target_of(left[0].namespace))
    left[:] = [d for d in left if not _covers(held, d)]
    for name in sorted({d.namespace for d in left}):
        stay = await _remove_unserved_many(org, name, [d for d in left if d.namespace == name])
        left[:] = [d for d in left if d.namespace != name or d.source_uri in stay]


async def _bulk_delete(
    input: KnowledgeBulkDeleteInput,
    uris: list[str],
    review_route: str,
    over: Mapping[str, int] | None,
) -> KnowledgeBulkDeleteOutput:
    # not served: a write's prior row; the write serves no text
    # Each source's latest row before this delete, superseded or not: the datasets
    # of the versions up to it go, so a source deleted before (by this build or an
    # older one, or as an approval landed) loses what is left. An ingest running
    # meanwhile writes a later version, which this leaves to it.
    latest = await documents_repo.get_many_by_uris(
        input.org, input.namespace, uris, include_superseded=True
    )
    existing_docs = [d for d in latest if d.superseded_at is None]
    # Every source of the call, live ones too: a head over an older live row would
    # refuse the tombstones only after the retirements and the record below.
    read = dict.fromkeys(uris, 0) | {d.source_uri: d.version for d in latest}
    if over is not None and (moved := [u for u in uris if read[u] != over.get(u, 0)]):
        # At another version than its caller read: the call deletes and records nothing.
        raise HeadMoved(min(moved))
    if kept := await unpublished_head(input.org, input.namespace, read):
        # A head above the row this delete read: the call deletes and records nothing.
        raise await head_refusal(input.org, input.namespace, kept)
    await document_rules.judge_all(
        review_route,
        org=input.org,
        namespace=input.namespace,
        targets=[(d.source_uri, d) for d in existing_docs],
        actor=document_rules.review_actor(),
    )
    # Recorded once the call is allowed, every named source found or not: a refused
    # call writes no record.
    async with _removal("knowledge.bulk_delete", input.org, input.namespace, uris):
        counts = await _delete_stored(input.org, input.namespace, uris, latest)
    return _bulk_delete_answer(input, counts)


def _bulk_delete_answer(
    input: KnowledgeBulkDeleteInput, counts: Mapping[str, int]
) -> KnowledgeBulkDeleteOutput:
    """knowledge.bulk_delete's answer: the chunks each named source's delete retired
    (`counts`), in the order and number the call named them."""
    return KnowledgeBulkDeleteOutput(
        deleted=[
            _KnowledgeBulkDeleteResult(source_uri=uri, chunks_tombstoned=counts.get(uri, 0))
            for uri in input.source_uris
        ],
        total_chunks_tombstoned=sum(counts.values()),
    )


async def _delete_stored(
    org: str,
    namespace: str,
    uris: list[str],
    latest: list[DocumentRow],
    *,
    route: str = "knowledge.bulk_delete",
    unserved: Sequence[str] = (),
) -> dict[str, int]:
    """The delete of the sources `uris` of `namespace`, whose latest rows are `latest`,
    the live ones tombstoned, once judged, inside its removal, its effects under `route`:
    the chunks each one retired, by source_uri. `unserved`: addresses of `namespace` whose
    newest head, live or deleted, its caller is not served: their chunks are counted with
    the rest's, in one address order, and the figures dropped, so none is answered or
    retired, and its counts and retirements do not depend on those heads. Such an address
    among `uris`, under a head ClickHouse does not hold, goes otherwise as named: a
    deleted row the caller is served there is deleted again, its datasets forgotten."""
    # not served: a write's prior row; the write serves no text
    now = datetime.now(UTC).replace(tzinfo=None)
    existing_docs = [d for d in latest if d.superseded_at is None]
    retired = {d.source_uri: d.version for d in latest}
    counts = await knowledge_repo.count_active_by_uri(org, namespace, sorted({*uris, *unserved}))
    for u in unserved:
        counts.pop(u, None)
    live_uris = {d.source_uri for d in existing_docs}
    orphans = [u for u in uris if counts.get(u, 0) and u not in retired]
    # Each deleted source's leftovers, as `knowledge.delete`'s.
    leftovers = [u for u in uris if u not in live_uris and u in retired and counts.get(u, 0)]
    if orphans or leftovers or not existing_docs:
        # Written before the tombstones' commit, or with none to carry the record: it goes
        # first.
        await governance_journal.record_pending()
    old = await _retire_orphans(org, namespace, orphans, now)  # as the delete's
    for u in orphans:  # counted by what went: a first write's young chunks stay
        counts[u] = old.get(u, 0)
    for u in leftovers:
        left = await _retire_leftovers(org, namespace, u)
        if left is None:  # written again meanwhile: nothing of it is deleted
            counts.pop(u)
            retired.pop(u)
        else:  # counted by what went, as a delete's
            counts[u] = left
    if existing_docs:
        # Supersede the live document rows: re-INSERT with superseded_at set and bumped
        # versions; each tombstone retires its source's chunks (`documents.publish`).
        tombstones = {d.source_uri: documents_repo.version_past(d.version) for d in existing_docs}
        doc_rows = [
            documents_repo.build_document_row(
                d, version=tombstones[d.source_uri], superseded_at=now
            )
            for d in existing_docs
        ]
        try:
            await documents_repo.insert_many(
                doc_rows,
                admission=NO_NEW_TEXT,
                over={d.source_uri: d.version for d in existing_docs},
                retire_older=live_uris,
            )
        except PublicationPending:  # committed: their datasets go now, as on success
            await datasets_repo.forget_published(org, namespace, retired)
            raise
        except STORE_REFUSALS:
            # Refused before they wrote anything: no record, unless one went first for the
            # retirements above.
            governance_journal.removed_nothing()
            raise
        actor = writer_actor()
        await document_effects.after_delete_many(
            [
                WriteContext.deleted(d, route=route, actor=actor, answers=False)
                for d in existing_docs
            ]
        )
        late = await _retire_late_chunks(org, namespace, tombstones)
        for u, n in late.items():
            counts[u] = counts.get(u, 0) + n
    await datasets_repo.forget_published(org, namespace, retired)
    return counts
