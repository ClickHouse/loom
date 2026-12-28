"""A source worker's email thread: a put, or a put_batch entry, whose text is one record
under `email_thread.MEDIA_TYPE`. Once the exclusion list, the access check and the
source's controls let the document in, its mailbox is checked first, as a claim checks
it (`mail_guard.ThreadGate`): a thread from a mailbox the source does not name, or one
the guard does not admit, answers `mailbox_refused` with the rule, and nothing of it is
composed, written or logged. An admitted thread is composed here by the mail composer
(`email_thread.compose`) and written as the source's copies, one a part, each with its
turn map: a turn for each message. Taken once every live process runs
`email_thread.EMAIL_THREAD_SHAPE_MIGRATION`: before that a put of a record is refused 503
`rollout_incomplete`, as an older build refuses the record as invalid input and the
worker would count its document failed.

Part 0 is the copy of the put's document, at its address; part n is at
`email_thread.part_id(document_id, n)`, declares a `continues` link to the part before
it, which its derive writes and its retirement retracts, is by the sender of its own
first message, and keeps the document's id: `stored` lists the thread once, current only
while every part is live, searchable and at the first part's revision. A part names no
person its turn map does not, as a person erasure finds a copy by its turn map alone: a
later part keeps none of the first part's author, and a part holds the mailbox only when
one of its participants does. A record composed into more than `email_thread.MAX_PARTS`
parts answers `too_large` and writes nothing. Part 0 records how many parts there are,
and a retirement reaches every part that count names: a thread sent again in fewer
parts retires the rest before any part is written, and a first part retired as gone,
absent or excluded takes the later ones with it (`source_retirements.copies_whole`).
So no part is written past the count part 0's head holds. The record is never stored,
only the composed text and its turn map, each part written as a transcript put's is
(`worker_originals.write_discussion`): after the speaker suppression and a person
erasure's keep-out read on the composed text, by `source_worker_turns.write_copy`. Each
put's answer is counted in `loom.knowledge.mail_threads` by its status, never a mailbox.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Final

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerPutInput,
    KnowledgeSourceWorkerPutOutput,
)
from server.knowledge.app import document_state, mail_access, mail_guard, worker_originals
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain import email_thread
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.assigned_source import assigned_uri, copy_uri
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
from server.knowledge.domain.email_thread import (
    CONTINUES,
    MAILBOX_KEY,
    PART_KEY,
    PARTS_KEY,
    THREAD_KEY,
)
from server.knowledge.domain.entry_links import ENTRY_LINKS_KEY
from server.knowledge.domain.item_links import WriteCounts
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.source_worker_observations import clean_title
from server.knowledge.domain.sources import TOO_MANY_ENTRIES
from server.knowledge.domain.thread_records import RecordInvalid
from server.memory.app import labels as write_labels
from server.observability import metrics
from server.observability.budget_shape import note_costlier_budget_shape
from server.settings import settings

Answer = KnowledgeSourceWorkerPutOutput
# The budget shape of a request that writes an email thread (OP_SHAPE_BUDGETS_P99_MS).
EMAIL_THREAD_SHAPE: Final = "email_thread"
# A part's write: `worker_originals.write_discussion` under the thread's label, time, op
# and deadline.
_Write = Callable[[turns.Turn, turns.Copy, DiscussionItem], Awaitable[str]]
# The statuses of a thread whose parts are all held as composed.
HELD: Final = frozenset({"stored", "unchanged"})


async def put(
    turn: turns.Turn,
    input: KnowledgeSourceWorkerPutInput,
    declared: write_labels.Declared,
    now: datetime,
) -> Answer:
    """A put of an email thread's record written as the source's copies, labelled from
    `declared` as a text put's copy is: `unchanged` for an address the exclusion list
    names, `access_missing` (`acl_too_large` for a list past the entry cap), `unchanged`
    for one the source's retention or first-run window keeps out, then invalid input for
    a payload that cannot be read or is not the text `text_sha256` names, `too_large`,
    `invalid_format`, `mailbox_refused`, the member check's status (`thread_of`), then as
    `write` answers. Its answer counts what of the upload its copies do not keep, as a
    text put's does."""
    checked = turns.checked_upload(input)
    derive_counts: dict[str, WriteCounts] = {}
    with turns.derive_counted(turn, derive_counts):
        answer = await _admitted(turn, input, checked, declared, now)
    # Past a mirror's private scope, which drops every public metric.
    metrics.record_mail_thread(outcome=answer.status)
    return turns.counted_answer(answer, checked, derive_counts)


