"""A mail upload's job (docs/guides/mail-sources.md, "Uploading mail"): a `.eml` or `.mbox`
file `knowledge.ingest` queued as the server format `mail`, threaded here into one document
a thread (`mail_ingest.threads_of`, the mail composer of `email_thread.compose_messages`).

For a mailbox. An upload that names `mailbox` and `mail_source`, which only a namespace
admin submits, is written as that source's copies, as a worker's put of the thread would
be (`worker_mail.write`), under the source's turn lease, which the job takes as a worker
original's write does (`media_sources.under_turn_lease`). The job waits while the source
stores no new copy: paused, held by its environment tier, or withheld for an
acknowledgement. The guard is asked again when the job runs: a mailbox it no longer
admits refuses the whole job (`mailbox_refused` with its rule) before anything is
written. Each thread takes the list the source's stored threads of the mailbox carry
(`mail_access.list_for`), never one of the upload's own; with none known the job fails
`mailbox_members_unknown`. A thread the source's exclusion list, or its retention or
first-run window, keeps out is refused, as a put of it is admitted to nothing
(`worker_originals.admit`). A copy is the source's, so it carries the sync worker's
actor; an audit row for each part the job stores, written as soon as the part is stored,
names the uploader (`_audit_uploaded`). A copy an upload wrote holds `MAIL_UPLOAD_KEY`:
the worker's listing leaves it out, so no turn reports it absent, and a turn's end
renews its list from the mailbox's current one when it is off the mailbox's members or
past half the source's bound (`keep_lists`), as a worker sends its own threads again, so
it stays as readable as they are. The source's sync state names the mailbox first, with
what its copies' lists hold (`rules.UploadedLists`), so a turn's end reads nothing for a
source no upload wrote to, nor for a mailbox whose copies need no renewal.

A person's own thread. An upload that names no mailbox keeps, of each thread, the messages
one of the uploader's verified addresses sent or received (`aliases.verified_tie`: their
sign-in and provisioned addresses, never one they typed), and writes each thread left with
any as the uploader's document: labelled with the person entry of their login handle, the
one a request reads as them (`aliases.canonical_subject`), so only they read it, stored in
the namespace's derived shadow, class `imported`, under their own user so their erasure
removes it. A file holding no thread of theirs fails `mail_not_own`. An uploader whose
handle the directory's read does not answer (`_handle`) is refused before anything is
written, as when the directory cannot be read: the job is tried again, then fails.

Either way a thread's address is built from the upload's `source_uri` and its thread key,
so the same file uploaded again under it rewrites the same documents (`unchanged` when
equal), and at most `MAX_MBOX_THREADS` threads are written: past it the job ends `partial`.
A thread a write refuses is named by its refusal (`_refused_as`), and the job writes the
others. A cancel, read before each thread is written, stops the job (`rules.Cancelled`),
the threads written before it kept and counted. Each thread takes its subject as its
title. A message sent only as HTML is read as text through the document extractor first,
its hidden passages left out, only when its thread's composition reads it
(`rules.reading_of`) and the source's retention keeps the thread in: the threads up to
`HTML_READS` past the one being written are read meanwhile (`_read_ahead`), so a cancel
spends at most their reads.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import functools
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple

from server.auth import aliases
from server.core.background import gather_or_cancel
from server.core.ch import query_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.document_formats import extension_of, media_type_of
from server.core.errors import (
    BackendUnavailableError,
    ChecksRequiredError,
    LoomServerError,
    SourceAddressTakenError,
    ValidationError,
)
from server.core.hashing import sha256_text
from server.core.label_scope import PERSON_ENTRY_PREFIX
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerDocument
from server.knowledge.app import (
    catalog_tags,
    collection_wide_ack,
    extractors,
    mail_access,
    mail_guard,
    media_sources,
    mirror_access_sets,
    removal_audit,
    source_tiers,
    worker_mail,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.app.extractors import ExtractionFailed, FormatUnavailable
from server.knowledge.domain import access_list, email_thread, hidden_text
from server.knowledge.domain import mail_ingest as rules
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_uri,
    copy_uri,
    decode_assigned_source,
)
from server.knowledge.domain.card_tags import Wanted
from server.knowledge.domain.coverage_state import admin_paused
from server.knowledge.domain.email_thread import PART_KEY, PARTS_KEY, THREAD_KEY
from server.knowledge.domain.ingest_states import JobFailed
from server.knowledge.domain.kinds.mail import EmailMessage
from server.knowledge.domain.mail_guard import member_report
from server.knowledge.domain.mail_upload import MailUploadInvalid, parse_eml, parse_mbox
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    is_assigned,
    json_object,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as store
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

# The op a mail upload's writes are made, routed, counted and audited as.
OP: Final = "knowledge.ingest"
# The op a turn's end renews the lists of uploaded copies under, as the query tag and
# the route its writes name: the commit that ended the turn.
KEEP_ROUTE: Final = "knowledge.source.worker.commit"
KEEP_TAG: Final = "knowledge.mail_upload.lists"
# not a setting: the copies of one mailbox whose list a turn's end renews, those off its
# members first, then the oldest; the next turn's end renews the next, within half the
# source's bound on a list
KEEP_PAGE: Final = 500
# not a setting: the bodies sent only as HTML a job reads through the extractor at once,
# and how many threads past the one being written it reads them for
HTML_READS: Final = 4
# What a mailbox upload's write waits on, as a worker original's media write does: the
# source's cap or budget.
_BUSY: Final = frozenset({"over_cap", "over_budget"})
# What a thread's write refuses for that thread alone: the job writes the others. A
# person's own thread is written at an address only they write, so no other writer's
# document is ever there.
_OWN_REFUSED: Final = (ChecksRequiredError, ValidationError)
_REFUSED: Final = (SourceAddressTakenError, *_OWN_REFUSED)
# Whether a cancel of the job was asked (`ingest_run._cancelled`), read before each thread.
Cancel = Callable[[], Awaitable[bool]]


def _refused_as(e: LoomServerError) -> str:
    """The reason a refused write of a thread is named by: the refusal's own, else its
    code (`source_address_taken`, `checks_required`, `validation_failed`)."""
    return str(e.extra.get("reason") or e.code.lower())


def _messages(job: Mapping[str, Any], data: bytes) -> list[EmailMessage]:
    """The file's messages: an `.mbox` file's (by its name, else its media type), else the
    one message of an `.eml` file. JobFailed `mail_invalid` names what the reader refused."""
    mbox = extension_of(str(job["filename"])) == "mbox" or (
        media_type_of(str(job["content_type"])) == "application/mbox"
    )
    try:
        return parse_mbox(data) if mbox else [parse_eml(data)]
    except MailUploadInvalid as e:
        raise JobFailed(rules.INVALID, str(e)) from e


def _threads(job: Mapping[str, Any], data: bytes) -> list[rules.UploadThread]:
    """The file's messages (`_messages`) as threads (`rules.threads_of`), under the thread
    window in force."""
    window_days = settings.knowledge_mail_thread_window_days
    return rules.threads_of(_messages(job, data), window_days=window_days)


async def run_mail_job(job: Mapping[str, Any], data: bytes, cancelled: Cancel) -> rules.Counts:
    """The job's file `data` written as its threads, for its mailbox or as the uploader's
    own (`MailOptions`); the counts of what it made of them. JobFailed ends the job with
    its code: `unsupported_format` for a job with no mail options, `cancelled`
    (`rules.Cancelled`, with the counts so far) once `cancelled` answers true before a
    thread, `no_threads` only when no thread is left past the bound either;
    `media_sources.SourceBusy` and `Deferred` leave it waiting, nothing of it written past
    the threads it wrote, which its next run answers `unchanged`. That run composes them
    again, reading their HTML bodies through the extractor again: a thread is composed
    before its write answers `unchanged`, and its stored revision, the file's hash, does
    not say which sender rules composed it, so a skip by revision would keep a rule change
    from reaching it when the file is uploaded again."""
    plan = rules.MailOptions.of(json_object(str(job["options"] or "")))
    if plan is None:
        raise JobFailed("unsupported_format", rules.UNQUEUED_TEXT)
    # Parsed and threaded off the event loop: an `.mbox` file holds up to 50,000 messages.
    threads = await asyncio.to_thread(_threads, job, data)
    counts = rules.Counts(found=len(threads))
    if plan.mailbox:
        await _for_mailbox(job, plan, threads, counts, cancelled)
    else:
        await _own(job, plan, threads, counts, cancelled)
    if not counts.kept and not counts.refused and not counts.past_bound:
        said = rules.NO_THREADS_TEXT if plan.mailbox else rules.NO_OWN_THREADS_TEXT
        raise JobFailed(rules.NO_THREADS, said)
    return counts


def _bounded(threads: list[rules.UploadThread], counts: rules.Counts) -> list[rules.UploadThread]:
    """The first `MAX_MBOX_THREADS` of `threads`, the rest counted past the bound."""
    counts.past_bound = max(0, len(threads) - rules.MAX_MBOX_THREADS)
    return threads[: rules.MAX_MBOX_THREADS]


def _bounds() -> dict[str, int]:
    """The thread window and message bound in force, as the composer takes them."""
    return {
        "window_days": settings.knowledge_mail_thread_window_days,
        "per_thread_max": settings.knowledge_mail_messages_per_thread_max,
    }


async def _html_text(m: EmailMessage, reads: asyncio.Semaphore) -> str | None:
    """The body of `m`, sent only as HTML, read as text through the document extractor once
    `reads` lets it, its hidden passages left out; None for one the extractor refuses or
    that no extractor reads. An extractor that does not answer raises, and the job is
    tried again."""
    async with reads:
        try:
            reading = await extractors.read_source_file(
                m.body_html.encode("utf-8"), name="message.html", fmt="html", media_type="text/html"
            )
        except (ExtractionFailed, FormatUnavailable):
            return None
    return hidden_text.without_hidden(reading.content, reading.hidden.spans)[0]


def _readings(
    threads: Sequence[rules.UploadThread], senders: email_thread.SenderRules
) -> list[rules.Reading | None]:
    """What composing each of `threads` under `senders` reads (`rules.reading_of`), under
    the thread window and message bound in force; decided from no body, off the event
    loop."""
    return [rules.reading_of(t, senders, **_bounds()) for t in threads]


class _Composed(NamedTuple):
    """A thread composed for its write at `address`, the document id it is composed as,
    and how many of its bodies sent only as HTML no extractor read, kept with no text
    (`Counts.html_unread`, counted once the job reaches the thread)."""

    thread: email_thread.Thread
    address: str
    html_unread: int


async def _composed(
    thread: rules.UploadThread,
    reading: rules.Reading,
    document_id: str,
    mailbox: str,
    senders: email_thread.SenderRules,
    reads: asyncio.Semaphore,
) -> _Composed:
    """`thread`, each HTML body its `reading` names read as text (`_html_text`, as `reads`
    lets them) and every other HTML body dropped, since nothing reads it, composed off the
    event loop as the conversation `document_id`, under `senders` and the thread window
    and message bound in force (`compose_messages`)."""
    places = [j for j, m in enumerate(thread.messages) if m.message_id in reading.html]
    read = await gather_or_cancel(*(_html_text(thread.messages[j], reads) for j in places))
    texts = dict(zip(places, read, strict=True))
    messages = (
        dataclasses.replace(
            m, body_text=(texts[j] or "") if j in texts else m.body_text, body_html=""
        )
        for j, m in enumerate(thread.messages)
    )
    compose = functools.partial(
        email_thread.compose_messages,
        rules.in_conversation(messages, document_id),
        mailbox,
        senders=senders,
        **_bounds(),
    )
    composed = await asyncio.to_thread(compose)
    assert composed is not None  # within the parts bound: its reading was decided the same way
    return _Composed(composed, document_id, sum(t is None for t in read))


async def _read_ahead[T, R](
    items: Iterable[T], prepare: Callable[[T], Awaitable[R]]
) -> AsyncGenerator[tuple[T, R], None]:
    """Each of `items` with what `prepare` answers for it, in order, `prepare` running as a
    task for up to `HTML_READS` items past the one given, so the threads ahead are read
    while one is written. Closed early, it cancels and waits for those still running."""
    ahead: collections.deque[tuple[T, asyncio.Future[R]]] = collections.deque()
    try:
        for item in items:
            ahead.append((item, asyncio.ensure_future(prepare(item))))
            if len(ahead) > HTML_READS:
                first, task = ahead.popleft()
                yield first, await task
        while ahead:
            first, task = ahead.popleft()
            yield first, await task
    finally:
        for _item, task in ahead:
            task.cancel()
        await asyncio.gather(*(task for _item, task in ahead), return_exceptions=True)


# -- for a mailbox ---------------------------------------------------------------------


async def _source(job: Mapping[str, Any], plan: rules.MailOptions) -> KnowledgeSource:
    """The mail source the upload names, as registered now: JobFailed `mail_source_gone`
    when it was removed or replaced since the submit; `SourceBusy` while it stores no new
    copy: an administrator paused it, its environment tier holds it, or it is withheld for
    an acknowledgement or a declaration past its deadline (`collection_wide_ack.withheld`).
    The job waits for that, and writes nothing meanwhile."""
    with sequential_reads():
        src = await store.get_source(str(job["org"]), str(job["namespace"]), plan.mail_source)
    if src is None or src.source_id != plan.source_id or not is_assigned(src):
        raise JobFailed(rules.SOURCE_GONE, rules.source_gone_text(plan.mail_source))
    if admin_paused(src) or source_tiers.held(src) or collection_wide_ack.withheld(src):
        raise media_sources.SourceBusy()
    return src


async def _turn(src: KnowledgeSource, holder: str) -> turns.Turn:
    """The turn the job writes under, holding the source's turn lease as `holder`
    (`turns.turn_at`). It is no worker's turn (`claimed_at` None), so its writes update no
    turn's record."""
    try:
        config, _items = decode_assigned_source(src)
    except AssignedSourceRefused as e:
        raise JobFailed(rules.SOURCE_GONE, rules.source_gone_text(src.name)) from e
    return await turns.turn_at(src, config, holder)


