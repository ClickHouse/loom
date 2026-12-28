"""A mail upload's job (docs/guides/mail-sources.md, "Uploading mail"): a `.eml` or `.mbox`
file `knowledge.ingest` queued as the server format `mail`, threaded here into one document
a thread (`mail_ingest.threads_of`, the mail composer of `email_thread.compose_messages`).

For a mailbox. An upload that names `mailbox` and `mail_source`, which only a namespace
admin submits, is written as that source's copies, as a worker's put of the thread would
be (`worker_mail.write`), under the source's turn lease, which the job takes as a worker
original's write does (`media_sources.under_turn_lease`). The guard is asked again when
the job runs: a mailbox it no longer admits refuses the whole job (`mailbox_refused` with
its rule) before anything is written. Each thread takes the list the source's stored
threads of the mailbox carry (`mail_access.list_for`), never one of the upload's own;
with none known the job fails `mailbox_members_unknown`. A thread the source's exclusion
list, or its retention or first-run window, keeps out is refused, as a put of it is
admitted to nothing (`worker_originals.admit`). A copy is the source's, so it carries the
sync worker's actor; an audit row for each part the job stores, written as soon as the
part is stored, names the uploader (`_audit_uploaded`). A copy an upload wrote holds
`MAIL_UPLOAD_KEY`: the worker's listing leaves it out, so no turn reports it absent, and
a turn's end renews its list from the mailbox's current one (`keep_lists`), so it stays
as readable as the threads the worker sends. The source's sync state names the mailbox
first, with the list its copies carry (`UPLOADED_MAILBOXES_KEY`), so a turn's end reads
nothing for a source no upload wrote to, nor for a mailbox whose list has not moved.

A person's own thread. An upload that names no mailbox keeps, of each thread, the messages
one of the uploader's verified addresses sent or received (`aliases.verified_tie`: their
sign-in and provisioned addresses, never one they typed), and writes each thread left with
any as the uploader's document: labelled with the person entry of their login handle, the
one a request reads as them (`aliases.canonical_subject`), so only they read it, stored in
the namespace's derived shadow, class `imported`, under their own user so their erasure
removes it. A file holding no thread of theirs fails `mail_not_own`.

Either way a thread's address is built from the upload's `source_uri` and its thread key,
so the same file uploaded again under it rewrites the same documents (`unchanged` when
equal), and at most `MAX_MBOX_THREADS` threads are written: past it the job ends `partial`.
A thread a write refuses is named by its refusal (`_refused_as`), and the job writes the
others. A cancel stops the job before its next thread (`_unless_cancelled`), the threads
written before it kept. Each thread takes its subject as its title. A message sent only as
HTML is read as text through the document extractor first, its hidden passages left out,
and only when its thread's composition reads it (`mail_ingest.html_to_read`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.auth import aliases
from server.core.background import bounded_gather
from server.core.ch import query_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.document_formats import extension_of, media_type_of
from server.core.errors import (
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
    extractors,
    ingest_jobs,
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
from server.knowledge.domain.mail_upload import MailUploadInvalid, parse_eml, parse_mbox
from server.knowledge.domain.source_fields import DATE_KEY, ITEM_TYPE_KEY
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
# not a setting: the copies of one mailbox whose list a turn's end renews; the next turn's
# end renews the rest, each within the source's bound on a list (at least two turns)
KEEP_PAGE: Final = 500
# not a setting: the bodies sent only as HTML one job reads through the extractor at once
HTML_READS: Final = 4
# What a mailbox upload's write waits on, as a worker original's media write does: the
# source's cap or budget.
_BUSY: Final = frozenset({"over_cap", "over_budget"})
# What a thread's write refuses for that thread alone: the job writes the others. A
# person's own thread is written at an address only they write, so no other writer's
# document is ever there.
_OWN_REFUSED: Final = (ChecksRequiredError, ValidationError)
_REFUSED: Final = (SourceAddressTakenError, *_OWN_REFUSED)
# What a job a cancel stopped says.
CANCELLED_TEXT: Final = "cancelled before its next thread; the threads written before it stay"


def _refused_as(e: LoomServerError) -> str:
    """The reason a refused write of a thread is named by: the refusal's own, else its
    code (`source_address_taken`, `checks_required`, `validation_failed`)."""
    return str(e.extra.get("reason") or e.code.lower())


async def _unless_cancelled(job: Mapping[str, Any]) -> None:
    """JobFailed `cancelled` once `knowledge.ingest_cancel` asked the job to stop, read
    before each thread is written: the threads written before it stay."""
    org, namespace, job_id = str(job["org"]), str(job["namespace"]), str(job["ingestion_id"])
    if await ingest_jobs.cancel_requested(org, namespace, job_id):
        raise JobFailed("cancelled", CANCELLED_TEXT)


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


async def run_mail_job(job: Mapping[str, Any], data: bytes) -> rules.Counts:
    """The job's file `data` written as its threads, for its mailbox or as the uploader's
    own (`MailOptions`); the counts of what it made of them. JobFailed ends the job with
    its code: `unsupported_format` for a job with no mail options, `cancelled` once a
    cancel stops it before its next thread, `no_threads` only when no thread is left past
    the bound either; `media_sources.SourceBusy` and `Deferred` leave it waiting, nothing
    of it written past the threads it wrote, which its next run answers `unchanged`."""
    plan = rules.MailOptions.of(json_object(str(job["options"] or "")))
    if plan is None:
        raise JobFailed("unsupported_format", rules.UNQUEUED_TEXT)
    # Parsed and threaded off the event loop: an `.mbox` file holds up to 50,000 messages.
    threads = await asyncio.to_thread(_threads, job, data)
    counts = rules.Counts(found=len(threads))
    if plan.mailbox:
        await _for_mailbox(job, plan, threads, counts)
    else:
        await _own(job, plan, threads, counts)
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


async def _html_text(m: EmailMessage, counts: rules.Counts) -> EmailMessage:
    """`m`, sent only as HTML, read as text through the document extractor, its hidden
    passages left out; one the extractor refuses, or that no extractor reads, keeps no
    body and is counted (`html_unread`). An extractor that does not answer raises, and the
    job is tried again."""
    try:
        reading = await extractors.read_source_file(
            m.body_html.encode("utf-8"), name="message.html", fmt="html", media_type="text/html"
        )
        text = hidden_text.without_hidden(reading.content, reading.hidden.spans)[0]
    except (ExtractionFailed, FormatUnavailable):
        counts.html_unread += 1
        text = ""
    return dataclasses.replace(m, body_text=text, body_html="")


async def _readable(
    threads: Sequence[rules.UploadThread], senders: email_thread.SenderRules, counts: rules.Counts
) -> list[rules.UploadThread | None]:
    """Each of `threads` with the bodies sent only as HTML that its composition reads under
    `senders` (`rules.html_to_read`, decided off the event loop) read as text,
    `HTML_READS` at a time across the job, and every other HTML body dropped, since
    nothing reads it; None for a thread past the composer's parts bound, which is composed
    from no body."""

    def to_read() -> list[frozenset[str] | None]:
        return [rules.html_to_read(t, senders, **_bounds()) for t in threads]

    wanted = await asyncio.to_thread(to_read)
    places = [
        (i, j)
        for i, ids in enumerate(wanted)
        if ids
        for j, m in enumerate(threads[i].messages)
        if m.message_id in ids
    ]
    read = await bounded_gather(
        HTML_READS, (_html_text(threads[i].messages[j], counts) for i, j in places)
    )
    texts = dict(zip(places, read, strict=True))
    out: list[rules.UploadThread | None] = []
    for i, (thread, ids) in enumerate(zip(threads, wanted, strict=True)):
        if ids is None:
            out.append(None)
            continue
        messages = (
            texts.get((i, j)) or dataclasses.replace(m, body_html="")
            for j, m in enumerate(thread.messages)
        )
        out.append(thread._replace(messages=tuple(messages)))
    return out


async def _composed(
    thread: rules.UploadThread | None,
    document_id: str,
    mailbox: str,
    senders: email_thread.SenderRules,
) -> email_thread.Thread | None:
    """`thread`, its HTML bodies read (`_readable`), composed off the event loop as the
    conversation `document_id`, under `senders` and the thread window and message bound in
    force (`compose_messages`); None for a thread past the composer's parts bound, which
    `_readable` answers None for."""
    if thread is None:
        return None
    compose = functools.partial(
        email_thread.compose_messages,
        rules.in_conversation(thread.messages, document_id),
        mailbox,
        senders=senders,
        **_bounds(),
    )
    return await asyncio.to_thread(compose)


# -- for a mailbox ---------------------------------------------------------------------


async def _source(job: Mapping[str, Any], plan: rules.MailOptions) -> KnowledgeSource:
    """The mail source the upload names, as registered now: JobFailed `mail_source_gone`
    when it was removed or replaced since the submit; `SourceBusy` while an administrator
    paused it or its environment tier holds it, the two that stop its worker's turns."""
    with sequential_reads():
        src = await store.get_source(str(job["org"]), str(job["namespace"]), plan.mail_source)
    if src is None or src.source_id != plan.source_id or not is_assigned(src):
        raise JobFailed(rules.SOURCE_GONE, rules.source_gone_text(plan.mail_source))
    if admin_paused(src) or source_tiers.held(src):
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
) -> None:
    """Each thread written as the mail source's copy under its turn lease, as a worker
    original's media write is (`media_sources.under_turn_lease`): `SourceBusy` while a
    worker's turn holds the lease, once the job lost it, and while the source cannot take
    a copy yet, the threads written before it kept."""
    src = await _source(job, plan)
    holder = f"mail:{job['ingestion_id']}"
    async with media_sources.under_turn_lease(src, holder):
        turn = await _turn(src, holder)
        await _write_mailbox(job, plan, turn, _bounded(threads, counts), counts)


