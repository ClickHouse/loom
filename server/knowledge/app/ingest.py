"""knowledge.ingest / ingest_status / ingest_cancel / ingest_retry: a job that has the
extractor service extract an upload, or the server convert a transcript upload, and
publishes it as a document revision (`ingest_run`), or threads a mail upload into one
document a thread (`mail_ingest`); knowledge.formats: the formats those services read,
and the ones the server converts.

An ingest names an upload of the same namespace that the caller made and that
has not expired; the job carries the caller's authorship, so the worker writes
the document as theirs. A status read is the namespace's viewers'; a cancel
the namespace's writers'; a retry of a failed job, from its stored upload, the
namespace's administrators'.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from server.auth import machines
from server.core import audit_label, instances, naming, org_quota, pg
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, utc_now
from server.core.document_formats import (
    DEFAULT_FORMAT,
    KNOWN_FORMATS,
    MAIL_FORMAT,
    MEDIA_FORMATS,
    SERVER_FORMATS,
    legacy_extensions,
    names_of,
    read_format,
)
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_knowledge import (
    KnowledgeFormat,
    KnowledgeFormatsInput,
    KnowledgeFormatsOutput,
    KnowledgeIngestCancelInput,
    KnowledgeIngestCancelOutput,
    KnowledgeIngestInput,
    KnowledgeIngestMediaStatus,
    KnowledgeIngestOutput,
    KnowledgeIngestRetryInput,
    KnowledgeIngestRetryOutput,
    KnowledgeIngestStatusInput,
    KnowledgeIngestStatusOutput,
    KnowledgeIngestTranscription,
)
from server.knowledge.app import (
    discussion_hits,
    document_rules,
    extractors,
    field_masking,
    hidden_visible,
    ingest_jobs,
    legal_holds,
    mail_guard,
    screening,
    source_claims,
)
from server.knowledge.app import media as app_media
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import hidden_text, mark_notes, media
from server.knowledge.domain import mail_ingest as mail_rules
from server.knowledge.domain.assigned_source import MAX_ITEM_ID_BYTES
from server.knowledge.domain.ingest_states import (
    OPEN_STATES,
    TURN_MAP_RETRYING,
    published_waiting,
)
from server.knowledge.domain.source_fields import DATE_KEY, LINK_KEY
from server.knowledge.domain.sources import (
    is_assigned,
    json_object,
    normalize_name,
    require_live_card_writer,
)
from server.knowledge.store import ingestions, pg_uploads
from server.knowledge.store import sources as sources_store
from server.settings import settings


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


# What a recheck takes: the document's address and the caller's identity. The other fields
# describe an upload, and a recheck keeps the live document's (`upload_id` is refused apart).
_RECHECK_FIELDS = frozenset(
    {"org", "namespace", "source_uri", "recheck_hidden", "upload_id", "agent", "session_id"}
)


def _queued(row: dict[str, Any], ignored: list[str] | None = None) -> KnowledgeIngestOutput:
    return KnowledgeIngestOutput(
        ingestion_id=row["ingestion_id"],
        state=row["state"],
        source_uri=row["source_uri"],
        namespace=row["namespace"],
        ignored_args=ignored or [],
    )


async def _recheck(input: KnowledgeIngestInput) -> KnowledgeIngestOutput:
    """A job that re-extracts the live document from its stored original to check it for
    hidden text (`ingest_run._run_recheck`). It carries the document's identity tuple and
    actor, not the caller's: it writes no text of the caller's, and a synced document
    stays its sync's. A field that describes an upload is refused (422 `recheck_fields`)."""
    # not served: a write's prior row; the write serves no text
    from server.knowledge.store import documents as documents_repo

    if sent := sorted(input.model_fields_set - _RECHECK_FIELDS):
        raise ValidationError(
            mark_notes.refusal_text("recheck_fields", fields=", ".join(sent)),
            reason="recheck_fields",
            fields=sent,
        )
    await hidden_visible.require_fleet()  # an older worker would publish a new revision
    live = await documents_repo.get_one(
        input.org, input.namespace, input.source_uri, own_write=True
    )
    if live is None:
        raise NotFoundError("no live document at this source_uri")
    metadata = json_object(live.metadata)
    rendering = hidden_text.rendering_of(live.format, metadata)
    if rendering is None:
        raise ValidationError(mark_notes.refusal_text("not_extracted"), reason="not_extracted")
    if not documents_repo.serves_original(live):
        raise PreconditionFailedError(mark_notes.refusal_text("no_original"), reason="no_original")
    fmt = live.format or str(metadata["ingested_format"])
    row = ingestions.ingestion_row(
        org=input.org,
        namespace=input.namespace,
        ingestion_id=str(uuid.uuid4()),
        source_uri=input.source_uri,
        upload_id="",
        sha256=live.blob_path,
        filename=live.original_filename,
        content_type=live.blob_content_type,
        title=live.title,
        description=live.description,
        tags=list(live.tags),
        metadata=live.metadata,
        options=json.dumps({"format": fmt, "recheck_hidden": True, "rendering": rendering}),
        expected_revision=live.revision,
        allow_partial=True,
        state="pending",
        agent=live.agent,
        user_id=live.user_id,
        session_id=live.session_id,
        actor=live.actor,
        source_class=live.source_class,
    )
    await ingest_jobs.submit(row)
    return _queued(row)


