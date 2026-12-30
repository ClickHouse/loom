"""A source's audio and video through the transcribe stage: the job a sync turn queues for
a media item it would fetch, the media streamed from the store when the job runs, and the
transcript written back as the source's copy at the item's address.

A source media job is an ingestion job in the namespace that holds the item's copy, or in a
mirrored source's mirror (`home`). Both ops that serve a job answer every viewer of its
namespace, so its `source_uri` names only the source and a digest of the address
(`media.job_uri`), its `filename` is empty, and its error messages are fixed texts: the
address lives in the job's media record, which no op serves. A sync's job leaves its
`title` empty too; a source worker's original (kind `table`) keeps the title, tags and
metadata its put resolved for the copy in the job's own columns, which no op serves
either.

A sync's media is never stored. Each run reads the item again from the store, with a fresh
download link, the source's credential and a draw from its upstream budget
(`source_draw.sync_scope`, one draw per request), and streams it to the transcriber. The
transcript is written under the source's turn lease through the source's own write path,
governed as a turn's writes are, as a copy marked with what transcribed it. A source
worker's original is the file it uploaded under its turn's claim, stored where the job
lives, and its transcript is written as the worker's put writes a copy (`TableMedia`). A recording's
copy carries the revision `stt:<start>`, so the store's own transcript, once it comes,
replaces it; a Drive file's copy keeps the file's revision, and a new revision is a new job.
A run on a source its environment tier holds, or one paused (a native source by its row,
an assignment by its config), reads and writes nothing: the job waits until the source is
released (`_source_of`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol

from server.clients import gdrive, recording, upstream_draw
from server.clients._checked_access import Credential
from server.clients._vendor import CredentialRefused, VendorError
from server.core import instances, leases, org_quota
from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import (
    ChecksRequiredError,
    ClaimLostError,
    DerivationPendingError,
    HoldsUnreadableError,
    ModelCallDeferred,
    QuotaExceededError,
    SourceAddressTakenError,
    ValidationError,
)
from server.core.leases import LeaseBusy, LeaseLost
from server.core.naming import is_mirror_name
from server.knowledge.app import (
    ingest_jobs,
    mirror_readiness,
    mirrors,
    source_controls,
    source_draw,
    source_tiers,
)
from server.knowledge.app import media as app_media
from server.knowledge.app import source_gdrive_items as gdrive_items
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import access_list, failures, media, recording_scope
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_uri,
    decode_assigned_source,
)
from server.knowledge.domain.coverage_state import admin_paused
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
from server.knowledge.domain.extract.artifact import Coverage
from server.knowledge.domain.ingest_states import OPEN_STATES, JobFailed
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.media import MediaCapabilities, MediaSourceRef, TranscribedBy
from server.knowledge.domain.source_controls import ControlsUnreadable
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
from server.knowledge.domain.source_fields import BYTES_KEY
from server.knowledge.domain.source_rules import RulesUnreadable
from server.knowledge.domain.sources import (
    GDRIVE_MEDIA_KINDS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    include_in,
    include_media_prefixes,
    is_assigned,
    is_worker_source,
    json_object,
    mirror_synced,
    turn_lease_name,
)
from server.knowledge.domain.transcript_upload import TranscriptUpload, parse_transcript_json
from server.knowledge.domain.transcripts import parse_time
from server.knowledge.store import blobs, documents, ingestions
from server.knowledge.store import sources as store
from server.memory.domain.labels import LabelSet
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.source_sync import TurnResult

log = logging.getLogger(__name__)

# The worker a source media job's write runs as: the ingest queue's.
MEDIA_WRITE_WORKER = "knowledge_ingest"
# The kind of a source worker's original's job (`TableMedia`), whatever its source's kind.
TABLE: Final = "table"
# How long a worker original's write holds its source's turn lease: the lease's TTL,
# renewed every sixth of it while the write runs (`leases.Lease.renewed`).
MEDIA_WRITE_LEASE_S = 120  # not a setting: a lost holder's lease frees in two minutes
# Who a source media job's requests draw as in its source's upstream budget.
PRINCIPAL = "transcribe"
# Seconds all of a job's draws in one scope may wait for the budget; each single wait is
# capped shorter (`source_draw.SYNC_MAX_WAIT_S`), and a refusal past either defers the job.
_DRAW_WAIT_S = 60.0  # not a setting: a job's draws give up and defer after a minute
# The credential modes whose Drive credential a job opens; a crawl source's does not.
DRIVE_MODES = frozenset({"shared", "connected"})
_NIL_UUID = str(uuid.UUID(int=0))
_NO_ORIGINAL = "0" * 64  # a source media job stores no original
# What keeps a source from taking a job's copy for now, as a turn leaves such an item
# waiting: a governance read that failed, the org at its documents limit. The gate's block,
# the suppression and the opt-out list join them where they are imported (`_write_turn`).
# A required suite that holds the copy's text is no wait: it holds until an administrator
# acts, so the job ends and the next listing that names the item records the hold
# (`queue_item`).
_NOT_YET: tuple[type[Exception], ...] = (
    mirror_readiness.NotServing,
    ControlsUnreadable,
    RulesUnreadable,
    ExclusionsUnreadable,
    HoldsUnreadable,
    HoldsUnreadableError,
    QuotaExceededError,
)


class SourceMediaGone(Exception):
    """The item is gone, trashed or at another revision in the store."""


class SourceBusy(Exception):
    """The source cannot take the copy now: its environment tier holds it or it is paused,
    its turn lease is held, its gate is blocked, a governance read failed, its org has no
    room, its credential's checkout did not answer or this replica serves no mirrored
    source until mirror readiness is green (`mirror_readiness.NotServing`). The job
    waits; nothing is written."""


class Deferred(Exception):
    """The upstream budget refused the job's request, or the store asked it to slow down:
    it waits `retry_after_s`."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"deferred {retry_after_s:.0f} s")
        self.retry_after_s = retry_after_s