async def thread_of(
    gate: mail_guard.ThreadGate, text: str, document_id: str, access: AccessList | None
) -> email_thread.Thread | Answer:
    """The record `text` holds, the thread `document_id`, read and composed off the event
    loop under the source's sender rules once `gate` admits its mailbox and the list
    `access` it carries; else the answer, before anything of it is composed:
    `invalid_format` naming the first field the format refuses, `mailbox_refused` with
    the rule, or the member check's status (`mailbox_members_unknown`, `access_mismatch`),
    then `too_large` for a thread of more than `email_thread.MAX_PARTS` parts, none of
    which is composed. A put with no list was answered `access_missing` as its list was
    read (`source_worker_turns.upload_home`). 503 when the org's verified domains, or the
    live processes the member check waits for, cannot be read
    (`mail_access.inside_domains`, `mail_access.fleet_unread`)."""
    try:
        record = await asyncio.to_thread(email_thread.parse, text)
    except RecordInvalid as e:
        return Answer(status="invalid_format", reason=e.location)
    mailbox = email_thread.mailbox_of(record)
    if rule := await gate.rule(mailbox):
        return Answer(status="mailbox_refused", reason=rule)
    if status := await gate.access_status(mailbox, access):
        return Answer(status=status)
    thread = await _composed(record, document_id, await gate.senders())
    return Answer(status="too_large") if thread is None else thread


async def past_cap(turn: turns.Turn, reason: str) -> bool:
    """Whether a thread of `turn` whose list was refused for `reason` is answered
    `acl_too_large`: its list is past the deployment's entry cap, never truncated, the
    turn's claim listed `mail_access.MEMBERS_FEATURE` (`mail_access.members_declared`),
    so its worker knows the status, and every live process runs the member check
    (`mail_access.mail_terms_open`). Otherwise it stays `access_missing`, which every
    worker counts."""
    return (
        reason == TOO_MANY_ENTRIES
        and mail_access.members_declared(turn.detail, turn.holder)
        and await mail_access.mail_terms_open()
    )


async def list_past_cap(turn: turns.Turn, answer: Answer) -> Answer:
    """A thread's answer before its record is read: `acl_too_large` for a list past the
    deployment's entry cap (`past_cap`); any other answer as it is."""
    if answer.status == "access_missing" and await past_cap(turn, answer.reason):
        return Answer(status=mail_access.TOO_LARGE)
    return answer


async def _admitted(
    turn: turns.Turn,
    input: KnowledgeSourceWorkerPutInput,
    checked: turns.Upload,
    declared: write_labels.Declared,
    now: datetime,
) -> Answer:
    """The put admitted as an original's is (`worker_originals.admit`), its record read,
    its mailbox decided and the thread composed only then, and every part written under
    the private scope of a mirror (`write`)."""
    admitted = await worker_originals.admit(turn, input, checked, now, fmt="")
    if isinstance(admitted, Answer):
        return await list_past_cap(turn, admitted)
    inflated = turns.upload_text(input)
    if inflated is None:
        return Answer(status="too_large")
    turn = admitted.turn
    gate = mail_guard.ThreadGate(
        turn.src,
        turn.detail,
        functools.partial(turns.turn_terms, turn),
        members=mail_access.members_declared(turn.detail, turn.holder),
    )
    thread = await thread_of(gate, inflated[0], input.document_id, admitted.access)
    if isinstance(thread, Answer):
        return thread
    filled = upload_of(checked, thread)
    copy = await worker_originals.copy_of(
        admitted, input, filled, ingested_format=email_thread.FORMAT
    )
    turns.note_stale(turn, copy.access, now)
    async with turns.mirror_scope(turn.src, copy.home):
        return await write(turn, copy, input.document_id, thread, declared, now)