async def _for_mailbox(
    job: Mapping[str, Any],
    plan: rules.MailOptions,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
    cancelled: Cancel,
) -> None:
    """Each thread written as the mail source's copy under its turn lease, as a worker
    original's media write is (`media_sources.under_turn_lease`): `SourceBusy` while a
    worker's turn holds the lease, once the job lost it, and while the source cannot take
    a copy yet, the threads written before it kept."""
    src = await _source(job, plan)
    holder = f"mail:{job['ingestion_id']}"
    async with media_sources.under_turn_lease(src, holder):
        turn = await _turn(src, holder)
        await _write_mailbox(job, plan, turn, _bounded(threads, counts), counts, cancelled)


async def _write_mailbox(
    job: Mapping[str, Any],
    plan: rules.MailOptions,
    turn: turns.Turn,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
    cancelled: Cancel,
) -> None:
    """The guard asked about the mailbox now, the mailbox's list read and the mailbox named
    in the sync state as uploaded to (`_list_of`), then each thread the source keeps
    in (`_not_excluded`, `_kept_out`) composed, its HTML bodies read only then
    (`_read_ahead`), and written unless the job was cancelled meanwhile
    (`rules.Cancelled`) or the source turned withheld (`SourceBusy`), every write inside
    the mirror's private scope, and each part stored audited as the uploader's as soon as
    it is (`_audit_uploaded`), so a job or a thread's write stopped later leaves no stored
    part without its row. A thread a write refuses is named by its refusal
    (`_refused_as`)."""
    src, mailbox = turn.src, plan.mailbox
    gate = mail_guard.ThreadGate(
        src,
        turn.detail,
        functools.partial(turns.turn_terms, turn),
        # Read only by `access_status`, which the job never calls: each list it writes is
        # held to its mailbox's report by `list_for`.
        members=True,
    )
    if rule := await gate.rule(mailbox):
        raise JobFailed(rules.REFUSED, rules.refused_text(mailbox, rule))
    access = await _list_of(turn, mailbox)
    senders = await gate.senders()
    wanted = await catalog_tags.wanted_for(src)
    kept = await _not_excluded(turn, str(job["source_uri"]), threads, counts)
    readings = await asyncio.to_thread(_readings, [thread for thread, _id in kept], senders)
    now = utc_now()
    audit_part = functools.partial(_audit_uploaded, job, turn, mailbox)
    reads = asyncio.Semaphore(HTML_READS)

    async def kept_in(
        item: tuple[rules.UploadThread, str, rules.Reading | None],
    ) -> _Composed | None:
        """The thread composed as `document_id`, once the source's retention keeps it in;
        None for one it keeps out, or that has no part to compose."""
        thread, document_id, reading = item
        if reading is None or reading.last_at is None:
            return None
        if await _kept_out(turn, copy_uri(src, document_id), reading.last_at):
            return None
        return await _composed(thread, reading, document_id, mailbox, senders, reads)

    items = ((t, document_id, r) for (t, document_id), r in zip(kept, readings, strict=True))
    async with (
        turns.mirror_scope(src, turn.home),
        contextlib.aclosing(_read_ahead(items, kept_in)) as ready,
    ):
        async for (thread, _id, reading), composed in ready:
            if await cancelled():
                raise rules.Cancelled(counts)
            # The source as read when the job started, against the clock again: an
            # acknowledgement deadline that passed since withholds it, as `_source` finds.
            if collection_wide_ack.withheld(src):
                raise media_sources.SourceBusy()
            if reading is None:
                counts.refused.append(rules.refusal(thread, "too_large"))
                continue
            if reading.last_at is None:
                counts.skipped_automated += 1
                continue
            if composed is None:
                counts.refused.append(rules.refusal(thread, "retention"))
                continue
            counts.html_unread += composed.html_unread
            copy = _copy(job, turn, composed.address, composed.thread, access, wanted)
            try:
                answer = await worker_mail.write(
                    turn,
                    copy,
                    composed.address,
                    composed.thread,
                    write_labels.Declared.implicit_empty(),
                    now,
                    op=OP,
                    on_stored=audit_part,
                )
            except _REFUSED as e:
                counts.refused.append(rules.refusal(thread, _refused_as(e)))
                continue
            if answer.status in _BUSY:
                raise media_sources.SourceBusy()
            if answer.status in worker_mail.HELD:
                counts.kept += 1
            else:
                counts.refused.append(rules.refusal(thread, answer.status))