def deferred_of(e: VendorError) -> Deferred:
    """The wait of a store client's rate-limit error, asked inside the request's draw scope:
    a budget refusal's own wait (`upstream_draw.denial`, at least a second); else the pause
    a store 429 set on the scope (`upstream_draw.observed` reported it to the budget, so the
    next draw is refused until it ends, with nothing sent); else `app_media.MIN_WAIT`."""
    if (denied := upstream_draw.denial(e)) is not None:
        return Deferred(max(1.0, denied.retry_after_s))
    draws, now = upstream_draw.current(), datetime.now(UTC)
    if draws is not None and draws.paused_until is not None and draws.paused_until > now:
        return Deferred((draws.paused_until - now).total_seconds())
    return Deferred(app_media.MIN_WAIT.total_seconds())


Outcome = Literal["written", "superseded", "refused"]


# A job's stored transcript, read only once the source can take its copy (`_ready`).
Transcript = Callable[[], Awaitable[TranscriptUpload]]


class SourceStream(Protocol):
    """A source item's media as a run reads it: its length when known, and its bytes."""

    @property
    def size(self) -> int | None: ...

    def chunks(self) -> AsyncIterator[bytes]: ...


class MediaSource(Protocol):
    """How one kind of source's media is read, as the store streams it (its Content-Length
    when it sent one, and its body), and its transcript written back. `write` runs under
    the source's turn lease and its open gate (`_write_turn`), and reads the store only
    once the copy can be taken (`_ready`)."""

    def open(
        self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Mapping[str, Any]
    ) -> contextlib.AbstractAsyncContextManager[SourceStream]: ...

    async def write(
        self,
        src: KnowledgeSource,
        ref: MediaSourceRef,
        transcript: Transcript,
        by: TranscribedBy,
        coverage: Coverage,
        *,
        job: Mapping[str, Any],
    ) -> Outcome: ...


def _scope(src: KnowledgeSource) -> contextlib.AbstractContextManager[Any]:
    """The draw scope of a job's requests on the source's upstream budget."""
    return source_draw.sync_scope(
        src, principal=PRINCIPAL, deadline=time.monotonic() + _DRAW_WAIT_S
    )


def _stream_bound() -> int:
    return int(settings.knowledge_stt_max_media_bytes)


async def _recording_session(src: KnowledgeSource) -> Any:
    """A store session on the source's credential (`source_sync_recording.open_session`);
    CredentialRefused when the credential no longer opens."""
    from server.knowledge.app import source_sync_recording  # it builds on this module

    credential = source_ops.credential_of(src)
    if not credential:
        raise CredentialRefused("the stored credential no longer opens", status=401)
    return await source_sync_recording.open_session(str(src.config.get("provider")), credential)


class RecordingMedia:
    """A recording source's meeting: its audio (else video) file, by the fresh link the
    store answers for the instance, and the machine copy at the meeting's address."""

    @contextlib.asynccontextmanager
    async def open(
        self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Mapping[str, Any]
    ) -> AsyncIterator[SourceStream]:
        with _scope(src):
            try:
                session = await _recording_session(src)
                found = await recording.zoom_recording(session.token, ref.item_id)
            except recording.RateLimited as e:
                raise deferred_of(e) from e
        url = _download_url(found, ref.file_id)
        # Open for the whole stream, whose first request is its one draw.
        with _scope(src):
            async with contextlib.AsyncExitStack() as stack:
                try:
                    body = await stack.enter_async_context(
                        recording.stream_file(session.token, url, max_bytes=_stream_bound())
                    )
                except recording.RateLimited as e:
                    raise deferred_of(e) from e
                except recording.NotFound:
                    raise SourceMediaGone() from None
                yield body

    async def write(
        self,
        src: KnowledgeSource,
        ref: MediaSourceRef,
        transcript: Transcript,
        by: TranscribedBy,
        coverage: Coverage,
        *,
        job: Mapping[str, Any],
    ) -> Outcome:
        from server.knowledge.app import source_sync_recording  # it builds on this module

        head = await _head_revision(src, ref)
        # The store's transcript is there; so may be one whose revision cannot be read
        # (''), and a machine copy never replaces a store transcript.
        if head is not None and not media.is_machine(head):
            return "superseded"
        upload = await _ready(src, transcript, new_copy=head is None)
        # The job row holds no name, time or person: the meeting is read again.
        with _scope(src):
            try:
                session = await _recording_session(src)
                copy = await source_sync_recording.machine_copy(
                    src, session, ref, upload, by, coverage
                )
            except recording.RateLimited as e:
                raise deferred_of(e) from e
            except source_sync_recording.ParticipantsUnreadable as e:
                raise SourceBusy() from e  # no answer: the job waits, nothing written
        if copy is None:
            raise SourceMediaGone()
        f = {"id": ref.item_id, "modifiedTime": media.machine_revision(ref.revision)}
        return await _write_item(src, {**f, "name": copy.title}, copy.item, copy.access)


def _download_url(found: Mapping[str, Any] | None, file_id: str) -> str:
    """The fresh download link of the instance's completed file `file_id`; SourceMediaGone
    when the instance or the file is gone."""
    for f in (found or {}).get("recording_files") or []:
        if (
            isinstance(f, dict)
            and str(f.get("id") or "") == file_id
            and f.get("status", "completed") == "completed"
            and f.get("download_url")
        ):
            return str(f["download_url"])
    raise SourceMediaGone()