# An audio or video upload holds its file only until a job of it ends (`ingestions.HELD_SQL`,
# `pg_uploads.held_among`), so the sweep may have taken it.
RELEASED_TEXT = (
    "a job of this upload has ended, so its file is no longer kept; upload the file again"
)


async def _queue_media(
    input: KnowledgeIngestInput,
    upload: dict[str, Any],
    author: dict[str, str],
    fmt: str,
    author_kind: str,
    ignored: list[str],
) -> KnowledgeIngestOutput:
    """The job of an audio or video upload by `author`, whose text is of `author_kind`, for
    the transcribe worker, once every live replica transcribes (503 `rollout_incomplete`
    before: no job is written), its answer naming `ignored`. An upload a job of which has
    ended is refused (409), as an expired one is: that end released its file. One no
    transcriber of the deployment takes, or past knowledge_stt_max_media_bytes, is written
    already failed, so its status says why at once; one whose transcriber cannot be read
    now waits for it."""
    await machines.require_fleet(get_client(), media.MEDIA_MIGRATION)
    transcription = input.transcription or KnowledgeIngestTranscription()
    try:
        opts = media.parse_media_options(transcription.model_dump(mode="json"))
    except media.MediaOptionsInvalid as e:
        raise ValidationError(f"transcription.{e}", reason="transcription_invalid") from e
    if await ingest_jobs.upload_ended(input.org, input.namespace, upload["upload_id"]):
        raise PreconditionFailedError(RELEASED_TEXT)
    ended = ""
    try:
        async with asyncio.timeout(extractors.CAPABILITIES_READ_S):
            if await extractors.media_route(fmt, upload["content_type"]) is None:
                ended = "no_extractor"
    except (extractors.ExtractorUnavailable, TimeoutError):
        pass  # configured and unread now: the job waits for it
    size, bound = int(upload["size"]), settings.knowledge_stt_max_media_bytes
    if not ended and size > bound:
        ended = "too_large"
    text = (
        media.too_large_text(size, bound)
        if ended == "too_large"
        else media.CODE_TEXT.get(ended, "")
    )
    title, description = await screening.masked_all(
        [input.title or upload["filename"], input.description]
    )
    # The job's format is its row's alone, never declared in its options: an older build
    # sends a declared audio or video format to its transcriber as it is, outside every
    # bound of this build, and reads an undeclared one by its file name as a document, which
    # its extractor refuses.
    options = {
        **input.options.model_dump(mode="json", exclude={"format"}),
        "transcription": opts.to_json(),
    }
    row = ingestions.ingestion_row(
        **author,
        author_kind=author_kind,
        org=input.org,
        namespace=input.namespace,
        ingestion_id=str(uuid.uuid4()),
        source_uri=input.source_uri,
        upload_id=upload["upload_id"],
        sha256=upload["sha256"],
        filename=upload["filename"],
        content_type=upload["content_type"],
        title=title,
        description=description,
        tags=input.tags,
        metadata=json.dumps(input.metadata, sort_keys=True),
        options=json.dumps(options, sort_keys=True),
        expected_revision=-1 if input.expected_revision is None else input.expected_revision,
        allow_partial=input.allow_partial,
        state="failed" if ended else "pending",
        stage="" if ended else ingestions.TRANSCRIBE,
        error_code=ended,
        error_message=text,
        format=fmt,
        media=media.MediaJob().to_json(),
    )
    await ingest_jobs.submit(row)
    return _queued(row, ignored)