async def _list_of(turn: turns.Turn, mailbox: str) -> access_list.AccessList | None:
    """The list each copy of `mailbox` is written with on a mirrored source, its newest
    thread's (`mail_access.list_for`), the mailbox then named in the sync state as
    uploaded to (`_mark_uploaded`); None on a source every reader of the namespace reads.
    JobFailed `mailbox_members_unknown` with none known."""
    src = turn.src
    if src.access != MIRRORED_ACCESS:
        return None
    entries = mail_guard.stored_entries(turn.detail)
    access = await mail_access.list_for(src, turn.home, entries, mailbox) if turn.home else None
    if access is None:
        raise JobFailed(rules.MEMBERS_UNKNOWN, rules.members_unknown_text(mailbox))
    await _mark_uploaded(turn, mailbox, access)
    return access


async def _not_excluded(
    turn: turns.Turn,
    source_uri: str,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
) -> list[tuple[rules.UploadThread, str]]:
    """`threads` less those whose copy the source's exclusion list keeps out, each refused
    (`excluded`), as a put of it is admitted to nothing (`worker_originals.admit`), each
    with the document id it is written as; read before any of them is composed or its
    HTML read."""
    excluded = await turns.excluded_addresses(turn)
    kept = []
    for thread in threads:
        document_id = rules.mailbox_document_id(source_uri, thread.key)
        if assigned_uri(turn.src.source_id, document_id) in excluded:
            counts.refused.append(rules.refusal(thread, "excluded"))
        else:
            kept.append((thread, document_id))
    return kept