async def _drive_token(src: KnowledgeSource) -> Credential:
    """The source's Drive credential, as a folder turn builds it (`drive_token`), whose
    checkout outlasts the longest call: CredentialRefused when it no longer opens or its
    mode is unavailable; SourceBusy when the checkout did not answer in time or this
    replica waits for mirror readiness (`mirror_readiness.NotServing`): either passes, so
    a written transcript is kept and the job waits."""
    longest = media.call_deadline_s(
        settings.knowledge_stt_max_media_seconds, settings.knowledge_stt_timeout_factor
    )
    try:
        token = await gdrive_items.drive_token(src, deadline=time.monotonic() + longest)
    except (TimeoutError, mirror_readiness.NotServing) as e:
        raise SourceBusy() from e
    except ValidationError as e:
        raise CredentialRefused("the source connection is unavailable", status=401) from e
    if token is None:
        raise CredentialRefused("the stored credential no longer opens", status=401)
    return token


class DriveMedia:
    """A Drive source's audio or video file at the revision its listing saw, and its copy
    at the file's address with the file's own revision."""

    @contextlib.asynccontextmanager
    async def open(
        self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Mapping[str, Any]
    ) -> AsyncIterator[SourceStream]:
        """The file's stream at the listed revision. A connected checkout reads the source's
        standing, and so mirror readiness, again before each request: readiness that
        turned not green since `_drive_token` is the wait it is there (SourceBusy). The
        check once the body ends raises it inside the extraction's `SourceReadFailed`,
        on which the transcribe stage waits too (`ingest_run._source_stopped`)."""
        with _scope(src):
            try:
                token = await _drive_token(src)
                meta = await gdrive.file_meta(token, ref.item_id, fields="id,modifiedTime")
            except gdrive.RateLimited as e:
                raise deferred_of(e) from e
            except gdrive.NotFound:
                raise SourceMediaGone() from None
            except mirror_readiness.NotServing as e:
                raise SourceBusy() from e
            if meta.get("trashed") or str(meta.get("modifiedTime") or "") != ref.revision:
                raise SourceMediaGone()
            async with contextlib.AsyncExitStack() as stack:
                try:
                    body = await stack.enter_async_context(
                        gdrive.stream(token, ref.item_id, max_bytes=_stream_bound())
                    )
                except gdrive.RateLimited as e:
                    raise deferred_of(e) from e
                except gdrive.NotFound:
                    raise SourceMediaGone() from None
                except mirror_readiness.NotServing as e:
                    raise SourceBusy() from e
                yield body

    async def write(
        self,
        src: KnowledgeSource,
        ref: MediaSourceRef,
        transcript: Transcript,
        by: TranscribedBy,
        coverage: Coverage,
        *,
        job: Mapping[str, Any],
    ) -> Outcome:
        head = await _head_revision(src, ref)
        # Revisions are the store's ISO times, which compare as strings. A copy whose
        # revision cannot be read ('') shows no newer one: the file's transcript at the
        # listed revision replaces it, as the turn's fetch of a file would.
        if head is not None and head > ref.revision:
            return "superseded"
        upload = await _ready(src, transcript, new_copy=head is None)
        with _scope(src):
            try:
                token = await _drive_token(src)
                meta = await gdrive.file_meta(token, ref.item_id, fields="id,name,modifiedTime")
                if meta.get("trashed"):
                    raise SourceMediaGone()
                if str(meta.get("modifiedTime") or "") != ref.revision:
                    return "superseded"  # the new revision has a job of its own
                access = await _drive_access(src, token, ref.item_id)
            except gdrive.RateLimited as e:
                raise deferred_of(e) from e
            except gdrive.NotFound:
                raise SourceMediaGone() from None
        name = str(meta.get("name") or ref.item_id)
        item = _drive_item(ref, name, upload, by, coverage)
        f = {"id": ref.item_id, "modifiedTime": ref.revision, "name": name}
        return await _write_item(src, f, item, access)


async def _drive_access(
    src: KnowledgeSource, token: Credential, file_id: str
) -> access_list.AccessList:
    """Who reads the copy: a mirrored source's from the file's permissions, as its turn
    reads them (`source_sync_mirror.drive_access`); unread (every reader of the namespace)
    for any other."""
    from server.knowledge.app import source_sync_mirror  # it builds on this module

    if not mirror_synced(src):
        return access_list.UNREAD
    return source_sync_mirror.drive_access(src, await gdrive.file_permissions(token, file_id))


def _drive_item(
    ref: MediaSourceRef,
    name: str,
    upload: TranscriptUpload,
    by: TranscribedBy,
    coverage: Coverage,
) -> DiscussionItem:
    """A Drive file's machine copy: its transcript laid out with its turn map, titled by the
    file's name and dated by its revision."""
    converted = media.media_turn_map(upload, threshold=settings.knowledge_transcript_low_confidence)
    when = parse_time(ref.revision)
    meta = ItemMeta(
        item_id=ref.item_id,
        address=ref.address,
        item_type="meeting_transcript",
        item_time=when,
        title=name,
        starts_at=upload.started_at,
    )
    return DiscussionItem(
        meta, name, converted.text, converted.turn_map, transcribed_metadata(by, coverage)
    )


def transcribed_metadata(by: TranscribedBy, coverage: Coverage) -> dict[str, Any]:
    """What a machine copy's metadata carries: what transcribed it and what it covered."""
    return {
        media.TRANSCRIBED_BY_KEY: media.transcribed_by_json(by),
        "extraction_coverage": coverage.to_dict(),
    }


class _StoredStream(NamedTuple):
    """A worker original's bytes, off where they are stored, with their stored size."""

    size: int
    parts: AsyncIterator[bytes]

    def chunks(self) -> AsyncIterator[bytes]:
        return self.parts