async def find_upload(
    org: str, namespace: str, upload_id: str, *, actor: str, include_expired: bool = False
) -> dict[str, Any] | None:
    """The upload row `upload_id` names in the namespace, as its uploader `actor` reads it:
    None for a malformed id, a row that is missing, another writer's (an upload is its
    uploader's to use) or, unless `include_expired`, one past its expiry."""
    from server.core.ch import own_write_reads

    upload_id = _uuid(upload_id) or ""
    if not upload_id:
        return None
    if pg.enabled():
        upload = await pg_uploads.get(org, namespace, upload_id)
    else:
        # The upload's replica wrote the row; this call may land on another one.
        with own_write_reads():
            upload = await ingestions.get_upload(org, namespace, upload_id)
    if upload is None or upload["actor"] != actor:
        return None
    return upload if include_expired or not _expired(upload) else None


def _expired(upload: dict[str, Any]) -> bool:
    return bool(upload["expires_at"] <= datetime.now(UTC).replace(tzinfo=None))


async def handle_knowledge_ingest(input: KnowledgeIngestInput) -> KnowledgeIngestOutput:
    # not served: a write's prior row; the write serves no text
    from server.knowledge.app.writes import authorship, folded_metadata, writer_author_kind
    from server.knowledge.store import documents as documents_repo

    if bool(input.upload_id) == input.recheck_hidden:
        raise ValidationError(
            mark_notes.refusal_text("upload_or_recheck"), reason="upload_or_recheck"
        )
    if input.recheck_hidden:
        return await _recheck(input)

    # A link or a date the document cannot store is refused here, before the job is queued.
    input = input.model_copy(update={"metadata": folded_metadata(input)})
    author = authorship(input)
    # A live source's schema card takes no upload: its cards writer writes it alone.
    require_live_card_writer(input.source_uri, author["actor"])
    # Under the Postgres authority a key a commit cannot store is refused here (422),
    # before the job spends an extraction and an embedding to fail at its publish.
    documents_repo.check_storable(
        [{"org": input.org, "namespace": input.namespace, "source_uri": input.source_uri, **author}]
    )
    prior = await documents_repo.get_one(
        input.org, input.namespace, input.source_uri, include_superseded=True
    )
    # New text on a repository's document, and an agent's on a protected one, is refused
    # before the job is queued (423), as is an agent's over a published document under
    # Agent drafts (403 review_required: a draft holds text, not an original); the
    # publish judges again under the source's claim.
    await document_rules.judge(
        "knowledge.ingest",
        org=input.org,
        namespace=input.namespace,
        uri=input.source_uri,
        actor=author["actor"],
        prior=prior,
        write_tags=input.tags,
    )
    # So is one dropping a held document's source:* tag (423), checked again at the publish.
    await legal_holds.assert_tags_kept(
        input.org, input.namespace, {input.source_uri: (prior, input.tags)}
    )
    room = await org_quota.room(input.org, org_quota.DOCUMENTS)
    if room is not None and room <= 0:
        # A new source of an org at its documents limit is refused before the job is
        # queued; a new version of a live one is not.
        new = documents_repo.new_source(prior)
        org_quota.refuse_past_room(input.org, org_quota.DOCUMENTS, new, room)
    upload = await find_upload(
        input.org, input.namespace, input.upload_id, actor=author["actor"], include_expired=True
    )
    if upload is None:
        raise NotFoundError("no upload of this id in the namespace")
    if _expired(upload):
        raise PreconditionFailedError("the upload expired; upload the file again")
    # '' for a name refused by name when the job runs (`unsupported_format`).
    fmt = read_format(upload["filename"], upload["content_type"], input.options.format)
    # Decided here, where the uploader's token is read: the worker that publishes the job
    # holds no request.
    if fmt == MAIL_FORMAT:
        # Other people's words beside the uploader's: the class `source_class_for` gives
        # a mail file, and so of no author kind of the uploader's.
        author = authorship(input, ingested_format=fmt)
        return await _queue_mail(input, upload, author, await writer_author_kind(author) or "")
    author_kind = await writer_author_kind(author) or ""
    # Read only for a mail upload; on any other file they have no effect.
    not_mail = [f for f in ("mailbox", "mail_source", "own_mail") if getattr(input, f)]
    if fmt in MEDIA_FORMATS:
        return await _queue_media(input, upload, author, fmt, author_kind, not_mail)
    ignored = ["transcription"] if input.transcription is not None else []
    ignored += not_mail
    # A file the server converts has its format named in the job's options, so an older
    # worker, which converts none, fails the job `unsupported_format` instead of storing
    # its bytes as text. Its title stays empty when the ingest names none: the conversion
    # takes the file's own title, else its name (`ingest_run._converted`).
    converted = fmt if fmt in SERVER_FORMATS else ""
    options = input.options.model_copy(update={"format": converted}) if converted else input.options
    # Masked as a write's are, so the job row holds no value either (`ingest_run._parse`
    # masks them again for a job any build queued).
    title, description = await screening.masked_all(
        [input.title or ("" if converted else upload["filename"]), input.description]
    )
    row = ingestions.ingestion_row(
        **author,
        author_kind=author_kind,
        org=input.org,
        namespace=input.namespace,
        ingestion_id=str(uuid.uuid4()),
        source_uri=input.source_uri,
        upload_id=upload["upload_id"],
        sha256=upload["sha256"],
        filename=upload["filename"],
        content_type=upload["content_type"],
        title=title,
        description=description,
        tags=input.tags,
        metadata=json.dumps(input.metadata, sort_keys=True),
        options=options.model_dump_json(),
        expected_revision=-1 if input.expected_revision is None else input.expected_revision,
        allow_partial=input.allow_partial,
        state="pending",
    )
    await ingest_jobs.submit(row)
    return _queued(row, ignored)