async def _write_mailbox(
    job: Mapping[str, Any],
    plan: rules.MailOptions,
    turn: turns.Turn,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
) -> None:
    """The guard asked about the mailbox now, the mailbox's list read and the mailbox named
    in the sync state as uploaded to (`_mark_uploaded`), then each thread the source keeps
    in (`_not_excluded`, `_kept_out`) written unless the job was cancelled meanwhile
    (`_unless_cancelled`), every write inside the mirror's private scope, and each part
    stored audited as the uploader's as soon as it is (`_audit_uploaded`), so a job or a
    thread's write stopped later leaves no stored part without its row. A thread a write
    refuses is named by its refusal (`_refused_as`)."""
    src, mailbox = turn.src, plan.mailbox
    gate = mail_guard.ThreadGate(src, turn.detail, functools.partial(turns.turn_terms, turn))
    if rule := await gate.rule(mailbox):
        raise JobFailed(rules.REFUSED, rules.refused_text(mailbox, rule))
    access: access_list.AccessList | None = None
    if src.access == MIRRORED_ACCESS:
        entries = mail_guard.stored_entries(turn.detail)
        access = await mail_access.list_for(src, turn.home, entries, mailbox) if turn.home else None
        if access is None:
            raise JobFailed(rules.MEMBERS_UNKNOWN, rules.members_unknown_text(mailbox))
        await _mark_uploaded(turn, mailbox, access)
    senders = await gate.senders()
    wanted = await catalog_tags.wanted_for(src)
    threads = await _not_excluded(turn, str(job["source_uri"]), threads, counts)
    now = utc_now()
    readable = await _readable(threads, senders, counts)
    audit_part = functools.partial(_audit_uploaded, job, turn, mailbox)
    async with turns.mirror_scope(src, turn.home):
        for thread, read in zip(threads, readable, strict=True):
            await _unless_cancelled(job)
            document_id = rules.mailbox_document_id(str(job["source_uri"]), thread.key)
            composed = await _composed(read, document_id, mailbox, senders)
            if composed is None:
                counts.refused.append(rules.refusal(thread, "too_large"))
                continue
            if not composed.parts:
                counts.skipped_automated += 1
                continue
            copy = _copy(job, turn, document_id, composed, access, wanted)
            if await _kept_out(turn, copy):
                counts.refused.append(rules.refusal(thread, "retention"))
                continue
            try:
                answer = await worker_mail.write(
                    turn,
                    copy,
                    document_id,
                    composed,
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


async def _not_excluded(
    turn: turns.Turn,
    source_uri: str,
    threads: list[rules.UploadThread],
    counts: rules.Counts,
) -> list[rules.UploadThread]:
    """`threads` less those whose copy the source's exclusion list keeps out, each refused
    (`excluded`), as a put of it is admitted to nothing (`worker_originals.admit`); read
    before any of them is composed or its HTML read."""
    excluded = await turns.excluded_addresses(turn)
    kept = []
    for thread in threads:
        document_id = rules.mailbox_document_id(source_uri, thread.key)
        if assigned_uri(turn.src.source_id, document_id) in excluded:
            counts.refused.append(rules.refusal(thread, "excluded"))
        else:
            kept.append(thread)
    return kept


async def _kept_out(turn: turns.Turn, copy: turns.Copy) -> bool:
    """Whether the source's retention or first-run window keeps `copy` out, by the time
    of its last message, as it keeps out a put (`turns.kept_by_controls`): never on a
    source that takes no retention."""
    src = turn.src
    held = functools.partial(turns.holds_copy, src, copy.home, copy.uri, "")
    return await turns.kept_by_controls(turn, copy.metadata.get(DATE_KEY, ""), copy_held=held)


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
    their lists (`keep_lists`): with the hash of `access`, the list the job writes them
    with, for a mailbox the state did not name, else with '' (not one list) unless it
    records that hash or '' already, which writes nothing. The job holds the source's
    turn lease, so no turn writes the state meanwhile."""
    listed = _list_sha256(access)
    held = _uploaded_lists(turn.detail).get(mailbox)
    if held not in (listed, ""):
        await _record_uploaded(turn.src, {mailbox: listed if held is None else ""})


async def _record_uploaded(src: KnowledgeSource, changes: Mapping[str, str | None]) -> None:
    """The source's sync state with `changes` made to `UPLOADED_MAILBOXES_KEY`: each
    mailbox given the hash of the list every copy uploads wrote for it carries, '' for not
    one list, or no longer named for None; the rest of the state as stored."""
    key = rules.UPLOADED_MAILBOXES_KEY
    async with source_ops.sources_lease(src.org, src.namespace):
        stored = await source_ops._read_state(src)
        named = {**_uploaded_lists(json_object(stored.get("detail", ""))), **changes}
        kept = {m: h for m, h in sorted(named.items()) if h is not None}
        await source_ops._update_state(
            src, stored, {key: kept} if kept else {}, dropped=() if kept else (key,)
        )


def _uploaded_lists(detail: Mapping[str, Any]) -> dict[str, str]:
    """The mailboxes a source's sync state `detail` names as uploaded to, each with the
    hash of the list every copy uploads wrote for it carries ('' for not one list)."""
    named = detail.get(rules.UPLOADED_MAILBOXES_KEY)
    if not isinstance(named, Mapping):
        return {}
    return {str(m): h if isinstance(h, str) else "" for m, h in named.items()}


def _list_sha256(access: access_list.AccessList) -> str:
    """The hash of `access` as a copy stores it (`access_list.to_json`)."""
    return sha256_text(access_list.to_json(access))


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
    """At the end of a mail source's turn, under its lease: the copies mail uploads wrote
    for each mailbox the sync state names as uploaded to (`UPLOADED_MAILBOXES_KEY`) and the
    source reported, given the mailbox's current list (`mail_access.list_for`), each row
    alone written again (`keeps_chunks`), up to `KEEP_PAGE` a mailbox, until
    `mirror_access_sets.MOVE_ROOM_S` before the lease lapses (`lapses_at`, a
    `time.monotonic` time). How many were renewed. The state records the list a mailbox's
    copies were all brought to (`_record_uploaded`), so a mailbox whose list has not moved
    since reads nothing, and one whose read finds no copy left is no longer named. Nothing
    is read for a source no upload wrote to, and a failure is logged by type: a copy not
    renewed is withheld once its list is past the source's bound, and the next turn's end
    renews it."""
    src = turn.src
    if src.access != MIRRORED_ACCESS or not turn.home or not _uploaded_lists(turn.detail):
        return 0
    until = lapses_at - mirror_access_sets.MOVE_ROOM_S
    renewed = 0
    settled: dict[str, str | None] = {}
    with query_tag(KEEP_TAG):
        try:
            stored = await source_ops._read_state(src)  # what this turn's last commit wrote
            detail = json_object(stored.get("detail", ""))
            entries = mail_guard.stored_entries(detail)
            uploaded = _uploaded_lists(detail)
            guard = functools.partial(turns.commit_guard, turn)
            for mailbox in sorted(uploaded.keys() & entries.keys()):
                if time.monotonic() >= until:
                    break
                current = await mail_access.list_for(src, turn.home, entries, mailbox)
                if current is None:
                    continue
                listed = _list_sha256(current)
                if uploaded[mailbox] == listed:
                    continue  # every copy of the mailbox carries it already
                rows = await store.uploaded_threads(
                    src.org,
                    turn.home,
                    src.source_id,
                    sha256_text(mailbox),
                    access_list.to_json(current),
                    KEEP_PAGE,
                )
                if not rows:
                    settled[mailbox] = None
                    continue
                stale = [r for r in rows if r["stale"]]
                done = 0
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
                        done += 1
                renewed += done
                # Every copy off the list was read (a row at it, or fewer than a page) and
                # renewed: all of them carry it now.
                if done == len(stale) and (len(stale) < len(rows) or len(rows) < KEEP_PAGE):
                    settled[mailbox] = listed
            if settled:
                await _record_uploaded(src, settled)
        except Exception as e:  # noqa: BLE001 — a failed renewal must not fail the turn's upkeep
            log.warning("mail uploads: lists not renewed: %s", type(e).__name__)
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
    handle it ties to), the user id their erasure matches (`aliases.account_handle`)."""
    canonical = await aliases.canonical_subject(org, person)
    return await aliases.account_handle(org, canonical) or canonical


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
) -> None:
    """Each thread the uploader takes part in written as their own document, the messages
    they took no part in left out of it, unless the job was cancelled meanwhile
    (`_unless_cancelled`); JobFailed `mail_not_own` when none is theirs."""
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
    readable = await _readable(mine, rules.OWN_SENDERS, counts)
    # The label's set first, once: a row is never stored without its entries.
    await write_labels.record_write(org, target, label, actor=actor)
    with pipeline_actor(actor):
        for thread, read in zip(mine, readable, strict=True):
            await _unless_cancelled(job)
            address = rules.own_address(str(job["source_uri"]), actor, thread.key)
            composed = await _composed(read, address, "", rules.OWN_SENDERS)
            if composed is None:
                counts.refused.append(rules.refusal(thread, "too_large"))
                continue
            if not composed.parts:
                counts.skipped_automated += 1
                continue
            status = await _write_own(job, target, label, stamp, address, composed)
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
    "CANCELLED_TEXT",
    "HTML_READS",
    "KEEP_PAGE",
    "KEEP_ROUTE",
    "KEEP_TAG",
    "OP",
    "keep_lists",
    "own_label",
    "run_mail_job",
]