async def _kept_out(turn: turns.Turn, uri: str, last_at: datetime) -> bool:
    """Whether the source's retention or first-run window keeps out the copy at `uri`, by
    `last_at`, the time of the last message its thread keeps, as it keeps out a put
    (`turns.kept_by_controls`): never on a source that takes no retention. A source
    withheld meanwhile keeps every copy out here; the job's loop waits for it instead."""
    held = functools.partial(turns.holds_copy, turn.src, turn.home, uri, "")
    return await turns.kept_by_controls(turn, last_at.isoformat(), copy_held=held)


async def _audit_uploaded(job: Mapping[str, Any], turn: turns.Turn, mailbox: str, uri: str) -> None:
    """The audit row of the copy part at `uri` the job stored, under the uploader's actor:
    a copy is the source's and carries the sync worker's actor, as does the row the part's
    write leaves (`turns.write_copy`), so this row is what names who uploaded it. It names
    the part's address and the mailbox only by their hash, as that row does, and the job."""
    src = turn.src
    await audit.emit(
        OP,
        org=src.org,
        namespace=turn.home,
        actor=str(job["actor"]),
        subject={
            "source_id": src.source_id,
            "address_sha256": removal_audit.address_sha256(uri),
            "mailbox_sha256": sha256_text(mailbox),
            "ingestion_id": str(job["ingestion_id"]),
        },
    )