def _no_mail_source_text(namespace: str, name: str) -> str:
    return f"{namespace} has no mail source named {name}"


def _mailbox_unnamed_text(namespace: str, name: str, mailbox: str) -> str:
    return (
        f"Mail source {name} does not name {mailbox}; `loom knowledge source inspect "
        f"--namespace {namespace} --name {name}` lists its mailboxes"
    )


async def _mail_options(input: KnowledgeIngestInput) -> mail_rules.MailOptions:
    """What a mail upload's job is written for: the mailbox and the mail source it names,
    checked now, or with `own_mail` the caller's person, whose own threads it writes. 422
    when `mailbox` and `mail_source` are not sent together, and when a file is sent with
    both or neither of a mailbox and `own_mail`; 403 `person_required` for `own_mail` from a
    token that acts for no person; for a mailbox, 403 for a caller who is no
    admin of the namespace, before any source is read, as the source list shows a source's
    mailboxes to an admin alone; then 422 when the namespace has no mail source of that
    name, and when that source does not name the mailbox, whatever another mail source
    names. The guard and the mailbox's list are read again when the job runs."""
    from server.auth.context import current_auth
    from server.auth.own_namespace import person_behind

    if bool(input.mailbox) != bool(input.mail_source):
        raise ValidationError(
            "mailbox and mail_source: send both, the mailbox and the name of the mail "
            "source that names it",
            reason="mailbox_needs_source",
        )
    if bool(input.mailbox) == input.own_mail:
        raise ValidationError(
            "a mail file is written for a mailbox or as your own: send mailbox with "
            "mail_source, or own_mail, and not both",
            reason="mail_owner_needed",
            field="own_mail",
        )
    if input.own_mail:
        person = person_behind(current_auth(), input.org).lower()
        if not person:
            # No verified address to keep a thread by, so the job could only fail.
            raise AuthInsufficientError(
                "own_mail: this token acts for no person, so no thread is its own; sign in "
                "or call with a personal token",
                reason="person_required",
            )
        return mail_rules.MailOptions(person=person)
    # The threads become the source's copies, which every member of the mailbox reads.
    await source_ops.require_source_admin(
        input.org, input.namespace, "a namespace administrator uploads mail for a mailbox"
    )
    # Each thread's copy is addressed by an id the source's own ids are bounded by.
    if len(input.source_uri.encode()) + mail_rules.MAILBOX_SUFFIX_BYTES > MAX_ITEM_ID_BYTES:
        raise ValidationError(
            f"source_uri: at most {MAX_ITEM_ID_BYTES - mail_rules.MAILBOX_SUFFIX_BYTES} "
            "bytes for an upload for a mailbox",
            field="source_uri",
        )
    name = normalize_name(input.mail_source)
    src = await sources_store.get_source(input.org, input.namespace, name)
    config = await mail_guard.config_of(src) if src is not None and is_assigned(src) else None
    if src is None or config is None:
        raise ValidationError(
            _no_mail_source_text(input.namespace, input.mail_source),
            reason="no_mail_source",
            field="mail_source",
        )
    mailbox = input.mailbox.strip().lower()
    if mailbox not in config.mailboxes:
        raise ValidationError(
            _mailbox_unnamed_text(input.namespace, input.mail_source, input.mailbox),
            reason="mailbox_unnamed",
            field="mailbox",
        )
    return mail_rules.MailOptions(mailbox=mailbox, mail_source=name, source_id=src.source_id)


