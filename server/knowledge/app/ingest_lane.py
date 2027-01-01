"""knowledge.source.worker.put_batch: up to 500 documents of a claimed source's turn
uploaded in one call, each decided as `knowledge.source.worker.put` decides one and
written through one bulk write (`writes.store_source_batch`). Where a put rewrites a
copy's row alone, for a new revision or partition of the same text or a list due a
refresh, and answers `unchanged`, the batch writes the copy whole and answers `stored`:
a row write per entry is the per-entry cost a batch exists to remove.

The entries are taken in order and the call stops at the first one that fails: that
entry answers `failed` with the code a put of it alone would be refused with, every
later entry answers `not_attempted`, and nothing of those is written. A turn whose claim
listed `batch_past_refusals` (`turns.past_refusals`) goes on past an entry that its
plan, the screen, its address check, its label or a thread's own write refuses for its
own document (`ALONE_CODES`, no wait): the entry answers its failure, as its put would
be refused, nothing of it is written, it takes none of the source's room, and every
other entry is planned, screened, labelled and written once, as in a call that held no
such entry, but for the text bound below: a text the plan read before it refused its
entry still counts toward it. A refusal of the bulk write's own checks still ends the
call. An entry is written whole or not at all, but for an email thread, whose parts are
written in turn: one that stops at a part answers that part's status and keeps the parts
before it, one the unfurl deadline defers at a later part answers `not_attempted` and
keeps the parts already written, and `stored` lists the thread not current, so the
worker sends it again. Up to its first thread, the batch is read and decided before
anything is written: one keyed read of the copies at the entries' addresses and at the
listed ids moved documents name (`store.documents_at`), the exclusion list, the source's
controls and the card's tags once, each entry planned (its access list, a text's payload
inflated before its fields are checked and a document type's bytes decoded after them,
the source's retention and first-run window, a document type extracted once its address
admits it and the source's copy cap does, or may once the keep-out read retires a copy),
one read of the person erasures' keep-out entries, one screen of every text to write,
then the address another writer holds, the source's copy cap, the unchanged rule and
each entry's label, as put decides them. The texts the call inflates or extracts, those
of entries answered without a write included, hold at most `BATCH_TEXT_BYTES_MAX` bytes,
however far their payloads inflate: the entry past it answers `failed` with
`BATCH_SPLIT`. A source with an unfurl option then quotes the pages each entry's links
point to after its text, under one deadline for the batch, less each page the keep-out
entries it read hold, and screens the entries that quote one again. The entries left are
written by one chunks insert and one documents commit; a whole-call failure of that
write (the turn's guard, a store, the provider) writes none of them, and its first entry
answers `failed`.

A copy a person erasure's keep-out holds is retired as the keep-out entries are read,
before any entry is decided, as a put retires it before its screen. It stays retired
when an earlier entry then ends the batch: that entry answers `not_attempted`, and
`unchanged` when it is sent again.

An issue thread's record (`worker_threads`) is composed as it is planned, once the
exclusion list and the source's controls let it in, and written alone, in its place,
once the entries before it are, as its put writes it: the bulk write stores no turn map.
So is an email thread's (`worker_mail`), once the source's guard admits its mailbox,
decided once a mailbox for the call; one it does not admit answers `mailbox_refused`.
Each run of entries between two threads is then decided and written as one, with its own
keep-out read and screen. A thread's copy that holds its composed text at a new revision
or list has its row alone written and answers `unchanged`, as its put does. The batch's
one unfurl deadline holds the threads' fetches too, taken at the call's first fetch: a
thread whose timeout does not fit before it answers not_attempted with every later entry.

A document type the deployment's extractor converts (a PDF, an office file) is sent as
base64 of its bytes. A copy that holds the same bytes (`source_bytes_sha256`), revision,
partition, list and title, as the screen masks it, answers `unchanged` without an
extraction, so a batch sent again costs the extractor nothing.

A claim that does not hold before any entry is answered refuses the call (409
CLAIM_LOST); after that it is the status of the entry it stopped. The transport keeps
the answer under the worker's idempotency key, so a batch sent again with its key
answers what the first call answered and writes nothing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import functools
import hashlib
import logging
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any, Final

from server.auth import machines
from server.core import audit_label, document_formats
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    ClaimLostError,
    LoomServerError,
    ModelCallDeferred,
    ModelCallRefused,
    SecretRefusedError,
    ValidationError,
    classified,
    coded_statuses,
    error_class,
)
from server.embedding import EmbedderInputTooLarge
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, _KnowledgeBulkEntry
from server.knowledge.api.models_source_worker import (
    BATCH_TEXT_BYTES_MAX,
    KnowledgeSourceWorkerBatchEntry,
    KnowledgeSourceWorkerBatchResult,
    KnowledgeSourceWorkerPutBatchInput,
    KnowledgeSourceWorkerPutBatchOutput,
)
from server.knowledge.app import (
    catalog_tags,
    extractors,
    mail_access,
    mail_guard,
    screening,
    source_push_turns,
    suppression,
    worker_mail,
    worker_threads,
    writes,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.app.mcp_worker_read import MAX_LIVE_TEXT_BYTES
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import (
    access_list,
    card_tags,
    convert,
    email_thread,
    failures,
    hidden_text,
    issue_thread,
)
from server.knowledge.domain import source_worker_observations as observations
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri, copy_uri
from server.knowledge.domain.document_gate import DocumentAdmission, HeldDocument
from server.knowledge.domain.item_links import WriteCounts
from server.knowledge.domain.source_fields import BYTES_KEY, PARTITION_KEY
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, AccessRefused
from server.knowledge.domain.thread_records import RecordInvalid
from server.knowledge.domain.unfurl import Sections, UnfurlConfig
from server.knowledge.store import sources as store
from server.memory.app import labels as write_labels
from server.memory.app.provenance import writer_actor
from server.memory.domain.labels import LabelSet
from server.observability import audit, metrics
from server.observability.budget_shape import note_costlier_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

Result = KnowledgeSourceWorkerBatchResult
# The wait an entry that stopped on an extractor, a provider or a store that cannot answer
# now asks for, when the failure names none.
DEPENDENCY_RETRY_S = 30  # not a setting: the put_batch op's wire contract
# The class of an entry such a dependency stopped (`failures.dependency_of`), whatever its
# code reads alone: the entry sent again after the wait can be stored.
DEPENDENCY_CLASS = ("dependency", True)
# The migration every live process runs before a thread's record of each media type is
# taken.
_SHAPE_GATES: Final = {
    issue_thread.MEDIA_TYPE: issue_thread.ISSUE_THREAD_SHAPE_MIGRATION,
    email_thread.MEDIA_TYPE: email_thread.EMAIL_THREAD_SHAPE_MIGRATION,
}
# The entry statuses `loom.knowledge.mail_threads` counts none of, as no put answers them:
# an entry not attempted, and one that failed, the rollout gate's refusal among them, on
# an error a put raises.
_UNCOUNTED: Final = frozenset({"not_attempted", "failed"})
# The codes of a failure that names an entry's own document, which a turn whose claim
# listed `batch_past_refusals` answers past: the worker counts each such entry failed
# and goes on (its `_ONE_PUT`).
ALONE_CODES: Final = frozenset({"VALIDATION_FAILED", "SOURCE_ADDRESS_TAKEN", "CHECKS_REQUIRED"})


class Answered(Exception):
    """An entry answered with no write of its text: its result."""

    def __init__(self, status: str, *, reason: str = "", source_uri: str = "") -> None:
        super().__init__(status)
        self.result = Result(status=status, reason=reason, source_uri=source_uri)


class _Split(Exception):
    """The entry whose text takes the call past `BATCH_TEXT_BYTES_MAX`: it and every
    entry after it go again in smaller batches."""


@dataclass(frozen=True)
class Planned:
    """One entry decoded and checked, before any write: its place in the call, its copy's
    address in the turn's home and the document's in the namespace, its text, its checked
    fields, the list its copy stores (None for a namespace source's), an extraction's
    hidden passages, the tags and metadata its copy stores, the label declaration it is
    labelled from, and an issue or email thread's record composed (None for any other
    entry)."""

    place: int
    uri: str
    address: str
    text: str
    upload: turns.Upload
    revision: str
    permissions: access_list.AccessList | None
    hidden: hidden_text.HiddenMarks | None
    tags: list[str]
    metadata: dict[str, Any]
    declared: write_labels.Declared
    thread: issue_thread.Thread | email_thread.Thread | None = None


class _Lane:
    """One put_batch call: its turn, the copies held at its addresses, what it reads
    once, its results by entry and where it stopped."""

    def __init__(
        self,
        turn: turns.Turn,
        entries: Sequence[KnowledgeSourceWorkerBatchEntry],
        private: contextlib.AsyncExitStack,
        *,
        derived: bool,
    ):
        self.turn = turn
        self.entries = entries
        # Whether the source's card says its documents are produced from Loom reads.
        self.derived = derived
        # Whether the turn's claim listed `batch_past_refusals`: the call goes on past an
        # entry refused for its own document (`answered_alone`).
        self.answers_past_refusals = turns.past_refusals(turn)
        self.uris = [copy_uri(turn.src, e.document_id) for e in entries]
        # The copies read at once: at the entries' addresses, and at the listed id each
        # moved document names (`moved_from`), whose copy holds it for the first-run window.
        self._read = [
            *self.uris,
            *(copy_uri(turn.src, e.moved_from) for e in entries if e.moved_from),
        ]
        self.home = ""  # where the copies live, once `enter` took it
        # The source's room there before any entry is decided: a document type is
        # extracted once its address admits it and this room does (`turns.CopyRoom.fits`),
        # or may once the keep-out read retires a copy (`may_free_room`).
        self.room = turns.CopyRoom.of(turn, self.home)
        # Whether the keep-out read may leave the source more room (`may_free_room`), read
        # once a home.
        self._may_free: bool | None = None
        # Whether an entry set the mirror latch, or made the mirror, for the call: the
        # latch is checked once per call, before its first write to the mirror.
        self.latched = False
        self.results: list[Result | None] = [None] * len(entries)
        self.stop = len(entries)  # the entry that ended the batch; their count for none
        self.deferred_at: int | None = None  # the first entry left for the worker to resend
        self.now = utc_now()
        self.held: dict[str, dict[str, Any]] = {}
        # Each access list kept from readers, by its entry and reason.
        self.withheld: list[tuple[int, str]] = []
        self.admitted: list[str] = []  # the documents answered as their puts admit them
        self.held_back: list[HeldDocument] = []  # the one a required suite held
        # Each checked entry's declared links and facet values its copy does not keep, and
        # the counts of each copy the write derived, by its address.
        self.invalid: dict[int, tuple[int, int]] = {}
        self.derive_counts: dict[str, WriteCounts] = {}
        # Bytes of the texts the call inflated or extracted, an entry's answered without
        # a write included: reading one costs the call the same whether or not it is
        # written, and a gzip payload inflates far past its size.
        self.text_bytes = 0
        self._unfurl_by: float | None = None
        self._excluded: frozenset[str] | None = None
        self._wanted: card_tags.Wanted | None = None
        self._mail: mail_guard.ThreadGate | None = None
        self._private = private

    async def enter(self, turn: turns.Turn) -> None:
        """Take `turn`'s home as where the call's copies live: a mirror's work is private
        from here to the end of the call (`turns.mirror_scope`), and the copies at the
        entries' addresses, and at the listed ids moved documents name, are read there
        once."""
        self.turn, self.home = turn, turn.home
        self.room, self._may_free = turns.CopyRoom.of(turn, turn.home), None
        await self._private.enter_async_context(turns.mirror_scope(turn.src, turn.home))
        with sequential_reads():  # a replica behind a person's write would say free
            self.held = await store.documents_at(turn.src.org, turn.home, self._read)

    async def holds(self, i: int) -> bool:
        """Whether the source holds entry `i`'s document: a copy at its address, or the
        source's own copy at the listed id a moved document names (`moved_from`), which
        the commit retires once the moved one is stored. Read from the batch's held
        copies, with no statement; async as `turns.kept_by_controls` awaits it."""
        if self.uris[i] in self.held:
            return True
        moved_from = self.entries[i].moved_from
        listed = self.held.get(copy_uri(self.turn.src, moved_from)) if moved_from else None
        return listed is not None and listed["actor"] == SYNC_WORKER_ACTOR

    async def may_free_room(self) -> bool:
        """Whether a person erasure erased whole the document of a copy held at one of the
        call's addresses: the keep-out read may retire that copy before `_decided` counts
        the source's room, so a new copy past the cap now may fit then. One read of those
        entries (`suppression.erased_whole`); an unreadable one answers True, and the
        keep-out read after the plan, if any entry is planned, ends the turn on it."""
        if self._may_free is None:
            src = self.turn.src
            addresses = [
                assigned_uri(src.source_id, e.document_id)
                for e, uri in zip(self.entries, self.uris, strict=True)
                if uri in self.held
            ]
            try:
                self._may_free = bool(addresses) and bool(
                    (await suppression.erased_whole(src.org, src.namespace, addresses)).entries
                )
            except suppression.SuppressionUnreadable:
                self._may_free = True
        return self._may_free

    def mail(self) -> mail_guard.ThreadGate:
        """The guard of the call's email threads, which reads the source's card once and
        each mailbox's facts once for the call."""
        if self._mail is None:
            turn = self.turn
            terms = functools.partial(turns.turn_terms, turn)
            members = mail_access.members_declared(turn.detail, turn.holder)
            self._mail = mail_guard.ThreadGate(turn.src, turn.detail, terms, members=members)
        return self._mail

    def withheld_counts(self) -> Counter[str]:
        """The access lists kept from readers, by reason, of the entries up to the one
        that ended the batch: an entry after it is not answered, and is counted when it
        is sent again."""
        return Counter(reason for i, reason in self.withheld if i <= self.stop)

    def fail(self, i: int, failure: BaseException) -> None:
        """End the batch at entry `i` with `failure`'s status. ClaimLostError and
        ModelCallDeferred refuse the call instead while no entry before `i` is answered:
        CLAIM_LOST, or a wait the worker answers by sending the call again with its key.
        An entry after `i` already answered is answered `not_attempted`, so it does not
        turn the refusal into an answer the replay cache keeps."""
        if isinstance(failure, ClaimLostError | ModelCallDeferred) and not any(
            r is not None for r in self.results[:i]
        ):
            raise failure
        self.results[i], self.stop = _failed(failure), i

    def answered_alone(self, i: int, failure: BaseException) -> bool:
        """Whether the batch goes on past entry `i`, which `failure` refused for its own
        document (`ALONE_CODES`, with no wait) in a turn whose claim listed
        `batch_past_refusals`: the entry then answers that failure, as a put of it alone
        is refused, and nothing of it is written. False for any other failure, and in any
        other turn, where `fail` ends the batch at the entry."""
        if not self.answers_past_refusals or not isinstance(failure, LoomServerError):
            return False
        result = _failed(failure)
        if result.error_code not in ALONE_CODES or result.retry_after_s:
            return False
        self.results[i] = result
        return True

    def count_text(self, size: int) -> None:
        """Count `size` bytes of text the call read: _Split past `BATCH_TEXT_BYTES_MAX`,
        never at the first text, which the live text bound keeps under it."""
        self.text_bytes += size
        if self.text_bytes > BATCH_TEXT_BYTES_MAX:
            raise _Split

    def defer(self, i: int) -> None:
        """End the batch before entry `i`: it and every entry after it answer
        not_attempted, and the worker sends them again."""
        self.stop = min(self.stop, i - 1)
        self.deferred_at = i

    def unfurl_deadline(self) -> float:
        """The `monotonic()` time every unfurl of the call starts its fetches by, one
        `BATCH_UNFURL_S` from its first fetch: an entry with nothing to fetch starts none,
        so the call's first entry to fetch is never deferred, and a batch sent again always
        moves on."""
        if self._unfurl_by is None:
            self._unfurl_by = monotonic() + unfurl_app.BATCH_UNFURL_S
        return self._unfurl_by

    async def excluded(self, address: str) -> bool:
        if self._excluded is None:
            self._excluded = await turns.excluded_addresses(self.turn)
        return address in self._excluded

    async def wanted(self) -> card_tags.Wanted:
        if self._wanted is None:
            self._wanted = await catalog_tags.wanted_for(self.turn.src)
        return self._wanted

    def output(self) -> KnowledgeSourceWorkerPutBatchOutput:
        """One result an entry. An entry answered once its upload was checked counts what
        of it its copy does not keep and its copy's derive did not store
        (`turns.upload_counts`) when its result is one of `turns.COUNTED_ANSWERS`, and one
        answered before (such as `access_missing`) counts none."""
        results = []
        for i, r in enumerate(self.results):
            if r is None or i > self.stop:
                r = Result(status="not_attempted")
            elif r.status in turns.COUNTED_ANSWERS and i in self.invalid:
                counts = self.derive_counts.get(r.source_uri)
                r = r.model_copy(update=turns.upload_counts(*self.invalid[i], counts))
            results.append(r)
        return KnowledgeSourceWorkerPutBatchOutput(results=results)