async def _mark_uploaded(turn: turns.Turn, mailbox: str, access: access_list.AccessList) -> None:
    """Name `mailbox` in the source's sync state as one mail uploads wrote copies for
    (`UPLOADED_MAILBOXES_KEY`), before the first is written, so each turn's end renews
    their lists (`keep_lists`): with what `access`, the list the job writes them with,
    holds, joined with what the state records of the mailbox's earlier copies
    (`UploadedLists.uploaded`). A record that does not change is not written. The job
    holds the source's turn lease, so no turn writes the state meanwhile."""
    members = mail_access.members_sha256(access.emails)
    held = _uploaded(turn.detail).get(mailbox)
    marked = (
        rules.UploadedLists(members, access.checked_at)
        if held is None
        else held.uploaded(members, access.checked_at)
    )
    if marked != held:
        await _record_uploaded(turn.src, {mailbox: marked})


async def _record_uploaded(
    src: KnowledgeSource, changes: Mapping[str, rules.UploadedLists | None]
) -> None:
    """The source's sync state with `changes` made to `UPLOADED_MAILBOXES_KEY`: each
    mailbox given what every list of its uploaded copies holds, or no longer named for
    None; the rest of the state as stored."""
    key = rules.UPLOADED_MAILBOXES_KEY
    async with source_ops.sources_lease(src.org, src.namespace):
        stored = await source_ops._read_state(src)
        named = {**_uploaded(json_object(stored.get("detail", ""))), **changes}
        kept = {m: lists.as_json() for m, lists in sorted(named.items()) if lists is not None}
        await source_ops._update_state(src, stored, {key: kept}, dropped=() if kept else (key,))