def _mail_ignored(input: KnowledgeIngestInput, mail: mail_rules.MailOptions) -> list[str]:
    """The fields sent with a mail upload that its job reads nothing of: each thread takes
    its subject as its title and is written over whatever revision it holds, and a thread
    a write refuses leaves the job `partial` whatever `allow_partial` says. An upload for a
    mailbox writes the source's copies, which carry none of the upload's metadata."""
    unread = {
        "title": bool(input.title),
        "description": bool(input.description),
        "expected_revision": input.expected_revision is not None,
        "allow_partial": input.allow_partial,
        "transcription": input.transcription is not None,
    }
    if mail.mailbox:
        unread |= {
            "metadata": bool(input.metadata.keys() - {LINK_KEY, DATE_KEY}),
            "source_link": bool(input.source_link),
            "source_modified_at": bool(input.source_modified_at),
        }
    return [f for f, sent in unread.items() if sent]


async def _queue_mail(
    input: KnowledgeIngestInput,
    upload: dict[str, Any],
    author: dict[str, str],
    author_kind: str,
) -> KnowledgeIngestOutput:
    """The job of a `.eml` or `.mbox` upload, once every live replica threads mail (503
    `rollout_incomplete` before: no job is written, and an older build would read the file
    as text). Its format and what it is written for are named in its options
    (`_mail_options`), and its answer names the fields it reads nothing of
    (`_mail_ignored`). The document addresses are built from `source_uri` when it runs."""
    await machines.require_fleet(get_client(), mail_rules.MAIL_UPLOAD_MIGRATION)
    mail = await _mail_options(input)
    options = {
        **input.options.model_dump(mode="json"),
        "format": MAIL_FORMAT,
        "mail": mail.model_dump(mode="json"),
    }
    row = ingestions.ingestion_row(
        **author,
        author_kind=author_kind,
        org=input.org,
        namespace=input.namespace,
        ingestion_id=str(uuid.uuid4()),
        source_uri=input.source_uri,
        upload_id=upload["upload_id"],
        sha256=upload["sha256"],
        filename=upload["filename"],
        content_type=upload["content_type"],
        title="",
        description="",
        tags=input.tags,
        metadata=json.dumps(input.metadata, sort_keys=True),
        options=json.dumps(options, sort_keys=True),
        expected_revision=-1,
        allow_partial=False,
        state="pending",
    )
    await ingest_jobs.submit(row)
    return _queued(row, _mail_ignored(input, mail))