async def handle_knowledge_source_worker_put_batch(
    input: KnowledgeSourceWorkerPutBatchInput,
) -> KnowledgeSourceWorkerPutBatchOutput:
    turn = await turns.current(
        input.org, input.namespace, domain.normalize_name(input.name), input.claim
    )
    # The card's flag decides only for an entry that declares nothing.
    derived = not all(map(write_labels.declares, input.entries)) and (
        await source_push_turns.source_derived(turn.src, turn.config)
    )
    src = turn.src
    async with contextlib.AsyncExitStack() as private:
        lane = _Lane(turn, input.entries, private, derived=derived)
        # A mirrored source with no mirror has none made until an entry's list is
        # accepted (`_plan`).
        if turn.home:
            await lane.enter(turn)
        await _put_batch(lane)
    # Counted outside the write's private scope, which drops every public metric, with
    # no source or address.
    for reason, n in lane.withheld_counts().items():
        metrics.record_access_withheld(reason, n)
    answer = lane.output()
    for entry, result in zip(input.entries, answer.results, strict=True):
        if entry.mime_type == email_thread.MEDIA_TYPE and result.status not in _UNCOUNTED:
            metrics.record_mail_thread(outcome=result.status)
    statuses = Counter(r.status for r in answer.results)
    failed = [i for i, r in enumerate(answer.results) if r.status == "failed"]
    log.info(
        "knowledge.source.worker.put_batch: source=%s entries=%d stored=%d unchanged=%d "
        "failed_at=%s deferred_at=%s",
        src.source_id,
        len(input.entries),
        statuses["stored"],
        statuses["unchanged"],
        failed[0] if failed else "-",
        lane.deferred_at if lane.deferred_at is not None else "-",
    )
    return answer