class TableMedia:
    """A source worker's original (`worker_originals`): the file it uploaded under its
    turn's claim, read from where the job lives, and its transcript written as the copy
    the put resolved. A worker's source has no sync turn or gate here: the write takes the
    source's turn lease itself, so it never races the worker's turn, and runs the checks a
    put runs (`_write_original`)."""

    @contextlib.asynccontextmanager
    async def open(
        self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Mapping[str, Any]
    ) -> AsyncIterator[SourceStream]:
        org, namespace, sha = str(job["org"]), str(job["namespace"]), str(job["sha256"])
        # The upload's replica stored the file, and a worker on any replica may run the job.
        with sequential_reads():
            stored = await blobs.locate(org, namespace, sha)
        if stored is None or stored.size != ref.size_bytes:
            raise SourceMediaGone()
        async with blobs.stream(org, namespace, sha, stored=stored) as parts:
            yield _StoredStream(stored.size, parts)

    async def write(
        self,
        src: KnowledgeSource,
        ref: MediaSourceRef,
        transcript: Transcript,
        by: TranscribedBy,
        coverage: Coverage,
        *,
        job: Mapping[str, Any],
    ) -> Outcome:
        """The copy written under the source's turn lease (`under_turn_lease`), charged
        where the job lives (`charged_to`), as a turn's adapter writes (`_write_turn`):
        SourceBusy leaves the job waiting with its transcript."""
        holder = f"media:{job['ingestion_id']}"
        async with under_turn_lease(src, holder), charged_to(job):
            name = turn_lease_name(src.org, src.namespace, src.name)
            guard = functools.partial(_lease_guard, src, name, holder)
            return await _write_original(src, ref, transcript, by, coverage, job, guard)


@contextlib.asynccontextmanager
async def under_turn_lease(src: KnowledgeSource, holder: str) -> AsyncIterator[None]:
    """A job's writes as `src`'s copies, run under its turn lease taken as `holder` and
    kept renewed, as the source's work (`source_sync.as_source`: its org's model calls,
    the sync's actor, its query tag), so they never race a worker's turn. SourceBusy while
    a worker's turn holds the lease, once the job lost it, and while the source cannot take
    a copy yet (`_NOT_YET`, the suppression or the opt-out list unread, the label's
    entries not stored, the model gateway asking for a wait): the job waits, and what it
    wrote before stays written."""
    from server.knowledge.app import (
        attribution_optout,
        source_sync,  # it imports this module
        suppression,
    )

    not_yet: tuple[type[Exception], ...] = (
        *_NOT_YET,
        LeaseBusy,
        LeaseLost,
        ClaimLostError,
        ModelCallDeferred,
        DerivationPendingError,
        suppression.SuppressionUnreadable,
        attribution_optout.OptOutUnreadable,
    )
    name = turn_lease_name(src.org, src.namespace, src.name)
    try:
        with source_sync.as_source(src, MEDIA_WRITE_WORKER):
            lease = await leases.take(name, ttl_s=MEDIA_WRITE_LEASE_S, holder=holder)
            if lease is None:
                raise SourceBusy()
            async with lease.renewed():
                yield
    except not_yet as e:
        raise SourceBusy() from e


@contextlib.asynccontextmanager
async def _lease_guard(src: KnowledgeSource, name: str, holder: str) -> AsyncIterator[None]:
    """A worker original's write guard, proved immediately before the storage writes it
    wraps, as a put's turn is: SourceBusy unless the job still holds the source's turn
    lease `name` and the registry row still has the version the write read."""
    if not await leases.held_by(name, holder):
        raise SourceBusy()
    with sequential_reads():
        row = await store.get_source(src.org, src.namespace, src.name)
    if row is None or row.version != src.version:
        raise SourceBusy()
    yield


async def _write_original(
    src: KnowledgeSource,
    ref: MediaSourceRef,
    transcript: Transcript,
    by: TranscribedBy,
    coverage: Coverage,
    job: Mapping[str, Any],
    guard: Callable[[], contextlib.AbstractAsyncContextManager[None]],
) -> Outcome:
    """A worker original's transcript written as its copy, under the source's turn lease:
    `superseded` for a job asked to stop, or once a copy of other bytes was written at the
    address after the job was queued; `refused` for an address the exclusion list or a
    keep-out holds, another writer's document there, a required suite or the secret
    policy refusing the copy (the job ends `write_refused`, never submitted again at the
    same bytes); else the transcript, laid out with the participants the put named (no
    labelled speaker is tied to one), suppressed and relabelled as a transcript put's
    (`discussion_writes.suppressed_for_write`), written as the put's copy (`write_copy`)
    with what transcribed it and the label the put computed, the pages its links point to
    quoted after it under the source's unfurl option, less each the keep-out entries read
    for its own text hold. A copy over the source's cap,
    or whose embedding the model gateway refused, waits: either can clear; an embedding
    call not sent for its endpoint fails the job."""
    from server.knowledge.app import discussion_writes, source_exclusions, suppression
    from server.knowledge.app import source_worker_turns as turns  # it reaches this module

    org, where, job_id = src.org, str(job["namespace"]), str(job["ingestion_id"])
    if await ingest_jobs.cancel_requested(org, where, job_id):
        return "superseded"
    # not served: the head's bytes digest and write time alone decide whether the job is
    # superseded
    with sequential_reads():
        head = await documents.get_one(org, where, ref.address)
    if (
        head is not None
        and json_object(head.metadata).get(BYTES_KEY) != job["sha256"]
        and as_aware_utc(head.ingested_at) > as_aware_utc(job["created_at"])
    ):
        return "superseded"
    address = assigned_uri(src.source_id, ref.item_id)
    if any(entry.source_uri == address for entry in await source_exclusions.held(src)):
        return "refused"
    try:
        config, _items = decode_assigned_source(src)
    except AssignedSourceRefused:
        return "refused"
    options = json_object(str(job["options"] or ""))
    opts = media.parse_media_options(options.get("transcription") or {})
    upload = await _ready(src, transcript, new_copy=head is None)
    upload = dataclasses.replace(
        upload,
        participants=opts.participants,
        started_at=opts.started_at or upload.started_at,
        recording_link=opts.recording_link or upload.recording_link,
    )
    converted = media.media_turn_map(upload, threshold=settings.knowledge_transcript_low_confidence)
    title = str(job["title"])
    meta = ItemMeta(
        item_id=ref.item_id,
        address=ref.address,
        item_type="meeting_transcript",
        item_time=upload.started_at,
        title=title,
        starts_at=upload.started_at,
    )
    item = DiscussionItem(meta, title, converted.text, converted.turn_map, {})
    suppressed = await discussion_writes.suppressed_for_write(src, item)
    written = suppressed.result.item
    erased = await suppression.erased_whole_at(org, src.namespace, address)
    if await erased.kept_out_by(address, title, written.text) is not None:
        return "refused"
    access_json = str(options.get("access_json") or "")
    copy = turns.Copy(
        uri=ref.address,
        home=where,
        title=title,
        text=written.text,
        revision=ref.revision,
        tags=list(job["tags"]),
        metadata={**json_object(str(job["metadata"] or "")), **transcribed_metadata(by, coverage)},
        access=access_list.from_json(access_json) if access_json else None,
    )
    applied = turns.TurnControls.of(src, await source_controls.controls_of(src))
    writer = turns.CopyWriter(
        src=src,
        guard=guard,
        policy=applied.policy,
        bound_s=turns.copy_bound_s(src, config),
        max_documents=config.max_documents,
        now=utc_now(),
        label=LabelSet.from_json(options["label"]),
        unfurl=applied.unfurl,
    )
    try:
        status = await turns.write_copy(
            writer, copy, quoting=(address, erased), turn_map=written.turn_map
        )
    except (SourceAddressTakenError, ChecksRequiredError, ValidationError) as e:
        log.info(
            "knowledge.source.media: a worker original's copy was refused: "
            "source_id=%s job=%s error=%s",
            src.source_id,
            job_id,
            type(e).__name__,
        )
        return "refused"
    if status in ("over_cap", "over_budget"):
        raise SourceBusy()
    if status == "stored":
        await discussion_writes.after_written(src, ref.address, suppressed)
    return "written"