def _uploaded(detail: Mapping[str, Any]) -> dict[str, rules.UploadedLists]:
    """The mailboxes a source's sync state `detail` names as uploaded to, each with what
    every list of its uploaded copies holds."""
    named = detail.get(rules.UPLOADED_MAILBOXES_KEY)
    if not isinstance(named, Mapping):
        return {}
    return {str(m): rules.UploadedLists.of(lists) for m, lists in named.items()}


def _copy(
    job: Mapping[str, Any],
    turn: turns.Turn,
    document_id: str,
    thread: email_thread.Thread,
    access: access_list.AccessList | None,
    wanted: Wanted,
) -> turns.Copy:
    """The copy of the thread `document_id` a worker's put of it would write, but for its
    text: the job's tags, the thread's subject as its title and its first message's time
    and sender (`worker_mail.upload_of`), its last message's time as its date, the file's
    hash as its revision, and `MAIL_UPLOAD_KEY` naming its mailbox by hash."""
    last = thread.parts[-1].record
    upload = KnowledgeSourceWorkerDocument.model_construct(
        document_id=document_id,
        revision=str(job["sha256"]),
        tags=list(job["tags"]),
        partition="",
    )
    checked = worker_mail.upload_of(
        turns.Upload(
            link="",
            date=last.messages[-1].sent_at.isoformat(),
            created="",
            author="",
            title="",
            links=[],
            facets={},
            links_invalid=0,
            facets_invalid=0,
        ),
        thread,
    )
    uri = copy_uri(turn.src, document_id)
    tags, metadata = turns.upload_fields(
        turn, upload, checked, uri, wanted, ingested_format=email_thread.FORMAT
    )
    metadata[rules.MAIL_UPLOAD_KEY] = sha256_text(thread.mailbox)
    return turns.Copy(
        uri=uri,
        home=turn.home,
        title=checked.title,
        text="",
        revision=str(job["sha256"]),
        tags=tags,
        metadata=metadata,
        access=access,
    )


async def keep_lists(turn: turns.Turn, *, lapses_at: float) -> int:
    """At the end of a mirrored mail source's turn whose copies have a home, under its
    lease (the caller's, `turns._keep_sets`): the copies mail uploads wrote for each
    mailbox the sync state names as uploaded to (`UPLOADED_MAILBOXES_KEY`) given the
    mailbox's current list (`mail_access.list_for`) when theirs is off its members or past
    half the source's bound (`_renew`), until `mirror_access_sets.MOVE_ROOM_S` before the
    lease lapses (`lapses_at`, a `time.monotonic` time). How many were renewed. A mailbox
    whose copies all name its reported members, the oldest within half the bound
    (`UploadedLists.current`), reads nothing, nor does a source no upload wrote to. One the
    card no longer names is no longer named: its copies stay as they are, withheld once
    past the bound, until an exclusion names them or the source is removed. A failure is
    logged by type: a copy not renewed is withheld once its list is past the source's
    bound, and the next turn's end renews it."""
    src = turn.src
    if not _uploaded(turn.detail):
        return 0
    until = lapses_at - mirror_access_sets.MOVE_ROOM_S
    renewed = 0
    settled: dict[str, rules.UploadedLists | None] = {}
    with query_tag(KEEP_TAG):
        try:
            stored = await source_ops._read_state(src)  # what this turn's last commit wrote
            detail = json_object(stored.get("detail", ""))
            entries = mail_guard.stored_entries(detail)
            uploaded = _uploaded(detail)
            now = utc_now()
            for mailbox, held in sorted(uploaded.items()):
                if mailbox not in entries:
                    settled[mailbox] = None
                    continue
                report = member_report(entries[mailbox])
                if report is None or held.current(report.sha256, bound_s=turn.bound_s, now=now):
                    continue
                if time.monotonic() >= until:
                    break
                current = await mail_access.list_for(src, turn.home, entries, mailbox)
                if current is not None:
                    renewed += await _renew(turn, mailbox, current, now, until, settled)
            # A record that does not change is not written.
            if changed := {m: lists for m, lists in settled.items() if lists != uploaded[m]}:
                await _record_uploaded(src, changed)
        except Exception as e:  # noqa: BLE001 — a failed renewal must not fail the turn's upkeep
            log.warning("mail uploads: lists not renewed: %s", type(e).__name__)
    return renewed