async def _put_batch(lane: _Lane) -> None:
    planned: list[Planned] = []
    for i, entry in enumerate(lane.entries):
        if lane.stop < i:  # a write ended the batch before this entry
            break
        try:
            p = await _plan(lane, i, entry)
        except Answered as a:
            lane.results[i] = a.result
            continue
        except _Split:
            lane.results[i], lane.stop = _split(), i
            break
        except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
            # A text the plan read before it refused the entry still counts toward the
            # call's text bound, so a later entry can answer BATCH_SPLIT where a resend
            # without it would store it.
            if lane.answered_alone(i, failure):
                continue
            lane.fail(i, failure)
            break
        if p.thread is None:
            planned.append(p)
            continue
        # A thread's copy is written alone, in its place, after the entries before
        # it: the bulk write stores no turn map.
        if planned:
            await _write_planned(lane, planned)
            planned = []
        if lane.stop >= i:
            await _write_thread(lane, p)
    if planned:
        await _write_planned(lane, planned)
    # An entry answered before the batch stopped at an earlier one answers not_attempted,
    # so the record keeps its entry.
    answered = set(lane.uris[: lane.stop + 1])
    await turns.record_batch(lane.turn, [u for u in lane.admitted if u in answered], lane.held_back)


async def _write_planned(lane: _Lane, planned: list[Planned]) -> None:
    """The planned entries less those the keep-out entries read for them hold, which answer
    unchanged, decided, unfurled and written. A keep-out list that cannot be read ends the
    batch at its first planned entry."""
    try:
        kept_out, erased = await turns.kept_out_among(
            lane.turn, [(p.address, p.uri, p.upload.title, p.text) for p in planned]
        )
    except Exception as failure:  # noqa: BLE001 — an unreadable keep-out list ends the batch at its first planned entry
        lane.fail(planned[0].place, failure)
        return
    for p in planned:
        if p.uri in kept_out:
            lane.results[p.place] = Result(status="unchanged", source_uri=p.uri)
            lane.admitted.append(p.uri)
    planned = [p for p in planned if p.uri not in kept_out]
    if not planned:
        return
    to_write = await _decided(lane, await _screened(lane, planned))
    if to_write:
        to_write = await _unfurled(lane, to_write, erased)
    if to_write:
        await _write(lane, to_write)