MEDIA_SOURCES: Mapping[str, MediaSource] = {
    "recording": RecordingMedia(),
    "gdrive": DriveMedia(),
    TABLE: TableMedia(),
}


@contextlib.asynccontextmanager
async def _write_turn(src: KnowledgeSource, job: Mapping[str, Any]) -> AsyncIterator[None]:
    """A source media job's write: under the source's turn lease (so the write never races
    a turn at the address), charged where the job lives (`charged_to`), on the source as
    registered now (SourceGone when removed meanwhile), governed as a turn's writes are
    (`source_sync.governed_write`: the gate opened before the block reads the store or the
    transcript, and flushed once it ends). SourceBusy while a turn holds the lease or the
    source cannot take a copy yet (`_NOT_YET`, the gate blocked, the suppression or the
    opt-out list unread): nothing is written, and the job waits."""
    from server.knowledge.app import (
        attribution_optout,
        source_gate,
        source_sync,  # it imports this module
        suppression,
    )

    not_yet: tuple[type[Exception], ...] = (
        *_NOT_YET,
        LeaseBusy,
        source_gate.Blocked,
        suppression.SuppressionUnreadable,
        attribution_optout.OptOutUnreadable,
    )
    try:
        async with source_sync.source_turn(src, worker=MEDIA_WRITE_WORKER):
            async with charged_to(job):
                await source_sync.require_current(src)
                async with source_sync.governed_write(src):
                    yield
    except not_yet as e:
        raise SourceBusy() from e


async def _ready(
    src: KnowledgeSource, transcript: Transcript, *, new_copy: bool
) -> TranscriptUpload:
    """The job's transcript, read once the source can take its copy and before any store
    request: SourceBusy, with neither read, while a new copy (`new_copy`, no copy at the
    address yet) would find the org at its documents limit as this process last saw it
    (`org_quota.room`)."""
    if new_copy:
        left = await org_quota.room(src.org, org_quota.DOCUMENTS)
        if left is not None and left <= 0:
            raise SourceBusy()
    return await transcript()


@contextlib.asynccontextmanager
async def charged_to(job: Mapping[str, Any]) -> AsyncIterator[None]:
    """Where a source media write's spend and identity go, entered inside the source's turn
    lease (whose identity is the namespace's): for a job in a mirror, the mirror's, as a
    mirrored turn sets them (`source_sync_mirror.charged_to_mirror`); for any other job,
    nothing."""
    from server.knowledge.app import source_sync_mirror  # it builds on this module

    org, namespace = str(job["org"]), str(job["namespace"])
    if not is_mirror_name(namespace):
        yield
        return
    source_id = media_source_of(job).source_id
    async with source_sync_mirror.charged_to_mirror(
        org, namespace, MEDIA_WRITE_WORKER, source_id=source_id
    ):
        yield


async def _head_revision(src: KnowledgeSource, ref: MediaSourceRef) -> str | None:
    """The store revision (`metadata.source_revision`) of the live copy at the item's
    address, where the source's copies live: a mirrored source's suffixed address in its
    mirror, so it is always the source's own. None with no live copy there; '' when the
    copy's metadata names none, which each adapter reads as its kind's copies need."""
    # not served: only the copy's revision is returned, to decide whether the transcript is written
    with sequential_reads():
        head = await documents.get_one(src.org, home(src)[0], ref.address)
    if head is None:
        return None
    try:
        metadata = json.loads(head.metadata or "{}")
    except ValueError:
        return ""
    revision = metadata.get("source_revision") if isinstance(metadata, dict) else None
    return revision if isinstance(revision, str) else ""


