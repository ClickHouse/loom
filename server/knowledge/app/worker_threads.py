"""A source worker's issue thread: a put, or a put_batch entry, whose text is one record
under `issue_thread.MEDIA_TYPE`, composed here by the issue composer as a native
tracker's issue is (`issue_thread.compose`) and written as the source's copy with its
turn map: a turn for the body, for each comment and, under a History line, for each
field change. Taken once every live process runs
`issue_thread.ISSUE_THREAD_SHAPE_MIGRATION`: before that a put of a record is refused
503 `rollout_incomplete`, and a put_batch entry of one answers `failed` with
`OVERLOADED`, as an older build refuses the record as invalid input and the worker
would count its document failed.

The record is read and composed only once the exclusion list, the access check and the
source's controls let the document in, and is never stored, only the composed text and
its turn map. The copy is written as a transcript put's is
(`worker_originals.write_discussion`): after the speaker suppression and a person
erasure's keep-out read on the composed text, by `source_worker_turns.write_copy`, a
put_batch entry's pages fetched under the batch's one unfurl deadline. Nothing here
logs a field of the record: a record the format refuses answers `invalid_format` with
the path of its first refused field.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from datetime import datetime
from typing import Final

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerPutInput,
    KnowledgeSourceWorkerPutOutput,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import worker_originals
from server.knowledge.domain import issue_thread
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
from server.knowledge.domain.item_links import WriteCounts
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.source_worker_observations import clean_title
from server.knowledge.domain.thread_records import RecordInvalid
from server.memory.app import labels as write_labels
from server.observability import metrics
from server.observability.budget_shape import note_costlier_budget_shape
from server.settings import settings

Answer = KnowledgeSourceWorkerPutOutput
# The budget shape of a request that writes a thread (OP_SHAPE_BUDGETS_P99_MS).
ISSUE_THREAD_SHAPE: Final = "issue_thread"


async def put(
    turn: turns.Turn,
    input: KnowledgeSourceWorkerPutInput,
    declared: write_labels.Declared,
    now: datetime,
) -> Answer:
    """A put of an issue thread's record written as the source's copy, labelled from
    `declared` as a text put's copy is: `unchanged` for an address the exclusion list
    names, `access_missing`, `unchanged` for one the source's retention or first-run
    window keeps out, then invalid input for a payload that cannot be read or is not the
    text `text_sha256` names, `too_large`, `invalid_format`, then as `write` answers.
    Its answer counts what of the upload its copy does not keep, as a text put's does."""
    checked = turns.checked_upload(input)
    derive_counts: dict[str, WriteCounts] = {}
    with turns.derive_counted(turn, derive_counts):
        answer = await _admitted(turn, input, checked, declared, now)
    return turns.counted_answer(answer, checked, derive_counts)


async def _admitted(
    turn: turns.Turn,
    input: KnowledgeSourceWorkerPutInput,
    checked: turns.Upload,
    declared: write_labels.Declared,
    now: datetime,
) -> Answer:
    """The put admitted as an original's is (`worker_originals.admit`), its record read
    and composed only then, and its copy written under the private scope of a mirror
    (`write`)."""
    admitted = await worker_originals.admit(turn, input, checked, now, fmt="")
    if isinstance(admitted, Answer):
        return admitted
    inflated = turns.upload_text(input)
    if inflated is None:
        return Answer(status="too_large")
    text, _size = inflated
    try:
        thread = await composed(text)
    except RecordInvalid as e:
        return Answer(status="invalid_format", reason=e.location)
    filled = upload_of(checked, thread, input.document_id)
    copy = await worker_originals.copy_of(
        admitted, input, filled, ingested_format=issue_thread.FORMAT
    )
    turn = admitted.turn
    turns.note_stale(turn, copy.access, now)
    async with turns.mirror_scope(turn.src, copy.home):
        return await write(turn, copy, input.document_id, thread, declared, now)


async def composed(text: str) -> issue_thread.Thread:
    """The record `text` holds, composed off the event loop: a thread of thousands of
    comments and changes is many turns. RecordInvalid as `issue_thread.compose`."""
    compose = functools.partial(
        issue_thread.compose, text, events_max=settings.knowledge_issue_events_max
    )
    return await asyncio.to_thread(compose)


def upload_of(checked: turns.Upload, thread: issue_thread.Thread, document_id: str) -> turns.Upload:
    """`checked` with what the upload leaves empty taken from the record: the title (the
    issue's number and title, else `document_id`, as no copy is untitled), when the issue
    was opened and who opened it, so the copy's fields and the catalog's tags read them as
    a native issue's."""
    return checked._replace(
        title=checked.title or clean_title(thread.title) or clean_title(document_id),
        created=checked.created or thread.opened_at.isoformat(),
        author=checked.author or thread.author,
    )


async def write(
    turn: turns.Turn,
    copy: turns.Copy,
    document_id: str,
    thread: issue_thread.Thread,
    declared: write_labels.Declared,
    now: datetime,
    *,
    op: str = turns.WORKER_PUT,
    unfurl_by: Callable[[], float] | None = None,
) -> Answer:
    """The composed `thread` written by `op` as `copy`, the source's copy of
    `document_id`, with its turn map, as `worker_originals.write_discussion` answers, its
    pages fetched under a put batch's deadline (`unfurl_by`). The request is held to the
    op's `issue_thread` budget: the turn map's write is a transcript's work."""
    note_costlier_budget_shape(op, ISSUE_THREAD_SHAPE)
    issue = thread.composed
    metrics.record_issue_events_folded(issue.events_folded)
    copy = copy._replace(metadata={**copy.metadata, ITEM_TYPE_KEY: issue_thread.FORMAT})
    meta = ItemMeta(
        item_id=document_id,
        address=copy.uri,
        item_type=issue_thread.FORMAT,
        item_time=thread.updated_at,
        title=copy.title,
        topic=thread.topic,
    )
    turn_map = issue.turn_map(topic=thread.topic, item_time=thread.updated_at)
    item = DiscussionItem(meta, copy.title, issue.text, turn_map, {})
    status = await worker_originals.write_discussion(
        turn, copy, item, declared, now, op=op, unfurl_by=unfurl_by
    )
    return Answer(status=status, source_uri=copy.uri if status in ("stored", "unchanged") else "")


__all__ = ["ISSUE_THREAD_SHAPE", "composed", "put", "upload_of", "write"]