async def _write_thread(lane: _Lane, p: Planned) -> None:
    """Entry `p`, an issue or email thread's record, written alone as a put writes one
    (`worker_threads.write`, `worker_mail.write`) but labelled, counted and audited under
    this op, its copies' derives counted with the batch's and their pages fetched under
    the batch's deadline (`_Lane.unfurl_deadline`): past it the batch ends before the
    entry, and a failure ends it at the entry."""
    assert p.thread is not None  # the planned entries `_put_batch` writes alone
    copy = turns.Copy(
        uri=p.uri,
        home=lane.home,
        title=p.upload.title,
        text="",
        revision=p.revision,
        tags=p.tags,
        metadata=p.metadata,
        access=p.permissions,
    )
    document_id = lane.entries[p.place].document_id
    turn, op, by = lane.turn, turns.WORKER_PUT_BATCH, lane.unfurl_deadline
    try:
        with turns.derive_counted(turn, lane.derive_counts):
            if isinstance(p.thread, email_thread.Thread):
                answer = await worker_mail.write(
                    turn, copy, document_id, p.thread, p.declared, lane.now, op=op, unfurl_by=by
                )
            else:
                answer = await worker_threads.write(
                    turn, copy, document_id, p.thread, p.declared, lane.now, op=op, unfurl_by=by
                )
    except unfurl_app.UnfurlDeferred:
        lane.defer(p.place)
        return
    except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
        if not lane.answered_alone(p.place, failure):
            lane.fail(p.place, failure)
        return
    lane.results[p.place] = Result(
        status=answer.status, reason=answer.reason, source_uri=answer.source_uri
    )


async def _plan(lane: _Lane, i: int, entry: KnowledgeSourceWorkerBatchEntry) -> Planned:
    """Entry `i` decoded and checked, writing nothing: Answered for an entry answered
    without a write (`invalid_format` for an issue or email thread's record the format
    refuses, which is composed here, and `mailbox_refused` for an email thread from a
    mailbox the source's guard does not admit; 503 `rollout_incomplete` before every live
    process composes one), ValidationError for invalid input (no field echoed) and for
    any entry but the access probe of a turn bound to a revision (`revision_turn`), a
    derived source's entry that declares nothing refused (DerivationRequiredError)
    before anything of it is read, and _Split once its text, inflated or extracted,
    takes the call past its text bound. A text is inflated before the fields are
    checked, as a put inflates it, so one past the live bound is `too_large` whatever
    its fields. A document type is extracted once its address admits it and the
    source's copy cap does (`CopyRoom.fits`), or may once the keep-out read retires a
    copy of the call (`_Lane.may_free_room`). Otherwise another writer's document at the
    address ends the batch (SOURCE_ADDRESS_TAKEN) and a new copy past the cap is
    `over_cap`, both answered before its extraction, as a put of the original answers
    them. The first list a mirrored source with no mirror accepts makes the mirror, as a
    put of it does, and the call's copies live there."""
    turns.refuse_revision_put(lane.turn, entry.document_id)
    await _shape_gate(entry)
    uri, src = lane.uris[i], lane.turn.src
    declared = write_labels.source_entry_declaration(entry, derived=lane.derived)
    try:
        turn, permissions, _home = await turns.upload_home(
            lane.turn, entry, lane.now, latched=lane.latched
        )
    except AccessRefused as e:
        lane.withheld.append((i, e.reason))
        if entry.mime_type == email_thread.MEDIA_TYPE and await worker_mail.past_cap(
            lane.turn, e.reason
        ):
            raise Answered(mail_access.TOO_LARGE) from None
        raise Answered("access_missing", reason=e.reason) from None
    lane.latched = lane.latched or permissions is not None
    if turn.home != lane.home:
        await lane.enter(turn)
    textual = entry.mime_type in observations.MIME_TYPES
    if textual:
        # Inflated before the fields are checked, as a put inflates its text first.
        text = _inflated(lane, entry)
    upload = turns.checked_upload(entry)
    lane.invalid[i] = (upload.links_invalid, upload.facets_invalid)
    address = assigned_uri(src.source_id, entry.document_id)
    hidden: hidden_text.HiddenMarks | None = None
    thread: issue_thread.Thread | email_thread.Thread | None = None
    if not textual:
        data = _bytes_of(entry)
    if turns.list_past_bound(turn, permissions, lane.now):
        lane.withheld.append((i, "acl_stale"))
    # No status of its own: the exclusion list names a document by its address in the
    # namespace, and a worker that does not know one fails its turn on it.
    if await lane.excluded(address):
        lane.admitted.append(uri)
        raise Answered("unchanged", source_uri=uri)
    # As a put answers it: a copy past retention is left to the governance pass.
    if await turns.kept_by_controls(turn, upload.date, copy_held=functools.partial(lane.holds, i)):
        lane.admitted.append(uri)
        raise Answered("unchanged", source_uri=uri)
    if textual:
        fmt = observations.MIME_TYPES[entry.mime_type]
        # Composed, and a mailbox decided, only once the entry is let in.
        thread, upload = await _shaped(lane, entry, text, upload, permissions)
    else:
        held = lane.held.get(uri)
        if await _holds_bytes(lane, held, entry, upload.title, permissions):
            lane.admitted.append(uri)
            raise Answered("unchanged", source_uri=uri)
        fmt = document_formats.format_of_media_type(entry.mime_type)
        if not fmt:
            raise Answered("no_extractor")
        # Refused before it costs an extraction, as a put of the original is: another
        # writer's document at the address, or a new copy while the source is at its cap
        # and no copy the keep-out read may retire would leave it room.
        if not await lane.room.fits(uri, held) and not await lane.may_free_room():
            raise Answered("over_cap")
        text, hidden = await _extracted(lane, data, fmt, entry.mime_type, upload.title)
    tags, metadata = turns.upload_fields(
        turn, entry, upload, uri, await lane.wanted(), ingested_format=fmt
    )
    if not textual:
        metadata[BYTES_KEY] = entry.text_sha256
    return Planned(
        place=i,
        uri=uri,
        address=address,
        text=text,
        upload=upload,
        revision=entry.revision,
        permissions=permissions,
        hidden=hidden,
        tags=tags,
        metadata=metadata,
        declared=declared,
        thread=thread,
    )