async def _write_item(
    src: KnowledgeSource,
    f: dict[str, Any],
    item: DiscussionItem,
    access: access_list.AccessList | None,
) -> Outcome:
    """`discussion_writes.write_item` inside `_write_turn`, under the gate it opened:
    `refused` when the write stored nothing (the address is another writer's, the
    exclusion list names it, a rule keeps the item out) or the store refuses the copy
    whatever the run (a ValidationError: its secret policy, the source's chunk bound).
    Mirror readiness that turned not green before the commit, which the source's commit
    guard reads again, is no refusal: `_write_turn` makes the job wait on it."""
    from server.knowledge.app import discussion_writes

    try:
        written = await discussion_writes.write_item(
            src,
            f,
            item,
            ingested_format="transcript",
            permissions=access_list.UNREAD if access is None else access,
        )
    except mirror_readiness.NotServing:
        raise
    except ValidationError:
        return "refused"
    return "written" if written else "refused"


def media_source_of(job: Mapping[str, Any]) -> MediaSourceRef:
    """The source item a source media job transcribes; ValueError for a job that names
    none."""
    ref = app_media.media_job(job).source
    if ref is None:
        raise ValueError("the job names no source item")
    return ref


def _adapter(ref: MediaSourceRef) -> MediaSource:
    """The kind's adapter; JobFailed `unsupported_source` for a kind this build reads no
    media of, before any read."""
    found = MEDIA_SOURCES.get(ref.kind)
    if found is None:
        raise JobFailed("unsupported_source", media.CODE_TEXT["unsupported_source"])
    return found