async def _media_format(fmt: str, *, gated: bool) -> KnowledgeFormat:
    """Audio or video as the formats list answers it: unknown while its route cannot be
    read; else available when the route declares it and every live replica transcribes
    (`gated`), with the effective length bound."""
    exts, media_types = names_of(fmt)
    try:
        async with asyncio.timeout(extractors.CAPABILITIES_READ_S):
            route = await extractors.media_route(fmt)
    except (extractors.ExtractorUnavailable, TimeoutError):
        return KnowledgeFormat(format=fmt, extensions=exts, media_types=media_types)
    bound = (
        None
        if route is None
        else media.effective_max_seconds(settings.knowledge_stt_max_media_seconds, route)
    )
    return KnowledgeFormat(
        format=fmt,
        extensions=exts,
        media_types=media_types,
        available=route is not None and gated,
        max_media_seconds=bound,
    )


def _retrieval(state: str) -> str:
    return {"ready": "ready", "partial": "ready", "failed": "failed", "cancelled": "cancelled"}.get(
        state, "pending"
    )


def _status(job: dict[str, Any], cancelled: bool) -> KnowledgeIngestStatusOutput:
    """The job as the status op answers it. A pending job with a cancel is
    `cancelled` already: no worker will run it (`take_and_run` ends it), unless it
    published and waits only to write its turn map, which a cancel does not undo."""
    waiting = published_waiting(job)
    if cancelled and job["state"] == "pending" and not waiting:
        job = {**job, "state": "cancelled", "error_code": "cancelled"}
        job["error_message"] = "cancelled before it ran"
    expected = int(job["expected_revision"])
    waits = job["state"] == "pending" and (
        job["error_code"] in ("retrying", TURN_MAP_RETRYING) or job["error_code"] in media.Waits
    )
    return KnowledgeIngestStatusOutput(
        found=True,
        ingestion_id=job["ingestion_id"],
        source_uri=job["source_uri"],
        state=job["state"],
        stage=job["stage"],
        attempts=int(job["attempts"]),
        error_code=job["error_code"],
        error_message=job["error_message"],
        format=job["format"],
        coverage=json.loads(job["coverage"]) if job["coverage"] else None,
        warnings=list(job["warnings"]),
        chunks=int(job["chunks"]),
        revision=int(job["revision"]),
        expected_revision=None if expected < 0 else expected,
        filename=job["filename"],
        retrieval="ready" if waiting else _retrieval(job["state"]),
        cancel_requested=cancelled,
        created_at=job["created_at"],
        updated_at=job["updated_at"],
        media=_media_status(job) if job["format"] in MEDIA_FORMATS else None,
        next_attempt_at=job["next_attempt_at"] if waits else None,
    )


def _media_status(job: dict[str, Any]) -> KnowledgeIngestMediaStatus:
    """An audio or video job's length and transcriber, once transcribed."""
    try:
        record = app_media.media_job(job)
    except ValueError:  # a record no build wrote: nothing to say of it
        return KnowledgeIngestMediaStatus()
    return KnowledgeIngestMediaStatus(
        seconds=record.seconds,
        transcribed_by=discussion_hits.transcribed_by_out(record.transcribed_by),
    )