async def _shape_gate(entry: KnowledgeSourceWorkerBatchEntry) -> None:
    """An issue or email thread's record first passes its shape's rollout gate, as an
    older build refuses the record as invalid input and the worker would count its
    document failed. Before every live process composes one, the gate raises 503
    `rollout_incomplete`, which ends the batch at the entry (`_Lane.fail`): the entry
    answers `failed` with that reason, the entries before it keep their answers, and
    those after it answer `not_attempted`."""
    if (gate := _SHAPE_GATES.get(entry.mime_type)) is not None:
        await machines.require_fleet_cached(gate)


async def _shaped(
    lane: _Lane,
    entry: KnowledgeSourceWorkerBatchEntry,
    text: str,
    upload: turns.Upload,
    permissions: access_list.AccessList | None,
) -> tuple[issue_thread.Thread | email_thread.Thread | None, turns.Upload]:
    """The thread the entry's record holds, composed, with `upload` taking what it leaves
    empty from it; no thread for a text. Answered `invalid_format` for a record the format
    refuses, `mailbox_refused` for an email thread from a mailbox the source's guard does
    not admit, and the member check's status for one whose list `permissions` its
    mailbox's report does not admit, before anything of it is composed."""
    if entry.mime_type == issue_thread.MEDIA_TYPE:
        thread = await _thread_of(text)
        return thread, worker_threads.upload_of(upload, thread, entry.document_id)
    if entry.mime_type == email_thread.MEDIA_TYPE:
        mail = await worker_mail.thread_of(lane.mail(), text, entry.document_id, permissions)
        if not isinstance(mail, email_thread.Thread):
            raise Answered(mail.status, reason=mail.reason)
        return mail, worker_mail.upload_of(upload, mail)
    return None, upload


def _inflated(lane: _Lane, entry: KnowledgeSourceWorkerBatchEntry) -> str:
    """The entry's text, counted against the call's text bound; Answered `too_large` past
    the live bound."""
    if (inflated := turns.upload_text(entry)) is None:
        lane.count_text(MAX_LIVE_TEXT_BYTES)  # inflated up to the live bound
        raise Answered("too_large")
    text, size = inflated
    lane.count_text(size)
    return text


async def _thread_of(text: str) -> issue_thread.Thread:
    """The issue thread's record `text` composed; Answered `invalid_format`, naming the
    first key the format refused, for one it refuses."""
    try:
        return await worker_threads.composed(text)
    except RecordInvalid as e:
        raise Answered("invalid_format", reason=e.location) from None


def _bytes_of(entry: KnowledgeSourceWorkerBatchEntry) -> bytes:
    """A document type's bytes: too_large past the file bound a source's sync reads."""
    try:
        data = base64.b64decode(entry.payload, validate=True)
    except ValueError:  # binascii.Error is one
        raise ValidationError("payload: not base64") from None
    if len(data) > settings.knowledge_source_sync_max_file_bytes:
        raise Answered("too_large")
    if hashlib.sha256(data).hexdigest() != entry.text_sha256:
        raise ValidationError("text_sha256: not the SHA-256 of the payload's bytes")
    return data


async def _holds_bytes(
    lane: _Lane,
    held: dict[str, Any] | None,
    entry: KnowledgeSourceWorkerBatchEntry,
    title: str,
    permissions: access_list.AccessList | None,
) -> bool:
    """Whether the copy `held` of a document type is the sync's, can be searched, and
    holds the bytes it was extracted from, the entry's revision, partition and list and
    its `title` as the screen stores it, masked under the source's policy
    (`screening.masked`): the entry is left as it is, and not extracted."""
    if not (
        held is not None
        and held["actor"] == SYNC_WORKER_ACTOR
        and held["searchable"]
        and held["bytes_sha256"] == entry.text_sha256
        and turns.same_copy(
            lane.turn.bound_s,
            held,
            entry.revision,
            permissions,
            lane.now,
            partition=entry.partition,
        )
    ):
        return False
    policy = await turns.screen_policy(lane.turn)
    (stored,) = await screening.masked_all([title], policy.allow)
    return bool(held["title"] == stored)