async def _source_of(job: Mapping[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
    """The job's source as registered now (`_registered`), on which both of a job's steps
    run, the media read (`opened`) and the write (`write_job`), whatever its kind.
    SourceBusy while its environment tier holds it (`source_tiers.held`) or an
    administrator paused it (`coverage_state.admin_paused`: a native source by its row, an
    assignment by its config), the two that stop its sync turns and a worker's claims:
    the job waits, with nothing read or written."""
    src = await _registered(job, ref)
    if admin_paused(src) or source_tiers.held(src):
        raise SourceBusy()
    return src


async def _registered(job: Mapping[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
    """The job's source as registered now. SourceGone (`source_sync.SourceGone`) when it is
    gone, replaced, of another kind or a worker's (but for a worker original's job, whose
    source must still be assigned with its copies where the job lives), when it no longer
    transcribes the job's media (`transcribe` turned off, the job's kind dropped from a
    Drive `include`), or when it no longer keeps its copies where the job lives: a job in
    a mirror needs the source still mirrored into that live mirror (a replaced mirror goes
    with its erasure), and a job in a namespace a source that is not mirrored (an audience
    change adds the source again)."""
    from server.knowledge.app.source_sync import SourceGone  # it imports this module

    org, held = str(job["org"]), str(job["namespace"])
    gone = SourceGone(ref.source_id)
    namespace = await mirrors.home_of(org, held)
    with sequential_reads():
        named = [
            n for sid, ns, n in await store.names_by_id(org, [ref.source_id]) if ns == namespace
        ]
        fresh = await store.get_source(org, namespace, named[0]) if named else None
    if ref.kind == TABLE:
        # A worker original's source: still assigned, and keeping its copies where the
        # job lives.
        if (
            fresh is None
            or fresh.source_id != ref.source_id
            or not is_assigned(fresh)
            or await mirrors.assigned_home(fresh) != held
        ):
            raise gone
        return dataclasses.replace(fresh, mirror=held) if is_mirror_name(held) else fresh
    if (
        fresh is None
        or fresh.source_id != ref.source_id
        or fresh.kind != ref.kind
        or is_worker_source(fresh)
        or not transcribes(fresh, str(job.get("format") or ""))
    ):
        raise gone
    if not is_mirror_name(held):
        if mirror_synced(fresh):
            raise gone
        return fresh
    if not mirror_synced(fresh) or await mirrors.live_mirror(org, namespace) != held:
        raise gone
    return dataclasses.replace(fresh, mirror=held)


async def require_source(job: Mapping[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
    """The job's source read again (`_source_of`), before its media opens (`opened`) and by
    a run that finds its route down (`ingest_run._route_down_wait`): SourceMediaGone when
    it was removed, SourceBusy while its tier holds it or it is paused. A kind with no
    adapter fails `unsupported_source` before any read."""
    from server.knowledge.app.source_sync import SourceGone  # it imports this module

    _adapter(ref)
    try:
        return await _source_of(job, ref)
    except SourceGone as e:
        raise SourceMediaGone() from e


@contextlib.asynccontextmanager
async def opened(job: Mapping[str, Any], ref: MediaSourceRef) -> AsyncIterator[SourceStream]:
    """The source media of a job: the source read again (`require_source`), then its
    kind's adapter's stream."""
    src = await require_source(job, ref)
    async with _adapter(ref).open(src, ref, job=job) as stream:
        yield stream


async def write_job(job: Mapping[str, Any], stored: Callable[[], Awaitable[bytes]]) -> Outcome:
    """The ingest queue's step for a source media job with a transcript, which `stored`
    reads: the source read again (SourceBusy while its tier holds it or it is paused), then
    its kind's adapter's write under the source's turn lease and gate (`_write_turn`; a
    worker original's adapter takes the lease itself), the transcript read only once the
    source can take the copy. SourceMediaGone when the source or the item is gone; a kind
    with no adapter fails `unsupported_source`, and a transcript the upload form refuses
    `invalid_artifact`."""
    ref = media_source_of(job)
    adapter = _adapter(ref)
    record = app_media.media_job(job)
    by = record.transcribed_by
    if by is None:
        raise ValueError("a transcribed job names its transcriber")
    from server.knowledge.app.source_sync import SourceGone  # it imports this module

    async def transcript() -> TranscriptUpload:
        try:
            return parse_transcript_json(await stored())
        except ValueError as e:
            raise JobFailed("invalid_artifact", media.CODE_TEXT["invalid_artifact"]) from e

    coverage = media.coverage_of(record.seconds or 0.0, by.lost)
    try:
        src = await _source_of(job, ref)
        if ref.kind == TABLE:  # a worker's source: its adapter takes the turn lease itself
            return await adapter.write(src, ref, transcript, by, coverage, job=job)
        async with _write_turn(src, job):
            return await adapter.write(src, ref, transcript, by, coverage, job=job)
    except SourceGone as e:
        raise SourceMediaGone() from e


class WorkerCopy(NamedTuple):
    """What a source worker's original's job holds beside its media record: the claim
    upload it transcribes (its id and SHA-256, which keep the file from the originals
    sweep until the job ends) and the copy its put resolved: its title, tags and metadata,
    the transcription options (`media.MediaOptions.to_json`), its access list ('' for
    none) and the label the put computed from its declaration, which the copy is stored
    with."""

    upload_id: str
    sha256: str
    title: str
    tags: list[str]
    metadata: dict[str, Any]
    transcription: dict[str, Any]
    access_json: str
    label: LabelSet


async def submit(
    src: KnowledgeSource,
    ref: MediaSourceRef,
    *,
    fmt: str,
    media_type: str,
    worker: WorkerCopy | None = None,
) -> str | None:
    """Queue a source media job for the item at `ref.address`, in `home(src)` (the
    namespace, or a mirrored source's mirror: `src` names it), and answer its id; None
    before every live replica transcribes a source's media (a config stored at the gate's
    edge). The caller checked that a route takes `fmt` and `media_type`
    (`extractors.media_route`) and that no job of this revision is open there; one of an
    older revision still open runs first, since the queue runs an address's jobs one at a
    time, and ends `source_changed` or `superseded`. The row names neither the item nor its
    address outside its media record. A worker original's job holds `worker`."""
    if not await instances.fleet_at_cached(media.SOURCE_MEDIA_MIGRATION):
        return None
    job_id = str(uuid.uuid4())
    row = ingestions.ingestion_row(
        org=src.org,
        namespace=home(src)[0],
        ingestion_id=job_id,
        source_uri=media.job_uri(src.source_id, ref.address),
        content_type=media_type,
        **(_worker_columns(fmt, worker) if worker is not None else _NO_WORKER),
        state="pending",
        stage=ingestions.TRANSCRIBE,
        format=fmt,
        media=media.MediaJob(source=ref).to_json(),
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
    )
    await ingest_jobs.submit(row)
    return job_id


# A sync's job: no upload, no original, no copy fields.
_NO_WORKER: Mapping[str, Any] = {
    "upload_id": _NIL_UUID,
    "sha256": _NO_ORIGINAL,
    "options": json.dumps({}),
}


def _worker_columns(fmt: str, worker: WorkerCopy) -> dict[str, Any]:
    """A worker original's job columns: its upload, and the copy its put resolved."""
    options = {
        "format": fmt,
        "transcription": worker.transcription,
        "access_json": worker.access_json,
        "label": worker.label.to_json(),
    }
    return {
        "upload_id": worker.upload_id,
        "sha256": worker.sha256,
        "title": worker.title,
        "tags": worker.tags,
        "metadata": json.dumps(worker.metadata, sort_keys=True),
        "options": json.dumps(options, sort_keys=True),
    }


async def queue_item(
    src: KnowledgeSource,
    ref: MediaSourceRef,
    *,
    fmt: str,
    media_type: str,
    route: MediaCapabilities,
    f: dict[str, Any],
    turn: TurnResult,
    rederive: bool = False,
) -> str:
    """A sync turn's outcome for a listed media item it would fetch, which `route` takes
    (the transcriber's route the caller read for `fmt` and `media_type`): `queued`,
    `given_up`, `held`, `unchanged` or `skipped`, by the item's latest job (`_jobs`, read
    in pages once a turn). A job of this revision still open is the item's: nothing is
    submitted. One that ended `superseded` at this revision settles it: the store's own
    copy was written first. One whose copy a required regression suite held at this
    revision is recorded as a turn's held write is (`source_sync.hold_entry`), where the
    source's status serves it, until the suite releases it (`checks_released`), which
    submits it again. A job that ended failed or cancelled at this revision is submitted
    again only when `media.resubmits` says so, else the item is given up with
    `transcription_failed:<code>` until a full listing grants it a retry. With no job of
    this revision read, an item given up at its revision with a code never submitted again
    is given up again (`given_up_for_good`): its wait entry outlives the job, which
    expires. Anything else (no job, one that ended ready, one of another revision, open
    or not) is submitted, or `skipped` when the fleet gate refuses it, counted in
    `turn.skipped`. `rederive`: the item's copy is due before its rolling window ends; a
    job submitted for it counts in `turn.rederive_queued`."""
    from server.knowledge.app import source_sync  # it imports this module

    uri = media.job_uri(src.source_id, ref.address)
    jobs = await _jobs(src, turn, home(src)[0], uri)
    latest = jobs.get(uri)
    if latest is not None and (record := _at(latest, ref.revision)) is not None:
        if latest["state"] in OPEN_STATES:
            return "queued"  # its job writes the copy
        if latest["error_code"] == "superseded":
            return "unchanged"  # the store's own copy came first: no job replaces it
        if record.held is not None:
            if str(f["id"]) not in turn.checks_released:
                return source_sync.hold_entry(f, turn, record.held)
        elif latest["state"] in ("failed", "cancelled"):
            max_s = media.effective_max_seconds(settings.knowledge_stt_max_media_seconds, route)
            if not media.resubmits(
                latest,
                full=turn.full,
                now=datetime.now(UTC).replace(tzinfo=None),
                max_seconds=max_s,
                max_bytes=settings.knowledge_stt_max_media_bytes,
            ):
                code = str(latest["error_code"] or "failed")
                return source_sync.give_up(f, turn, media.transcription_failed(code))
    elif reason := given_up_for_good(f, turn):
        return source_sync.give_up(f, turn, reason)
    job_id = await submit(src, ref, fmt=fmt, media_type=media_type)
    if job_id is None:
        turn.skipped += 1
        return "skipped"
    if rederive:
        turn.rederive_queued += 1
    now = datetime.now(UTC).replace(tzinfo=None)
    jobs[uri] = {
        "state": "pending",
        "error_code": "",
        "media": media.MediaJob(source=ref).to_json(),
        "created_at": now,
        "updated_at": now,
        "sha256": _NO_ORIGINAL,
    }
    return "queued"


async def _jobs(
    src: KnowledgeSource, turn: TurnResult, where: str, uri: str
) -> dict[str, dict[str, Any]]:
    """The source's latest media job of each item in `where` (its namespace, or its
    mirror) up to the job URI `uri` at least, kept in `turn.media_jobs`, which each submit
    updates. They are read in pages of the lowest job URIs, at most the source's document
    bound a page: the first once a turn, and the next ones only while `uri` sorts past the
    last URI read (`turn.media_jobs_cut`, '' once every one is read), so an item past a
    page reads its own and is never skipped."""
    if turn.media_jobs is None:
        turn.media_jobs, after = {}, ""
    elif turn.media_jobs_cut and uri > turn.media_jobs_cut:
        after = turn.media_jobs_cut
    else:
        return turn.media_jobs
    bound = settings.knowledge_source_max_documents
    while True:
        jobs, whole = await ingest_jobs.latest_media_jobs(
            src.org, where, src.source_id, after=after, limit=bound
        )
        turn.media_jobs.update(jobs)
        turn.media_jobs_cut = after = "" if whole else max(jobs)
        if whole or uri <= after:
            return turn.media_jobs


def transcribes(src: KnowledgeSource, kind: str = "") -> bool:
    """Whether a source's turns hand media items (of the media `kind`, `audio` or `video`,
    when given) to transcription: a recording source with `transcribe` on, and a Drive
    source whose `include` names the media kind (any, with no `kind`) and whose credential
    a job opens."""
    if src.kind == "recording":
        scope = recording_scope.stored_or_none(src.config)
        return scope is not None and scope.transcribe
    if src.kind != "gdrive" or src.credential_mode not in DRIVE_MODES:
        return False
    prefixes = include_media_prefixes(include_in(src.config))
    return GDRIVE_MEDIA_KINDS.get(kind) in prefixes if kind else bool(prefixes)


async def count_pending(src: KnowledgeSource, turn: TurnResult) -> None:
    """`turn.pending_transcription`: the source's media items with a job still open, the
    ones this turn queued included, so an item queued by an earlier turn counts until its
    job ends. One count where the source's jobs live (`ingest_jobs.open_media_items`),
    which reads no job: a turn that lists no media item pays no more. Nothing is read, and
    the count stays None, for a source that transcribes nothing, or for a mirrored one
    whose turn reached no mirror."""
    if not transcribes(src):
        return
    where = turn.mirror if mirror_synced(src) else src.namespace
    if where:
        turn.pending_transcription = await ingest_jobs.open_media_items(
            src.org, where, src.source_id
        )


def given_up_for_good(f: Mapping[str, Any], turn: TurnResult) -> str:
    """The reason the item's wait entry gave it up with at its listed revision, when its
    job failed with a code never submitted again there (`media.is_terminal_reason`); ''
    for any other item. The source's state keeps the entry, so it still names the code
    once the job expired; a kind whose turn can wait an item on another reason before it
    reaches `queue_item` asks first, so that wait never replaces the code. An item whose
    job failed past a bound is submitted again then, as `media.resubmits` submits one
    whose bound it cannot read."""
    entry = turn.waits.get(str(f["id"]))
    if entry is None or failures.wait_passes(entry) is None:
        return ""
    reason = str(entry[2])
    same = entry[0] == str(f.get("modifiedTime") or "")
    return reason if same and media.is_terminal_reason(reason) else ""


async def job_open(src: KnowledgeSource, turn: TurnResult, address: str, revision: str) -> bool:
    """Whether the item at `address` has a job of `revision` still open (`_jobs`, read in
    pages once a turn), such as one the daily quota holds: that job writes its copy, so a
    turn that reached the item would submit nothing. False, with nothing read, for a
    source that transcribes nothing."""
    if not transcribes(src):
        return False
    uri = media.job_uri(src.source_id, address)
    latest = (await _jobs(src, turn, home(src)[0], uri)).get(uri)
    return (
        latest is not None and latest["state"] in OPEN_STATES and _at(latest, revision) is not None
    )


def _at(latest: Mapping[str, Any], revision: str) -> media.MediaJob | None:
    """A job's media record when it names the item's `revision`; None for one of another
    revision, or an unreadable one, which names none."""
    try:
        record = media.MediaJob.of(str(latest.get("media") or "{}"))
    except ValueError:
        return None
    found = record.source
    return record if found is not None and found.revision == revision else None


__all__ = [
    "DRIVE_MODES",
    "MEDIA_SOURCES",
    "MEDIA_WRITE_WORKER",
    "PRINCIPAL",
    "Deferred",
    "DriveMedia",
    "MediaSource",
    "Outcome",
    "RecordingMedia",
    "SourceBusy",
    "SourceMediaGone",
    "charged_to",
    "count_pending",
    "deferred_of",
    "given_up_for_good",
    "job_open",
    "media_source_of",
    "opened",
    "queue_item",
    "require_source",
    "submit",
    "transcribed_metadata",
    "transcribes",
    "under_turn_lease",
    "write_job",
]