async def _renew(
    turn: turns.Turn,
    mailbox: str,
    current: access_list.AccessList,
    now: datetime,
    until: float,
    settled: dict[str, rules.UploadedLists | None],
) -> int:
    """The uploaded copies of `mailbox` given `current`, the mailbox's list: each whose
    list, less the time it was read, is not `current`'s, or was read before half the
    source's bound and before `current` was, up to `KEEP_PAGE`, those off `current`'s
    entries first, then the oldest (`store.uploaded_threads`), each row alone written again
    (`keeps_chunks`) until `until`. How many were renewed. `settled` records the mailbox's
    copies once every one of them was read and renewed, or None once none is left."""
    src = turn.src
    due = now - timedelta(seconds=turn.bound_s // 2)
    read_at = access_list.checked_time(current)
    # A copy is never renewed to a list no newer than its own; one with no time, never.
    due_ms = 0 if read_at is None else int(min(due, read_at).timestamp() * 1000)
    rows = await store.uploaded_threads(
        src.org,
        turn.home,
        src.source_id,
        sha256_text(mailbox),
        access_list.to_json(dataclasses.replace(current, checked_at="")),
        due_ms,
        KEEP_PAGE,
    )
    if not rows:
        settled[mailbox] = None
        return 0
    stale = [r for r in rows if r["stale"]]
    guard = functools.partial(turns.commit_guard, turn)
    renewed = 0
    for row in stale:
        if time.monotonic() >= until:
            break
        if await turns.keeps_chunks(
            src,
            turn.home,
            guard,
            row["source_uri"],
            (row["title"], None, row["tags"]),
            row["metadata"],
            access=current,
            route=KEEP_ROUTE,
        ):
            renewed += 1
    # Every stale copy was read (a copy past them, or fewer than a page) and renewed: each
    # names `current`'s members now, and the oldest list is the older of `current` and the
    # first copy left as it was.
    if renewed == len(stale) and (len(stale) < len(rows) or len(rows) < KEEP_PAGE):
        oldest = [current.checked_at] if stale else []
        oldest += [r["checked_at"] for r in rows if not r["stale"]][:1]
        members = mail_access.members_sha256(current.emails)
        settled[mailbox] = rules.UploadedLists(members, functools.reduce(rules.older, oldest))
    return renewed


# -- a person's own thread -------------------------------------------------------------


async def _verified(org: str, person: str) -> frozenset[str]:
    """The addresses of `person` the directory holds verified (`aliases.verified_tie`):
    their sign-in and provisioned addresses and the aliases tied to them; none for a
    caller with no person, or a person no account is."""
    if not person:
        return frozenset()
    spellings, known = await aliases.verified_tie(org, person)
    return frozenset(s.lower() for s in spellings if "@" in s) if known else frozenset()


async def _handle(org: str, person: str) -> str:
    """The login handle of `person`, as the account stores it: the one a request reads as
    them by (`aliases.canonical_subject`, the address a person signs in with read as the
    handle it ties to), the user id their erasure matches (`aliases.account_handle`).
    Raises a retryable 503 (`BACKEND_UNAVAILABLE`), as when the directory cannot be read,
    where the read of that handle ended at its bound with none that is the name
    (`aliases.TooManySpellings`): the account's handle may be stored past the bound, so
    the threads are stamped with no other spelling."""
    canonical = await aliases.canonical_subject(org, person)
    try:
        return await aliases.account_handle(org, canonical) or canonical
    except aliases.TooManySpellings as e:
        raise BackendUnavailableError(rules.HANDLE_UNREAD_TEXT) from e


def own_label(handle: str) -> LabelSet:
    """The label of a person's own thread: the person entry of their login handle alone,
    lower-cased, as a request reads as them (`namespace_labels._person_context`), so only
    they read it (`label_scope.entry_admitted`), declared as content from outside Loom."""
    return LabelSet(
        (f"{PERSON_ENTRY_PREFIX}{handle.lower()}",),
        (),
        "person",
        "person",
        declaration="external",
    )


async def _own(
    job: Mapping[str, Any],
    plan: rules.MailOptions,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
    cancelled: Cancel,
) -> None:
    """Each thread the uploader takes part in written as their own document, the messages
    they took no part in left out of it, its HTML bodies read only then (`_read_ahead`),
    unless the job was cancelled meanwhile (`rules.Cancelled`); JobFailed `mail_not_own`
    when none is theirs."""
    org = str(job["org"])
    addresses = await _verified(org, plan.person)
    mine: list[rules.UploadThread] = []
    for thread in threads:
        kept = rules.own_messages(thread.messages, addresses)
        if kept:
            mine.append(thread._replace(messages=tuple(kept)))
        else:
            counts.not_own += 1
    if not mine:
        raise JobFailed(rules.NOT_OWN, rules.NOT_OWN_TEXT)
    target = str(job["namespace"])
    handle = await _handle(org, plan.person)
    label = own_label(handle)
    actor = str(job["actor"])
    stamp = {
        "agent": str(job["agent"]),
        "user_id": handle,
        "session_id": str(job["session_id"]),
        "actor": actor,
        "source_class": str(job["source_class"]),
    }
    mine = _bounded(mine, counts)
    readings = await asyncio.to_thread(_readings, mine, rules.OWN_SENDERS)
    reads = asyncio.Semaphore(HTML_READS)

    async def composed_of(
        item: tuple[rules.UploadThread, rules.Reading | None],
    ) -> _Composed | None:
        """The thread composed; None for one with no part to compose."""
        thread, reading = item
        if reading is None or reading.last_at is None:
            return None
        address = rules.own_address(str(job["source_uri"]), actor, thread.key)
        return await _composed(thread, reading, address, "", rules.OWN_SENDERS, reads)

    # The label's set first, once: a row is never stored without its entries.
    await write_labels.record_write(org, target, label, actor=actor)
    items = zip(mine, readings, strict=True)
    with pipeline_actor(actor):
        async with contextlib.aclosing(_read_ahead(items, composed_of)) as ready:
            async for (thread, reading), composed in ready:
                if await cancelled():
                    raise rules.Cancelled(counts)
                if reading is None:
                    counts.refused.append(rules.refusal(thread, "too_large"))
                    continue
                if composed is None:  # every message automated mail or a sender left out
                    counts.skipped_automated += 1
                    continue
                counts.html_unread += composed.html_unread
                status = await _write_own(
                    job, target, label, stamp, composed.address, composed.thread
                )
                if status:
                    counts.refused.append(rules.refusal(thread, status))
                else:
                    counts.kept += 1


async def _write_own(
    job: Mapping[str, Any],
    target: str,
    label: LabelSet,
    stamp: dict[str, str],
    address: str,
    thread: email_thread.Thread,
) -> str:
    """Each part of `thread` written at its address in `target`'s derived shadow under
    `label`, over the revision held there, so the same text again is `unchanged`; '' when
    every part was, else why one was not: its outcome, or its refusal (`_refused_as`). The
    write decides over that stored head, read by no request's label scope: the worker runs
    as no reader, and the address is the uploader's alone (`rules.own_address`)."""
    # not served: the stored head's revision alone, the revision its write decides over
    from server.knowledge.app import writes  # it reaches this module through the turns

    org = str(job["org"])
    store_in = write_labels.store_namespace(target, label)
    first = thread.parts[0].composed.title
    for n, part in enumerate(thread.parts):
        composed = part.composed
        uri = email_thread.part_id(address, n)
        title = first if n == 0 else f"{first} (part {n + 1})"
        with sequential_reads():  # the job's own earlier part, or an earlier run's
            head = await documents_repo.get_one(org, store_in, uri)
        body = KnowledgeUpsertInput(
            org=org,
            namespace=store_in,
            source_uri=uri,
            title=title,
            content=composed.text,
            tags=list(job["tags"]),
            metadata={
                **json_object(str(job["metadata"] or "")),
                ITEM_TYPE_KEY: email_thread.FORMAT,
                "ingested_format": email_thread.FORMAT,
                THREAD_KEY: part.record.thread_key,
                PART_KEY: n,
                PARTS_KEY: len(thread.parts),
                "automated_left_out": composed.automated_left_out,
                "stripped_quotes": composed.stripped_quotes,
                "encrypted_messages": composed.encrypted_n,
                "omitted_bodies": composed.omitted_n,
            },
            source_class=stamp["source_class"],
            expected_revision=0 if head is None else head.revision,
        )
        body._label_columns = write_labels.label_columns(label)
        try:
            out = await writes.handle_knowledge_upsert(
                body,
                stamp=stamp,
                turn_map=composed.turn_map(),
                duplicate_hints=False,
                review_route=OP,
            )
        except _OWN_REFUSED as e:
            return _refused_as(e)
        if out.outcome not in ("published", "unchanged"):
            return out.outcome or "refused"
    return ""


__all__ = [
    "HTML_READS",
    "KEEP_PAGE",
    "KEEP_ROUTE",
    "KEEP_TAG",
    "OP",
    "Cancel",
    "keep_lists",
    "own_label",
    "run_mail_job",
]