async def handle_knowledge_ingest_status(
    input: KnowledgeIngestStatusInput,
) -> KnowledgeIngestStatusOutput:
    from server.core.ch import own_write_reads

    job_id = _uuid(input.ingestion_id)
    with own_write_reads():
        job = await ingest_jobs.get(input.org, input.namespace, job_id) if job_id else None
        if job is None:
            return KnowledgeIngestStatusOutput(found=False, ingestion_id=input.ingestion_id)
        cancelled = await ingest_jobs.cancel_requested(
            input.org, input.namespace, job["ingestion_id"]
        )
    out = _status(job, cancelled)
    if out.source_uri:  # the file's name may spell a value its item holds
        stored = (input.namespace, out.source_uri)
        await field_masking.mask_answers(input.org, [(stored, out)], "ingest_status")
    return out


async def handle_knowledge_ingest_cancel(
    input: KnowledgeIngestCancelInput,
) -> KnowledgeIngestCancelOutput:
    """A pending job is cancelled at once; a running one stops before it publishes, a mail
    upload before its next thread, keeping the threads it wrote; a finished or published
    one stays as it is. A job that published and waits only to write its turn map counts
    as published, and a mail upload's status counts the threads it wrote
    (`mail_ingest.run_mail_job`). The cancel is recorded apart from the job's versions
    (`ingest_jobs.request_cancel`), and the job is read again after it is written: still
    pending then and not published, no worker has started it, and the one that takes it
    reads the cancel first."""
    from server.core.ch import own_write_reads
    from server.knowledge.app.writes import authorship_of

    job_id = _uuid(input.ingestion_id)
    with own_write_reads():
        job = await ingest_jobs.get(input.org, input.namespace, job_id) if job_id else None
        if job is None:
            return KnowledgeIngestCancelOutput(found=False)
        # A published job waiting to write its turn map has nothing left to cancel.
        if job["state"] not in OPEN_STATES or published_waiting(job):
            return KnowledgeIngestCancelOutput(found=True, state=job["state"], cancelled=False)
        job_id = job["ingestion_id"]
        author = authorship_of(
            agent="", session_id="", source_class=None, actor=document_rules.review_actor()
        )
        await ingest_jobs.request_cancel(input.org, input.namespace, job_id, author)
        job = await ingest_jobs.get(input.org, input.namespace, job_id)
    if job is None:  # erased meanwhile
        return KnowledgeIngestCancelOutput(found=False)
    if published_waiting(job):  # it published between the two reads
        return KnowledgeIngestCancelOutput(found=True, state=job["state"], cancelled=False)
    if job["state"] == "pending":
        return KnowledgeIngestCancelOutput(found=True, state="cancelled", cancelled=True)
    if job["state"] == "processing":
        return KnowledgeIngestCancelOutput(found=True, state="processing", cancelled=True)
    # It ended between the two reads: a published revision stays published.
    return KnowledgeIngestCancelOutput(
        found=True, state=job["state"], cancelled=job["state"] == "cancelled"
    )


async def handle_knowledge_ingest_retry(
    input: KnowledgeIngestRetryInput,
) -> KnowledgeIngestRetryOutput:
    """Queue a failed job again from its stored upload (`ingest_jobs.reopen`). A job
    of another namespace answers as a missing one does. A job in any other state is
    answered as it is, and a second call finds the job pending and queues nothing."""
    from server.core.ch import own_write_reads

    job_id = _uuid(input.ingestion_id)
    with own_write_reads():
        job = await ingest_jobs.get(input.org, input.namespace, job_id) if job_id else None
        if job is None:
            return KnowledgeIngestRetryOutput(found=False)
        if job["state"] != "failed":
            return KnowledgeIngestRetryOutput(
                found=True, state=job["state"], next_attempt_at=_due(job)
            )
        await _require_rerunnable(job)
        if not await ingest_jobs.reopen(job):  # queued again or taken meanwhile
            job = await ingest_jobs.get(input.org, input.namespace, job["ingestion_id"])
            if job is None:
                return KnowledgeIngestRetryOutput(found=False)
            return KnowledgeIngestRetryOutput(
                found=True, state=job["state"], next_attempt_at=_due(job)
            )
    return KnowledgeIngestRetryOutput(
        found=True, state="pending", retried=True, next_attempt_at=utc_now()
    )