async def _composed(
    record: email_thread.EmailThreadRecord,
    document_id: str,
    senders: email_thread.SenderRules,
) -> email_thread.Thread | None:
    """`record`, the thread `document_id`, composed off the event loop under the source's
    sender rules (`senders`) and the thread window and message bound in force: a thread of
    thousands of messages is many turns. None for one of more than
    `email_thread.MAX_PARTS` parts (`email_thread.compose`)."""
    compose = functools.partial(
        email_thread.compose,
        record,
        document_id,
        window_days=settings.knowledge_mail_thread_window_days,
        per_thread_max=settings.knowledge_mail_messages_per_thread_max,
        senders=senders,
    )
    return await asyncio.to_thread(compose)


def upload_of(checked: turns.Upload, thread: email_thread.Thread) -> turns.Upload:
    """`checked` with what the upload leaves empty taken from the thread: the title (its
    subject, which the composer never leaves empty), when its first message was sent and
    who sent it, so the first part's fields and the catalog's tags read them as any
    thread's."""
    if not thread.parts:
        return checked
    first = thread.parts[0].record
    sender = first.messages[0].sender
    return checked._replace(
        title=checked.title or clean_title(first.subject),
        created=checked.created or first.messages[0].sent_at.isoformat(),
        author=checked.author or sender.name,
    )


async def write(
    turn: turns.Turn,
    copy: turns.Copy,
    document_id: str,
    thread: email_thread.Thread,
    declared: write_labels.Declared,
    now: datetime,
    *,
    op: str = turns.WORKER_PUT,
    unfurl_by: Callable[[], float] | None = None,
    on_stored: Callable[[str], Awaitable[None]] | None = None,
) -> Answer:
    """The composed `thread` written by `op` as the copies of `document_id`, part 0 as
    `copy`, in order, their pages fetched under a put batch's deadline (`unfurl_by`), and
    the request held to the op's `email_thread` budget. The parts an earlier write of it
    held past its new last are retired first. Part 0 then records the new count, its row
    written even when its text is the same, so a write cut after it leaves no part the
    count does not reach; a part 0 a person erasure's keep-out holds records none, and no
    part past the count its head holds is written. The write stops at the first part that
    is neither stored nor unchanged and answers its status: the parts before it stay, and
    `stored` lists the thread not current, so the worker sends it again. Else the answer
    is `stored` when any part was written and `unchanged` when none was; a thread every
    message of which is automated mail writes nothing, retires every part held, and
    answers `unchanged`. `on_stored` is awaited with a part's address as soon as that part
    is stored, so a write stopped at a later part, by a status or a raise, has reported
    every part it stored."""
    note_costlier_budget_shape(op, EMAIL_THREAD_SHAPE)
    src = turn.src
    count = len(thread.parts)
    held = await _parts_held(src.org, copy.home, copy.uri)
    if count < held:
        gone = range(count, held)
        await turns.retire_uris(
            turn, [copy_uri(src, email_thread.part_id(document_id, n)) for n in gone]
        )
    if not count:
        return Answer(status="unchanged")
    discussion: _Write = functools.partial(
        worker_originals.write_discussion, declared=declared, now=now, op=op, unfurl_by=unfurl_by
    )
    if on_stored is not None:
        discussion = _reporting(discussion, on_stored)
    first = await _write_part(turn, copy, document_id, thread, 0, discussion, stale=held != count)
    if first not in HELD:
        return Answer(status=first)
    last = count
    if first == "unchanged" and count > held:
        # A part 0 a keep-out holds stays retired with the count it had, and no retirement
        # reaches a part past that count: none is written. A concurrent put of the
        # document may have recorded more parts than this thread has.
        last = min(count, await _parts_held(src.org, copy.home, copy.uri))
    written = first == "stored"
    for n in range(1, last):
        status = await _write_part(turn, copy, document_id, thread, n, discussion)
        if status not in HELD:
            return Answer(status=status)
        written = written or status == "stored"
    return Answer(status="stored" if written else "unchanged", source_uri=copy.uri)