async def _extracted(
    lane: _Lane, data: bytes, fmt: str, media_type: str, title: str
) -> tuple[str, hidden_text.HiddenMarks]:
    """The extractor's reading of a document type's bytes as Markdown, with the passages
    the original hid, as a source's sync reads a file (`extractors.read_source_file`),
    its size in UTF-8 bytes counted against the call's text bound (`_Lane.count_text`):
    no_extractor when no extractor of the deployment converts it or the one it goes to
    refuses the server's credential, both the deployment's configuration, which no wait
    mends; extraction_failed with the extractor's code; too_large past the live text
    bound, counted up to that bound as an inflated text is. An extractor that cannot take
    it now raises (ExtractorUnavailable)."""
    try:
        read = await extractors.read_source_file(
            data, name=title or fmt, fmt=fmt, media_type=media_type
        )
    except (extractors.FormatUnavailable, extractors.ExtractorRefused):
        raise Answered("no_extractor") from None
    except extractors.ExtractionFailed as e:
        raise Answered("extraction_failed", reason=e.code) from None
    content = read.content
    # Most Markdown is ASCII, whose length is its size: no UTF-8 copy of it is made.
    size = len(content) if content.isascii() else len(content.encode("utf-8"))
    lane.count_text(min(size, MAX_LIVE_TEXT_BYTES))
    if size > MAX_LIVE_TEXT_BYTES:
        raise Answered("too_large")
    return content, read.hidden


async def _screened(
    lane: _Lane, planned: list[Planned]
) -> list[tuple[Planned, screening.Screened]]:
    """Each planned entry with its text screened as put screens one, under the source's
    policy, all in one pass: the entries before the first one the policy refuses, which
    ends the batch (VALIDATION_FAILED, reason `secret_refused`, as a put of it answers),
    or, in a turn whose claim listed `batch_past_refusals`, every entry but those it
    refuses, which each answer that failure (`_Lane.answered_alone`)."""
    turn, src = lane.turn, lane.turn.src
    try:
        each = await screening.screen_each(
            src.org,
            src.namespace,
            [(p.uri, p.text, p.upload.title, "") for p in planned],
            await turns.screen_policy(turn),
            stop=not lane.answers_past_refusals,
        )
    except Exception as failure:  # noqa: BLE001 — the screen's failure ends the batch at its first entry
        lane.fail(planned[0].place, failure)
        return []
    screened: list[tuple[Planned, screening.Screened]] = []
    for p, seen in zip(planned, each, strict=False):
        if not isinstance(seen, SecretRefusedError):
            screened.append((p, seen))
        elif not lane.answered_alone(p.place, seen):
            lane.fail(p.place, seen)
            break
    return screened


@dataclass(frozen=True)
class _ToWrite:
    p: Planned
    seen: screening.Screened  # of the entry's own text
    label: LabelSet
    # Whether the copy of a source under a rolling window is derived at this write, so
    # its windows reuse no stored vector (`turns.keeps_derivation`).
    derived_anew: bool = False
    # Of the text with the pages it quotes, and those sections over it before the screen;
    # None when it quotes none.
    stored: screening.Screened | None = None
    unfurled: Sections | None = None

    @property
    def screen(self) -> screening.Screened:
        """The screen of the text the entry stores."""
        return self.stored if self.stored is not None else self.seen


async def _decided(
    lane: _Lane, screened: list[tuple[Planned, screening.Screened]]
) -> list[_ToWrite]:
    """Put's decision before its write over each screened entry, in order, writing
    nothing: the address another writer holds (SOURCE_ADDRESS_TAKEN) and the source's
    copy cap (`over_cap`, each new copy of the call that its label admits counted, the
    turn's access probe never) as put decides them (`turns.CopyRoom`), the copy left as it
    is (`unchanged`, unless its source rolls and it is due to be derived anew), then the
    entry's label from one read of the request's run evidence, which the write stores
    (`_write`). A copy of a source under a rolling window is derived at the write, or
    keeps the derivation of the copy it replaces as a put's does
    (`turns.keeps_derivation`). The entries to write, up to the first that failed, or
    past each one refused for its own document in a turn whose claim listed
    `batch_past_refusals` (`_Lane.answered_alone`). With no entry screened, the screen
    having answered the first, nothing is read: a card read failing then would replace
    that answer."""
    if not screened:
        return []
    turn, src = lane.turn, lane.turn.src
    # Counted after the keep-out read, whose retirements leave fewer live copies.
    room = turns.CopyRoom.of(turn, lane.home)
    out: list[_ToWrite] = []
    try:
        before = await turns.rederive_before(turn, lane.now)
    except Exception as failure:  # noqa: BLE001 — an unread card ends the batch at its first entry, as a put's would
        lane.fail(screened[0][0].place, failure)
        return out
    now = lane.now.replace(microsecond=0).isoformat()
    with write_labels.one_call():
        for p, seen in screened:
            held = lane.held.get(p.uri)
            try:
                if not await room.fits(p.uri, held):
                    lane.results[p.place] = Result(status="over_cap")
                    continue
                # The held copy when the write keeps its derivation; None for a copy
                # derived at this write.
                kept = (
                    held
                    if held is not None and turns.keeps_derivation(before, held, seen)
                    else None
                )
                # A document type's copy also names the bytes it was read from: new bytes
                # with the same text are written once, so the next batch skips extraction.
                if (
                    kept is not None
                    and turns.same_copy(
                        turn.bound_s,
                        kept,
                        p.revision,
                        p.permissions,
                        lane.now,
                        partition=p.metadata.get(PARTITION_KEY, ""),
                    )
                    and kept["bytes_sha256"] == p.metadata.get(BYTES_KEY, "")
                ):
                    lane.results[p.place] = Result(status="unchanged", source_uri=p.uri)
                    lane.admitted.append(p.uri)
                    continue
                label = await turns.upload_label(
                    src.org, lane.home, p.declared, op=turns.WORKER_PUT_BATCH
                )
                # Counted once its label admits it: an entry refused before its write
                # takes none of the room of the entries after it.
                await room.take(p.uri, held)
            except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
                if lane.answered_alone(p.place, failure):
                    continue
                lane.fail(p.place, failure)
                break
            derived_at = now if kept is None else kept["derived_at"]
            stamped = turns.rolling_stamped(before, p.metadata, derived_at)
            anew = before is not None and kept is None
            out.append(_ToWrite(dataclasses.replace(p, metadata=stamped), seen, label, anew))
    return out