def _due(job: dict[str, Any]) -> datetime | None:
    """When a pending job runs next, as aware UTC; None for a job in any other state."""
    return as_aware_utc(job.get("next_attempt_at")) if job.get("state") == "pending" else None


async def _require_rerunnable(job: dict[str, Any]) -> None:
    """409 with a `reason` for a failed job that cannot run again as it is: cancelled,
    its upload no longer stored, or its document's text written, or the document deleted,
    since it was submitted, which its older file would overwrite or bring back. The
    document is the row the address answers the caller by (`source_claims.judged_head`):
    of the newest row under the job's namespace and under its derived shadow, the live
    ones, else the newest deleted one, the newest the caller's label scope admits. A
    document the scope hides, one a labelled write moved into the shadow included,
    answers as an address that holds nothing, as `knowledge.get` answers it, so no reason
    tells of a write the caller does not read."""
    from server.knowledge.store import blobs
    from server.knowledge.store import documents as documents_repo

    # not served: the judged row's times alone are compared; no text reaches the caller
    org, ns = job["org"], job["namespace"]
    if await ingest_jobs.cancel_requested(org, ns, job["ingestion_id"]):
        raise PreconditionFailedError(
            "the job was cancelled; ingest the file again to run it", reason="cancel_requested"
        )
    if await blobs.locate(org, ns, job["sha256"]) is None:
        raise PreconditionFailedError(
            "the uploaded original is no longer stored; upload the file again with "
            "knowledge.ingest",
            reason="original_gone",
        )
    # Each name's latest row, a deletion's included: its deletion time is its
    # `superseded_at`. Both names are read whatever the address holds.
    scope = await documents_repo.judged_scope(org, ns)
    found = await asyncio.gather(
        *(
            documents_repo.get_one(org, name, job["source_uri"], include_superseded=True)
            for name in naming.key_names(ns)
        )
    )
    latest = source_claims.judged_head(found, scope)
    if latest is not None:
        # The call's audit rows name the document only to its label's readers.
        audit_label.note(latest)
    if latest is not None and as_aware_utc(latest.superseded_at or latest.ingested_at) > (
        as_aware_utc(job["created_at"])
    ):
        raise PreconditionFailedError(
            "the document was written or deleted after the job was submitted; ingest the "
            "file again to replace it",
            reason="superseded",
        )


async def handle_knowledge_formats(input: KnowledgeFormatsInput) -> KnowledgeFormatsOutput:
    """Each known format with the names that select it and whether a configured
    extractor declares it: unknown (None) while the service it goes to cannot be read.
    A format the server converts itself is available, mail once every live replica
    threads it. Audio and video are
    available once their transcriber declares them and every live replica transcribes,
    with the longest media transcribed."""
    gated = await instances.fleet_at_cached(media.MEDIA_MIGRATION)
    mail_taken = await instances.fleet_at_cached(mail_rules.MAIL_UPLOAD_MIGRATION)
    # The services and the media routes are read at once, each within its bound.
    media_formats = asyncio.gather(*(_media_format(fmt, gated=gated) for fmt in MEDIA_FORMATS))
    served, formats = await asyncio.gather(extractors.format_availability(), media_formats)
    for fmt in KNOWN_FORMATS + SERVER_FORMATS:
        exts, media_types = names_of(fmt)
        url = "server" if fmt in SERVER_FORMATS else served[fmt]
        # Mail is taken once every live replica threads it (`_queue_mail`).
        available = None if url is None else bool(url) and (fmt != MAIL_FORMAT or mail_taken)
        formats.append(
            KnowledgeFormat(
                format=fmt, extensions=exts, media_types=media_types, available=available
            )
        )
    formats.sort(key=lambda f: f.format)
    return KnowledgeFormatsOutput(
        formats=formats,
        max_upload_bytes=settings.knowledge_upload_max_bytes,
        refused_extensions=legacy_extensions(),
        default_format=DEFAULT_FORMAT,
    )