def _reporting(discussion: _Write, on_stored: Callable[[str], Awaitable[None]]) -> _Write:
    """`discussion`, awaiting `on_stored` with the address of each part it stores."""

    async def write_part(turn: turns.Turn, copy: turns.Copy, item: DiscussionItem) -> str:
        status = await discussion(turn, copy, item)
        if status == "stored":
            await on_stored(copy.uri)
        return status

    return write_part


async def _parts_held(org: str, home: str, uri: str) -> int:
    """How many parts the first part at `uri` says its thread was written as, live or
    deleted: a build that writes no thread retires a first part alone, and its later
    parts are still the thread's. 0 for none."""
    head = (await document_state.head_facts(org, home, [uri])).get(uri)
    return 0 if head is None else email_thread.parts_of(head.metadata)


async def _write_part(
    turn: turns.Turn,
    copy: turns.Copy,
    document_id: str,
    thread: email_thread.Thread,
    n: int,
    discussion: _Write,
    *,
    stale: bool = False,
) -> str:
    """Part `n` of `thread` written as its copy, with its turn map, as `discussion`
    (`worker_originals.write_discussion` under the thread's write) answers: a later part
    by the sender of its own first message (`email_thread.later_part_fields`), and the
    mailbox on a part only when a participant of it holds that address. `stale`: part 0's
    head holds another count of parts, so its row is written even at the same text,
    revision and list (`Copy.row_stale`)."""
    src = turn.src
    part = thread.parts[n]
    composed = part.composed
    own_id = email_thread.part_id(document_id, n)
    uri = copy.uri if n == 0 else copy_uri(src, own_id)
    title, metadata, tags = copy.title, dict(copy.metadata), copy.tags
    if n == 0:
        metadata[PARTS_KEY] = len(thread.parts)
        # The thread's messages the sender rules left out, counted once, on its first part.
        metadata["external_left_out"] = thread.external_left_out
        metadata["excluded_left_out"] = thread.excluded_left_out
    else:
        metadata, tags = email_thread.later_part_fields(part, metadata, tags)
        # A later part declares only the part it continues; the upload's own links stay
        # with the first.
        before = assigned_uri(src.source_id, email_thread.part_id(document_id, n - 1))
        metadata[ENTRY_LINKS_KEY] = [{"relation": CONTINUES, "target": before, "attributes": {}}]
        title = clean_title(f"{copy.title} (part {n + 1})")
    metadata |= {
        ITEM_TYPE_KEY: email_thread.FORMAT,
        THREAD_KEY: part.record.thread_key,
        PART_KEY: n,
        "automated_left_out": composed.automated_left_out,
        "stripped_quotes": composed.stripped_quotes,
        "encrypted_messages": composed.encrypted_n,
        "omitted_bodies": composed.omitted_n,
    }
    if part.names(thread.mailbox):
        # Only on a part that names its owner: a person erasure finds a copy by its turn
        # map alone, and takes the mailbox with the owner when it turns out to be theirs.
        # A thread received only by Bcc or through an alias holds it on no part.
        metadata[MAILBOX_KEY] = thread.mailbox
    meta = ItemMeta(
        item_id=own_id,
        address=uri,
        item_type=email_thread.FORMAT,
        item_time=composed.item_time,
        title=title,
        topic=part.record.subject,
    )
    item = DiscussionItem(meta, title, composed.text, composed.turn_map(), {})
    part_copy = copy._replace(uri=uri, title=title, tags=tags, metadata=metadata, row_stale=stale)
    return await discussion(turn, part_copy, item)


__all__ = [
    "EMAIL_THREAD_SHAPE",
    "HELD",
    "list_past_cap",
    "past_cap",
    "put",
    "thread_of",
    "upload_of",
    "write",
]