async def _unfurled(
    lane: _Lane, to_write: list[_ToWrite], erased: suppression.Suppressor
) -> list[_ToWrite]:
    """The entries to write, each with the pages its links to the source's listed hosts
    point to quoted after its text, less each page the keep-out entries `erased`, read
    once for the batch before any fetch (`turns.kept_out_among`), hold for its address
    (`_with_pages`), and those that quote one screened again with them under the source's
    policy, where `refuse` masks (`screening.masking_policy`), each original kept as the
    entry's own screen keeps it (`screening.quoted`). One read of the controls gives both
    the option and the policy, so the pages are fetched and screened under the same
    controls. The source's controls unreadable end the batch at its first entry to write,
    and the screen failing at its first entry that quotes a page. A source with no option
    returns `to_write` as it is."""
    turn = lane.turn
    try:
        controls = await turns.turn_controls(turn)
    except Exception as failure:  # noqa: BLE001 — unreadable controls end the batch at its first entry to write
        lane.fail(to_write[0].p.place, failure)
        return []
    if controls.unfurl is None:
        return to_write
    note_costlier_budget_shape(turns.WORKER_PUT_BATCH, "unfurl")
    pages = await _with_pages(lane, controls.unfurl, to_write, erased)
    quoting = [(w, u) for w, u in pages if u.content != w.p.text]
    stored: dict[str, screening.Screened] = {}
    if quoting:
        src = turn.src
        try:
            # Each entry's own text passed the policy: a value in a page its author did not
            # write is masked, never a reason to refuse the entry.
            screens = await screening.screen_texts(
                src.org,
                src.namespace,
                [(w.p.uri, u.content, w.p.upload.title, "") for w, u in quoting],
                screening.masking_policy(controls.policy),
            )
            stored = {
                w.p.uri: screening.quoted(s, w.seen)
                for (w, _), s in zip(quoting, screens, strict=True)
            }
        except Exception as failure:  # noqa: BLE001 — the screen's failure ends the batch with a status for every entry
            first = quoting[0][0].p.place
            lane.fail(first, failure)
            pages = [(w, u) for w, u in pages if w.p.place < first]
    return [
        dataclasses.replace(w, stored=stored.get(w.p.uri), unfurled=u.sections) for w, u in pages
    ]


async def _with_pages(
    lane: _Lane, cfg: UnfurlConfig, to_write: list[_ToWrite], erased: suppression.Suppressor
) -> list[tuple[_ToWrite, unfurl_app.Unfurled]]:
    """Each entry of `to_write` with its text unfurled (`unfurl_app.apply`), less each
    page the keep-out entries `erased` hold for its address, `BATCH_FETCHING` at once in
    entry order under the call's deadline (`_Lane.unfurl_deadline`): the entries before
    the first whose fetches would end past the deadline, which answers not_attempted with
    every later one, or before the first whose unfurl fails, which ends the batch with its
    code. The later entries' unfurls are then cancelled: the lane drops their writes, so
    their fetches would only load the hosts and their breakers."""
    slots = asyncio.Semaphore(unfurl_app.BATCH_FETCHING)
    where = unfurl_app.source_key(lane.turn.src)

    async def one(w: _ToWrite) -> unfurl_app.Unfurled:
        async with slots:
            return await unfurl_app.apply(
                cfg,
                w.p.text,
                item_sha256=turns.item_digest(w.seen),
                where=where,
                skip=w.p.hidden.ranges() if w.p.hidden is not None else (),
                deadline=lane.unfurl_deadline,
                held=functools.partial(erased.held_pages, w.p.address),
            )

    tasks = [asyncio.create_task(one(w)) for w in to_write]
    kept: list[tuple[_ToWrite, unfurl_app.Unfurled]] = []
    try:
        for w, task in zip(to_write, tasks, strict=True):
            try:
                kept.append((w, await task))
            except unfurl_app.UnfurlDeferred:
                lane.defer(w.p.place)
                break
            except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
                lane.fail(w.p.place, failure)
                break
    finally:
        for t in tasks:
            t.cancel()  # a no-op on an entry already unfurled
        await asyncio.gather(*tasks, return_exceptions=True)
    return kept


async def _record_labels(lane: _Lane, to_write: list[_ToWrite], uris: Sequence[str]) -> None:
    """The label state of each entry of `to_write` about to be stored (`uris`), stored
    right before its row, past the page fetches and the embedding call
    (`labels.record_write`): a label computed before a namespace erasure gave a namespace
    it names a new incarnation refuses the write then, with nothing stored."""
    about = set(uris)
    for w in to_write:
        if w.p.uri in about:
            await write_labels.record_write(
                lane.turn.src.org, lane.home, w.label, actor=writer_actor() or ""
            )


async def _write(lane: _Lane, to_write: list[_ToWrite]) -> None:
    """The entries left written by one bulk write in the turn's home, whole or absent:
    each answers `stored`, up to the first the write refuses alone, which ends the batch
    with its code. When the model gateway refuses the embedding call, each entry before
    that one answers `over_budget`. Any other failure of the write, a call not sent for
    its endpoint (MODEL_ENDPOINT_INSECURE) and an entry's label state refused
    (`_record_labels`) included, ends the batch at its first entry."""
    turn, src = lane.turn, lane.turn.src
    first = to_write[0].p.place
    entries = []
    for w in to_write:
        entry = _KnowledgeBulkEntry(
            source_uri=w.p.uri,
            content=w.screen.content,
            title=w.screen.title,
            description=convert.description_of(w.seen.content),  # the item's own
            tags=w.p.tags,
            metadata=w.p.metadata,
            access=None,  # the list travels apart (`SourceBatch.access_json`)
        )
        entry._label_columns = write_labels.label_columns(w.label)
        entries.append(entry)
    try:
        with turns.derive_counted(turn, lane.derive_counts):
            done = await writes.store_source_batch(
                KnowledgeBulkAddInput(
                    org=src.org, namespace=lane.home, source_class="imported", entries=entries
                ),
                writes.SourceBatch(
                    author=src.worker_subject,
                    review_route=turns.WORKER_PUT_BATCH,
                    commit_guard=functools.partial(turns.commit_guard, turn),
                    screens={w.p.uri: w.screen for w in to_write},
                    access_json={
                        w.p.uri: access_list.to_json(w.p.permissions)
                        for w in to_write
                        if w.p.permissions is not None
                    },
                    hidden={w.p.uri: w.p.hidden for w in to_write if w.p.hidden is not None},
                    unfurled={w.p.uri: w.unfurled for w in to_write if w.unfurled is not None},
                    derived_anew=frozenset(w.p.uri for w in to_write if w.derived_anew),
                    before_store=functools.partial(_record_labels, lane, to_write),
                ),
            )
    except EmbedderInputTooLarge as failure:
        # The provider does not say which window it refused: a smaller batch finds it.
        if len(to_write) > 1:
            lane.results[first], lane.stop = _split(), first
        else:
            lane.fail(first, failure)
        return
    except Exception as failure:  # noqa: BLE001 — the write is whole or absent: its first entry fails, the rest are not attempted
        lane.fail(first, failure)  # the gateway's wait (MODEL_CALL_DEFERRED) included
        return
    stored: list[_ToWrite] = []
    for w in to_write:
        o = done.outcomes.get(w.p.uri)
        if o is None:
            break  # after the entry that ended the write: not attempted
        if o.written:
            lane.results[w.p.place] = Result(status="stored", source_uri=w.p.uri)
            stored.append(w)
            continue
        refused = o.refused
        if refused is not None and refused.code == ModelCallRefused.code:
            # The model gateway refused the embedding call for the namespace's identity,
            # over its budget or not allowed: nothing was written.
            lane.results[w.p.place] = Result(status="over_budget")
            continue
        code = refused.code if refused is not None else LoomServerError.code
        lane.results[w.p.place] = _refused(code, refused.reason if refused else "")
        lane.stop = w.p.place
        lane.held_back += _held_of(done.admission, w.p.uri)
        break
    lane.admitted.extend(w.p.uri for w in stored)
    await _audited(lane, stored)


def _held_of(admission: DocumentAdmission, uri: str) -> list[HeldDocument]:
    """The admission's held entry of the document at `uri`, recorded as put records the
    one its refusal names; none for an entry refused for another reason."""
    return [entry for entry in admission.held if entry.source_uri == uri][:1]


async def _audited(lane: _Lane, stored: list[_ToWrite]) -> None:
    """Each stored copy's declaration counted, and one audit row for the call: the
    source, how many copies it stored, and the label fields of the first
    `labels.AUDITED_ENTRIES` copies whose label is not computed from the writer's reads
    alone, by the hash of their address: the audit log outlives the documents. The row
    carries the label of each copy it counts (`audit_label.subject_field`), so a batch that
    stored a copy that carries a removal entry is listed only to a reader that copy is
    served to: no note reaches a copy the row names by its address's hash or counts."""
    if not stored:
        return
    src = lane.turn.src
    for w in stored:
        write_labels.count_stored(turns.WORKER_PUT_BATCH, w.label)
    await audit.emit(
        event_type=turns.WORKER_PUT_BATCH,
        org=src.org,
        namespace=lane.home,
        actor=writer_actor() or "-",
        subject={
            "source_id": src.source_id,
            "stored": len(stored),
            **write_labels.bulk_audit_fields(
                [(address_sha256(w.p.uri), w.label) for w in stored],
                most=write_labels.AUDITED_ENTRIES,
            ),
            **audit_label.subject_field(
                *(write_labels.label_columns(w.label) for w in stored), namespace=lane.home
            ),
        },
    )


def _failed(failure: BaseException) -> Result:
    """The result of the entry `failure` stopped: a Loom error's code, reason and wait,
    `DEPENDENCY_RETRY_S` for a dependency's failure (`failures.dependency_of`) that names
    none, and a value the source's policy refuses as its put answers it
    (`turns.secret_refusal`); VALIDATION_FAILED for a window the embedder refused as too
    long; EXTRACTOR_UNAVAILABLE for an extractor that cannot take the document now, with
    the wait it asked for; and INTERNAL_ERROR for anything else, logged by its type
    alone. Each carries its class: `DEPENDENCY_CLASS` for a dependency's failure, and for
    any other the class the same error's body carries over HTTP (`classified`)."""
    if isinstance(failure, SecretRefusedError):
        failure = turns.secret_refusal(failure)
    if isinstance(failure, LoomServerError):
        wait = failure.extra.get("retry_after_s")
        if failures.dependency_of(failure) is not None:
            wait = wait or DEPENDENCY_RETRY_S
            category, retryable = DEPENDENCY_CLASS
        else:
            said = classified(failure.to_detail(), int(failure.status_code))
            category, retryable = str(said["category"]), bool(said["retryable"])
        return Result(
            status="failed",
            error_code=failure.code,
            reason=str(failure.extra.get("reason") or ""),
            retry_after_s=_seconds(wait),
            category=category,
            retryable=retryable,
        )
    if isinstance(failure, EmbedderInputTooLarge):
        return _coded(ValidationError.code, ValidationError.status_code, "too_large")
    if isinstance(failure, extractors.ExtractorUnavailable):
        wait = failure.retry_after_s if isinstance(failure, extractors.ExtractorBusy) else None
        category, retryable = DEPENDENCY_CLASS
        return Result(
            status="failed",
            error_code="EXTRACTOR_UNAVAILABLE",
            retry_after_s=_seconds(wait) or DEPENDENCY_RETRY_S,
            category=category,
            retryable=retryable,
        )
    log.warning("knowledge.source.worker.put_batch: entry failed: %s", type(failure).__name__)
    return _coded(LoomServerError.code, LoomServerError.status_code)


def _refused(code: str, reason: str) -> Result:
    """The result of the entry the bulk write refused alone, which names its error's code
    and reason and no status: classed at the status the error class that declares the code
    answers (`coded_statuses`), as the server's own fault for a code no class declares."""
    return _coded(code, coded_statuses().get(code, LoomServerError.status_code), reason)


def _coded(code: str, status: int, reason: str = "") -> Result:
    """A `failed` result under `code` with no wait, classed as an error with that code
    answered at HTTP `status` is (`error_class`)."""
    category, retryable = error_class(code, status)
    return Result(
        status="failed", error_code=code, reason=reason, category=category, retryable=retryable
    )


def _split() -> Result:
    """The result of the entry a smaller batch would take: the worker sends it and every
    entry after it again in smaller batches. No error a caller sees, so it has no class."""
    return Result(status="failed", error_code="BATCH_SPLIT")


def _seconds(wait: object) -> int:
    """A wait as whole seconds, rounded up; 0 for none."""
    if isinstance(wait, bool) or not isinstance(wait, int | float) or wait <= 0:
        return 0
    return math.ceil(wait)


__all__ = ["handle_knowledge_source_worker_put_batch"]
