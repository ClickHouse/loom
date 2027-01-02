"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

Every op marked `stores_content` or `ingest` computes it in its wire handler, before any
lock or retry (`label_for_write`), one entry at a time on a bulk op, where the request's run
evidence is read once for all entries (`one_call`). An ingest op declares an implicit
`labels: []`, used only when neither the request's run nor its token's run recorded a read;
a source that carries content built from Loom reads refuses an entry that declares nothing
(`source_entry_declaration`), and an entry that per-item reads attribute is refused, since a
source's copy carries no item (`_refuse_upload_items`). The evidence is the request's run
and the runs it continues; for a bot, the run of its token for the write's delegator and
audience, used only when the run recorded nothing; the run the write cites
(`derived_from_run`), once the writer may cite it; the items `derived_from` names that the
writer reads; and the namespaces `labels` declares, with `@me` read as the writer's personal
collection. The pure rules (`server.memory.domain.labels.compute`) drop what every reader of
the target reaches anyway, and refuse a label that names an access mirror or more namespaces
than `write_label_max_namespaces`, and a bot's write that declares no derivation after
reading nothing, on every op.

A write whose label names a namespace is stored in its target's derived shadow
(`store_namespace`) with the label columns (`label_columns`), once every live build stores
and serves labelled rows; until then it is refused with the fleet gate's one refusal. Its
label set and removal entries are written first (`record_write`), so no row is stored
without them.

A key, a record key and a memory id have one current version across a target and its
shadow: `key_pair` and `record_pair` read the live versions under both names and split
them into the one the request is served and the rest (`server.memory.domain.labels.Pair`).
A keyed write compares against the served version alone, stores the union of its label
and the label of the version it replaces, and tombstones the rest.

A write of an op that stores content also takes the per-item reads that attribute it
(`item_evidence`): the mirrored documents its runs, its MCP session and its writer
identity read, each with its own access list. Its outcome (`resolve_outcome`, the rules'
`decide`) stores it for the target's readers that every item's list admits (`labelled`),
in its person's own scope (`kept`, with the kept entry `user:<P>#kept`), for a writer with
no person alone (`withheld`, with its writer identity's kept entry) or refuses it past
`kept_label_max_items`; its label carries the items as an interned item set, and its
answer says which (`row_fields`, `per_item_applied`). A revision keeps the items of the
version it replaces (`with_revised_items`). Nothing carrying items is stored before every
live build reads and erases such rows (`per_item_ready`). A task or run line (`line_label`)
and a conversation turn (`turn_label`) take that outcome alone, with no namespace entry.
An op marked `per_item_only` (`memory.set_from_messages`, `memory.append_batch`) takes
that outcome alone too, with no label from its writer's reads; `attribution_of` settles
the label its request's rows store and the user it stores them under, and refuses, before
anything is written, where each of its rows' writes would refuse.

A derivation leg, a worker or step that writes rows built from stored rows for no request,
labels them through `derive_label`, from what each source row passes on
(`server.workers.derivation_census.DERIVATION_LEGS`).
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import math
import re
import secrets
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from itertools import islice
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    NamedTuple,
    NoReturn,
    Protocol,
    cast,
    overload,
)
from urllib.parse import urlencode

from server.auth import aliases, machines, namespace_labels, own_namespace, reach
from server.auth.namespace_labels import (
    LabelSetsPastBound,
    LabelStateUnavailable,
    NamespaceLabelFacts,
)
from server.core import (
    audit_label,
    grant_cache,
    instances,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
)
from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch import decision_reads, op_named, sequential_reads, uncounted_in_request
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import codes_only, log_apart, private_work
from server.core.error_summary import error_summary
from server.core.errors import (
    RUN_INCOMPLETE_NEXT_STEP,
    BackendUnavailableError,
    DerivationPendingError,
    DerivationRequiredError,
    DerivationUnknownError,
    DerivedFromMirrorError,
    LabelTooWideError,
    LoomServerError,
    PerItemLabelOverLimitError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import hash_text
from server.core.label_scope import (
    PERSON_ENTRY_PREFIX,
    ItemRef,
    LabelScope,
    LapseReason,
    Removal,
    RemovalRule,
    entry_namespace,
    label_identity,
)
from server.core.logging_config import log_value
from server.core.per_item_scope import Rows
from server.core.principals import PUBLIC
from server.core.read_envelope import Applied
from server.core.set_ids import u64
from server.core.ttl_cache import TtlCache
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.identity.app import readers
from server.identity.app.request_scope import request_scope
from server.memory.api.models_declassify import LabelView, LapsedEntry
from server.memory.api.models_labels import (
    LABELS_MAX,
    WITHHELD_MESSAGES,
    KeptIn,
    SharedUnchanged,
    WayForward,
    Withheld,
)
from server.memory.app import after_write, run_reads
from server.memory.domain import labels as rules
from server.memory.domain.decision_schema import is_decision
from server.memory.domain.labels import (
    SUPERSEDED_TRACE,
    Evidence,
    LabelSet,
    Outcome,
    Pair,
    Principal,
    Refusal,
    Resolved,
    RevisedRow,
    Route,
    RowLabel,
    TargetFacts,
    WriterRule,
    is_person_entry,
    stale_entry,
)
from server.memory.domain.memory_import import ALONE_OVER_LIMIT
from server.memory.domain.memory_types import KIND_TYPES
from server.memory.domain.run_reads import (
    READS_MAX,
    WRITER_KEY_PREFIX,
    RunReads,
    ServedEntry,
    entry_text,
)
from server.memory.store import (
    apart_turns,
    label_item_sets,
    label_item_sets_pg,
    label_sets,
    label_sets_pg,
)
from server.memory.store.label_sets import RemovalKey
from server.memory.store.reads import shadow_set_rows
from server.observability import degradations, metrics, run_context
from server.observability.invocation import call_transport
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from fastapi import HTTPException

    from server.auth.jwt import AuthInfo
    from server.auth.reader_identity import ReaderIdentity
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_labels import LabelFields
    from server.memory.store import Identity, MemoryRow
    from server.memory.store.records import ActiveRecord
    from server.operations.base import Operation

log = logging.getLogger(__name__)

# `{fields}` in a refusal text: the fields the write's op takes besides `labels` to declare
# a derivation (`_derivation_fields`).
DERIVATION_REQUIRED_TEXT: Final = (
    "This bot write declares no derivation and its run recorded no read: send {fields} or "
    "labels ([] for content from outside Loom)."
)
# MCP lists `labels` and hides `derived_from` and `derived_from_run`.
DERIVATION_REQUIRED_MCP_TEXT: Final = (
    "This write declares no derivation and its run recorded no read: send labels naming the "
    "namespaces the content came from, or labels: [] for content from outside Loom."
)
DERIVATION_REQUIRED_READ_TEXT: Final = (
    "labels: [] declares content from outside Loom, but this writer's run read: {names}. "
    "Send {fields} or labels naming them."
)
DERIVATION_REQUIRED_READ_MCP_TEXT: Final = (
    "labels: [] declares content from outside Loom, but this writer's run read: {names}. "
    "Send labels naming them."
)
DERIVED_FROM_MIRROR_TEXT: Final = (
    "This write's label would name an access-mirrored namespace ({names}), whose items each "
    "have their own readers; a derived row cannot carry it. Write from content every reader "
    "of the target may read."
)
# A copy, and a write of an op that stores no content, carry no items: one that draws on
# them is refused.
UNCARRIED_ITEMS_TEXT: Final = (
    "This write draws on restricted items, each read through its own access list, which it "
    "cannot carry; nothing was stored."
)
# Decision text drawn from per-item reads (`refuse_drawn_from_items`): a decision and its
# review records are served across its namespace and carry no item.
DECISION_FROM_ITEMS_TEXT: Final = (
    "This text draws on restricted documents this writer read, each served through its own "
    "access list, and a decision and its reviews are served across its namespace; nothing "
    "was written. Save it with memory.set, which serves it only to readers those documents "
    "admit, or send it from a run that read none once this writer's reads of them have left "
    "labels_token_run_window_s."
)
# A source's copy drawn from per-item reads (`_refuse_upload_items`): a copy is stored in
# its home alone and carries no item.
COPY_FROM_ITEMS_TEXT: Final = (
    "This upload draws on restricted documents this writer read, each served through its "
    "own access list, and a source's copy is stored with no label of them; nothing was "
    "stored. Write content derived from Loom reads with knowledge.upsert, which serves it "
    "only to readers those documents admit, or upload from a run that read none once this "
    "writer's reads of them have left labels_token_run_window_s."
)
# What an upload refused for reads a run lost does next, its body's `next_step`, which
# replaces its reason's: a write of the same text from the same run is held as well.
UPLOAD_RUN_LOST_NEXT_STEP: Final = (
    "Upload from a new run that neither continues nor cites a run that lost reads, and from "
    "a new MCP session when the MCP session's own run lost them."
)
# The same for an upload whose run's item reads were not all recorded, which no resend of
# it passes: refused as the one document, so its source's sync goes on.
COPY_ITEMS_LOST_TEXT: Final = (
    "This run, a run it continues, the run the upload cites or the MCP session's run read "
    "restricted documents whose reads were not all recorded, so what this upload draws on "
    "is unknown; nothing was stored. " + UPLOAD_RUN_LOST_NEXT_STEP
)
# An upload under the person rules into a target that labels people's writes, whose run, a
# run it continues or the run it cites lost reads (`_read_label`): refused as the one
# document, as no resend of it passes.
COPY_RUN_LOST_TEXT: Final = (
    "This namespace labels people's writes, and this run, a run it continues or the run the "
    "upload cites lost reads while their record could not be stored, so what this upload "
    "draws on is unknown; nothing was stored. " + UPLOAD_RUN_LOST_NEXT_STEP
)
# The same for a decision stored in an access mirror (`refuse_drawn_from_other_items`),
# read through its own document's list alone: refused for text drawn from any other.
DECISION_FROM_OTHER_ITEMS_TEXT: Final = (
    "This text draws on restricted documents this writer read besides the one the decision "
    "is read through, and the decision and its reviews are served by that document's list "
    "alone; nothing was written. Save it with memory.set, which serves it only to readers "
    "those documents admit, or send it from a run that read none once this writer's reads "
    "of them have left labels_token_run_window_s."
)
LABEL_TOO_WIDE_TEXT: Final = (
    "This write's label names {n} namespaces after removals, past "
    "write_label_max_namespaces ({limit}): {names}."
)
LABEL_PERSONS_TEXT: Final = (
    "This write's label names more than one person ({names}), from what its run read for "
    "them, its labels or the items it cites; write for one person at a time."
)
TOO_MANY_READS_TEXT: Final = (
    "This run's record holds more namespaces than one label can be computed from; begin a "
    "new run for this write."
)
DERIVATION_PENDING_TEXT: Final = (
    "The run reads, grants or items this write's label is computed from could not be read, "
    "so its label is unknown; nothing was stored. Retry."
)
LABEL_STATE_TEXT: Final = (
    "The label state this write needs could not be read or stored, so nothing was stored. Retry."
)
# A label computed before an erasure of a namespace it names gave that namespace a new
# incarnation: no reader holds the earlier one, and the erasure may have read what its name
# reaches before the row lands (`_fenced`, `erased_since`).
LABEL_ERASED_TEXT: Final = (
    "This write's label was computed before an erasure of a namespace it names, so its row "
    "would be read by no one; nothing was stored. Retry."
)
# A write for a person whose login handle the directory's read did not answer
# (`aliases.TooManySpellings`). It names no retry: the same write is refused until
# accounts leave the directory.
HANDLE_UNREAD_TEXT: Final = (
    "The login handle of the person this write is stored for could not be read from the "
    "directory, so nothing was stored."
)
# A person's write held by the namespace reads its run's chain lost, which the MCP session's
# run beside the chain never holds (`run_reads.label_reads`): its advice names no session.
RUN_INCOMPLETE_TEXT: Final = (
    "This run, a run it continues or the run the write cites lost reads while their record "
    "could not be stored, so this write's label is unknown; nothing was stored. Write from "
    "a new run that neither continues nor cites a run that lost reads."
)
RUN_ITEMS_LOST_TEXT: Final = (
    "This run, a run it continues, the run the write cites or the MCP session's run read "
    "restricted documents whose reads were not all recorded, so this write's label is "
    "unknown; nothing was stored. " + RUN_INCOMPLETE_NEXT_STEP
)
IDENTITY_ITEMS_LOST_TEXT: Final = (
    "Reads of restricted documents this writer made within labels_token_run_window_s may "
    "not all have been recorded, so this write's label is unknown; nothing was stored. Its "
    "writes pass, from any run, once those reads have left that window."
)
LABEL_SHADOW_TEXT: Final = (
    "labels and derived_from name namespaces, not derived shadows: name the namespace "
    "without its ~derived suffix."
)
LABEL_PERSON_TEXT: Final = (
    "A name that starts with 'user:' is a person's label entry, which only a bot's labels "
    "may declare: derived_from, and a person's labels, name namespaces. Name the namespace "
    "the content came from."
)
LABEL_ALIAS_TEXT: Final = (
    "@me in labels or derived_from names an end user's personal collection, and this "
    "writer has none: name the namespace the content came from."
)
DECLARES_DERIVATION_TEXT: Final = (
    "derived_from_complete is accepted only from a bot registered with --declares-derivation."
)
PERSONAL_AGENT_TEXT: Final = (
    "This namespace labels people's writes (label_person_writes), and this agent token sent "
    "no run and declared no derivation, so Loom cannot see what it read. Send "
    "X-Loom-Run-Id, {fields} or labels."
)
PERSONAL_AGENT_MCP_TEXT: Final = (
    "This namespace labels people's writes (label_person_writes), and this agent's session "
    "has no run and the write sent no labels, so Loom cannot see what it read. Send labels "
    "naming the namespaces the content came from, or labels: [] for content from outside Loom."
)
PERSON_ENTRY_USER_TEXT: Final = (
    "This write carries a person's entry, so its user_id is that person's."
)
CARRIED_OUTCOME_TEXT: Final = (
    "This move was refused: the version at the new key carries document items, and the "
    "moved row stored over it would reach other readers than the row it renames does. "
    "Nothing was stored; move it to another key."
)
# The reason of memory.move's refusal of a value its row's readers would not all read.
RENAMED_READERS: Final = "renamed_readers"
RENAMED_READERS_TEXT: Final = (
    "This move was refused: with its value, tags or entities, the moved row would be read "
    "by other readers than the row it renames, which the move retires: kept for one person "
    "or withheld for its writer where that row is not, shared where that row is kept, or "
    "filed under another user. Nothing was stored; save the content with memory.set, or "
    "move the row without a value, tags or entities."
)
KEPT_BESIDE_SHARED_TEXT: Final = (
    "This write would be stored where another version of the key is kept apart from it: "
    "a person's kept version and the version every other reader reads each stay as they "
    "are. Nothing was stored; write it under another key, or share your own kept version "
    "first (memory.update_by_id with per_item_outcome: labelled)."
)
# A document is one row per address, whatever its user: no user_id gets a kept revision
# past a labelled shared document.
KEPT_DOCUMENT_BESIDE_SHARED_TEXT: Final = (
    "This document would be stored where another version of it is kept apart from it: a "
    "person's kept version and the version every other reader reads each stay as they are. "
    "Nothing was stored; write it at another source_uri."
)
# The same refusal to a request that does not read the version the row would land on: it
# names nothing of that version, not whose it is or that it is kept.
ROW_KEY_HELD_TEXT: Final = (
    "This write would be stored where a version of the key that this request does not read "
    "is held. Nothing was stored; write it under another key."
)
DOCUMENT_ROW_KEY_HELD_TEXT: Final = (
    "This document would be stored where a version of it that this request does not read "
    "is held. Nothing was stored; write it at another source_uri."
)
KEPT_SETS_UNREAD_TEXT: Final = (
    "The label sets of this key's versions could not be read, so whether one is a person's "
    "kept version is unknown; nothing was changed. Retry."
)
DERIVED_SOURCE_TEXT: Final = (
    "This source carries content built from Loom reads: send labels or derived_from_run "
    "with each entry."
)
REACH_PLAN_UNREAD_TEXT: Final = (
    "A grant or label set that decides whether you may erase the rows another namespace "
    "holds labelled with a namespace this erasure names could not be read; no erasure was "
    "started. Send the same request again."
)
# The entries of one bulk call written alone for their label, at most; each past them is
# refused on its own. It is the most sets the Python SDK coalesces into one
# memory.bulk_set, so no coalesced flush meets it: an SDK of an earlier release reads an
# entry refused here as a set that changed nothing. Those writes cost what the same sets
# sent one by one would, and an import (at most `MAX_IMPORT_ENTRIES`) never meets it
# either.
# not a setting: the bulk ops' wire contract, held to the SDK's coalescing bound
ALONE_MAX: Final = 200
ALONE_MAX_TEXT: Final = (
    "This entry is stored as a single write for its label, past the first {limit} such "
    "entries of this call: send it again in another call."
)
# The keys of one bulk call whose entries are written alone at once; the entries of one
# key are written one after another.
# not a setting: one request's share of the write path, which the pool settings size
ALONE_AT_ONCE: Final = 4
# The namespaces of `derived_from` items read at once, each one's items in one read.
# not a setting: one request's share of the read path, which the pool settings size
_ITEM_READS: Final = 8
# A refusal names at most as many namespaces as one label may, and counts the rest.
_NAMES_LISTED: Final = LABELS_MAX
# A request with no run, or a person's into a target that does not label people's writes.
_NO_READS: Final = RunReads(
    run_key="",
    begin=None,
    entries=frozenset(),
    audiences=frozenset(),
    chain=(),
    recorded=False,
    incomplete=False,
    truncated=False,
)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """An item a write names in `derived_from`: a memory key, or a document's
    `source_uri`, in a namespace."""

    kind: Literal["memory", "knowledge"]
    namespace: str
    key: str

    @property
    def text(self) -> str:
        """The reference as the write sends it. Its audit row keeps it, except a
        document's when the write's label carries per-item items (`audited_refs`)."""
        return f"{self.kind}:{self.namespace}/{self.key}"


def parse_ref(ref: str) -> EvidenceRef:
    """`memory:<namespace>/<key>` or `knowledge:<namespace>/<source_uri>`, as
    `models_labels.DerivedRef` admits it."""
    kind, _, rest = ref.partition(":")
    namespace, _, key = rest.partition("/")
    return EvidenceRef("memory" if kind == "memory" else "knowledge", namespace, key)


class Declares(Protocol):
    """An entry that declares what it came from: `LabelFields`, or the two fields of a
    source worker's upload."""

    @property
    def labels(self) -> list[str] | None: ...

    @property
    def derived_from_run(self) -> str: ...


class LabelledRow(Protocol):
    """A stored row as a read serves its label (`view_of`): a memory row or a document,
    with its namespace and the label columns that name namespaces."""

    @property
    def namespace(self) -> str: ...

    @property
    def input_namespaces(self) -> Sequence[str]: ...

    @property
    def reach_removed(self) -> Sequence[str]: ...


class SourceRef(LabelledRow, Protocol):
    """A stored row a derived row is built from, as `derive_label` reads it: a memory row
    or a document head, with its namespace and label columns."""

    @property
    def label_set_id(self) -> int: ...


@dataclass(frozen=True, slots=True)
class Declared:
    """What a write declares it came from: the items it names, the run it cites, the
    namespaces it names (None when `labels` was not sent; `()` for `labels: []`),
    `derived_from_complete`, and whether its `()` is an ingest op's own (`implicit`),
    which stands only when no run of the write recorded a read."""

    derived_from: tuple[EvidenceRef, ...] = ()
    derived_from_run: str = ""
    labels: tuple[str, ...] | None = None
    complete: bool = False
    implicit: bool = False

    @classmethod
    def of(cls, input: LabelFields, refs: Iterable[EvidenceRef]) -> Declared:
        """The declaration as sent, each item once."""
        labels = None if input.labels is None else tuple(input.labels)
        items = tuple(dict.fromkeys(refs))
        return cls(items, input.derived_from_run, labels, input.derived_from_complete)

    @property
    def sent(self) -> tuple[str, ...]:
        """The items as references, which the write's audit row keeps
        (`audited_refs`)."""
        return tuple(r.text for r in self.derived_from)

    @classmethod
    def implicit_empty(cls) -> Declared:
        """An ingest op's declaration, and memory.move's for a `value`, which takes no
        declaration field: `labels: []` while its runs recorded no read."""
        return cls(labels=(), implicit=True)


def declares(entry: Declares) -> bool:
    """Whether `entry` sends its own `labels` or `derived_from_run`: its source's
    `derived` flag then changes nothing (`source_entry_declaration`)."""
    return entry.labels is not None or bool(entry.derived_from_run)


def source_entry_declaration(entry: Declares, *, derived: bool) -> Declared:
    """The declaration an entry a source carries in is labelled from: its own `labels` and
    `derived_from_run` when it sends either. One that sends neither takes the implicit
    `labels: []`, unless the source carries content built from Loom reads (`derived`, its
    card's flag), which refuses it (422 `derivation_required`, cause `derived_source`)."""
    if declares(entry):
        sent = None if entry.labels is None else tuple(entry.labels)
        return Declared(labels=sent, derived_from_run=entry.derived_from_run)
    if derived:
        raise DerivationRequiredError(DERIVED_SOURCE_TEXT, cause="derived_source")
    return Declared.implicit_empty()


# The run evidence and `derived_from` items the call being served has read, by what was
# read (`one_call`).
_call_reads: contextvars.ContextVar[dict[tuple[Hashable, ...], Any] | None] = (
    contextvars.ContextVar("labels_call_reads", default=None)
)


@contextmanager
def one_call() -> Iterator[None]:
    """Label a call's entries from one read of its run evidence: inside, every
    `label_for_write` shares the request run's record, the token run's, a cited run's,
    each `derived_from` item, whether the target labels people's writes and the login
    handle of each person a label keeps a row for, each read once. A cited run's record is
    read once per call, refused or not; a failed read is not kept. Inside another, it
    shares the outer call's reads."""
    if _call_reads.get() is not None:
        yield
        return
    token = _call_reads.set({})
    try:
        yield
    finally:
        _call_reads.reset(token)


async def _once[T](key: tuple[Hashable, ...], read: Callable[[], Awaitable[T]]) -> T:
    """`read()`, once per `key` inside `one_call`; on every call outside it. A refused
    citation (`DerivationUnknownError`) depends only on the key, so it is kept and raised
    again for each later read of the key."""
    held = _call_reads.get()
    if held is None:
        return await read()
    if key not in held:
        try:
            held[key] = await read()
        except DerivationUnknownError as e:
            held[key] = e
            raise
    found = held[key]
    if isinstance(found, DerivationUnknownError):
        # A new error each time, so no traceback grows across a call's entries.
        raise DerivationUnknownError(found.message)
    kept: T = found
    return kept


@dataclass(frozen=True, slots=True)
class WriteContext:
    """The write a label is computed for: its org, target namespace and op, the request's
    authorization, its writer (None with auth off), the audience it reads for ('' for
    the caller alone), and whether it is a dry run, which stores nothing and so counts
    no refusal. For a write drawn from per-item reads: the user it names and the outcome
    it asks for (`per_item_outcome`)."""

    org: str
    target: str
    op: Operation
    auth: AuthInfo | None
    principal: Principal | None
    audience: str
    dry_run: bool = False
    user_id: str = "-"
    requested: Outcome = "auto"

    @classmethod
    def current(
        cls,
        org: str,
        target: str,
        op: str,
        *,
        dry_run: bool = False,
        user_id: str = "-",
        requested: Outcome = "auto",
    ) -> WriteContext:
        """The context of the bound request's write of `op` into `target`."""
        from server.auth.context import current_auth
        from server.operations.registry import OPERATIONS_BY_NAME

        auth = current_auth() if settings.auth_actually_required() else None
        bound = reach.current()
        return cls(
            org=org,
            target=target,
            op=OPERATIONS_BY_NAME[op],
            auth=auth,
            principal=run_reads.principal(auth),
            audience=bound.audience.wire() if bound is not None else "",
            dry_run=dry_run,
            user_id=user_id,
            requested=requested,
        )


async def label_for_write(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None
) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow`, `label_person` or
    `label_alias` for a declaration that names a derived shadow, a person's entry as an
    item's namespace or in a person's `labels`, or `@me` without a personal collection,
    `declares_derivation_required` for `derived_from_complete` from a writer not registered
    to declare, `derivation_unknown` for a run it may not cite, `derived_from_mirror` for an
    op that stores no content, and for an ingest op's write that per-item reads attribute or
    whose run lost item reads (`_refuse_upload_items`), `label_too_wide` and
    `derivation_required`, which a bot's write that declares nothing after reading nothing
    gets on every op, as does a personal agent's undeclared write into a namespace that
    labels people's writes, and an ingest op's write there under the person rules whose run,
    a run it continues or the run it cites lost reads (cause `run_incomplete`); 503
    `derivation_pending` when a record, label state, grant or item it needs could not be
    read, when a person's run, a run it continues or the run it cites lost reads there, on
    any other op, or, for an ingest op's write, while its writer identity's item reads
    within `labels_token_run_window_s` are not all recorded (`_hold`). Last, a label that
    names a namespace waits for every live build to store labelled rows, and one that drops
    a namespace for every reader of the target for every build to apply removals: 503
    `rollout_incomplete` until then. An op that stores content then takes the per-item reads
    that attribute the write (`resolve_outcome`): its label carries their items, and the
    write may be kept, withheld or refused (422 `per_item_label_over_limit`). An op whose
    rows take no label from its writer's reads (`per_item_only`) takes those per-item reads
    alone, and refuses only as they do. `replaced`: the label of the version the write
    revises, when that version is served to the writer, which the answer keeps
    (`labels.union`), refused `label_too_wide` as a computed label is where the union widens
    past the limit (`held_to_width`). The writer rule and kind go on the call's ledger
    row."""
    label = await _computed(ctx, declared)
    if replaced is not None:
        label = revised(replaced, label)
    request_work.note_writer(label.writer_rule, label.writer_kind)
    return label


def revised(replaced: RowLabel, label: LabelSet) -> LabelSet:
    """The label a revision of a version labelled `replaced` stores: `label` with the
    replaced version's added (`rules.union`), held to the width limit (`held_to_width`)."""
    return held_to_width(rules.union(replaced, label), replaced)


def held_to_width(label: LabelSet, *over: RowLabel) -> LabelSet:
    """`label`, built over the stored labels `over` (a union's replaced version, a
    summary's merged rows), or the 422 `label_too_wide` a computed label of its width
    answers when it widens past `write_label_max_namespaces` (`labels.widened`)."""
    limit = int(settings.write_label_max_namespaces)
    if (wide := rules.widened(label.entries, over, limit)) is not None:
        raise _refused(wide, limit)
    return label


async def _computed(ctx: WriteContext, declared: Declared) -> LabelSet:
    """`label_for_write`'s label from the write's own evidence and declarations; for an op
    whose rows take no label from its writer's reads (`per_item_only`), from the per-item
    reads that attribute the write alone. An ingest op's write that per-item reads
    attribute is refused (`_refuse_upload_items`)."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person", derived_from=declared.sent)
    if ctx.op.per_item_only:
        return await _items_label(ctx, p)
    per_item = ctx.op.stores_content
    label, found = await _read_label(ctx, p, declared, per_item=per_item)
    if per_item:
        return await _attributed(ctx, label, found)
    if ctx.op.ingest:
        await _refuse_upload_items(ctx, found)
    return label


async def _refuse_upload_items(ctx: WriteContext, found: rules.ItemEvidence) -> None:
    """Refuse an ingest op's write that the per-item reads `found` attribute, or may: a
    source's copy is stored in its home alone, never in a derived shadow, and carries no
    item, so no item's list would decide who reads it. 422 `label_too_wide` (cause `reads`)
    for more reads than one read holds; 422 `derived_from_mirror` for reads a run lost,
    which hold a content write for good (`_lost_for_good`): no resend of the document
    passes, so it is refused as that one document, which a source worker counts failed while
    its turn goes on, with the step to upload from a new run (`UPLOAD_RUN_LOST_NEXT_STEP`)
    in place of the reason's; 503 `derivation_pending` while its writer identity's lost
    reads stay within `labels_token_run_window_s`, which every upload of that writer waits
    out (`_hold`); then 422 `derived_from_mirror` for reads that attribute it. Each
    `derived_from_mirror` is counted as a refused write (`_refuse_drawn`)."""
    if found.truncated:
        raise _too_many_reads()
    if _lost_for_good(found):
        _refuse_drawn(ctx, COPY_ITEMS_LOST_TEXT, next_step=UPLOAD_RUN_LOST_NEXT_STEP)
    await _hold(ctx, found)
    if found.entries:
        _refuse_drawn(ctx, COPY_FROM_ITEMS_TEXT)


async def _read_label(
    ctx: WriteContext, p: Principal, declared: Declared, *, per_item: bool
) -> tuple[LabelSet, rules.ItemEvidence]:
    """`_computed`'s label before the per-item reads that attribute the write settle it,
    and those reads, for a write that stores content (`per_item`) or ingests it."""
    declared = _named(ctx, declared, p.rule)
    if declared.complete and not await declares_derivation(ctx, p):
        raise ValidationError(DECLARES_DERIVATION_TEXT, reason="declares_derivation_required")
    try:
        ev, facts, found = await _evidence(ctx, p, declared, items=per_item or ctx.op.ingest)
    except LabelSetsPastBound:
        raise  # the same write meets it again: no derivation is pending
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    if found.cited and not per_item:
        raise DerivedFromMirrorError(UNCARRIED_ITEMS_TEXT, namespaces=())
    limit = int(settings.write_label_max_namespaces)
    item_mirrors = frozenset(i.mirror for i in found.cited) if per_item else None
    out = rules.compute(
        ev,
        facts,
        p.rule,
        p.kind,
        max_namespaces=limit,
        family=p.family,
        item_mirrors=item_mirrors,
        items_recorded=found.recorded,
    )
    if isinstance(out, Refusal):
        if out.reason == "items_unrecorded":
            # Its mirror reads give way to their item entries once every live replica
            # records them: the write waits for that, as for the fleet gate.
            raise machines.rollout_refusal()
        if out.reason == "derivation_pending":
            if ctx.op.ingest:
                # No resend of the upload passes, and a source worker ends its turn at a
                # 503: refused as that one document, so the source's sync goes on.
                raise DerivationRequiredError(
                    COPY_RUN_LOST_TEXT, cause="run_incomplete", next_step=UPLOAD_RUN_LOST_NEXT_STEP
                )
            raise DerivationPendingError(RUN_INCOMPLETE_TEXT, run_incomplete=True)
        if out.reason == "derivation_required":
            if not out.namespaces and p.rule == "bot" and not declared.complete:
                # A bot's write that declared nothing and whose runs read nothing: the
                # call's ledger row names the rule that refused it, and the refusal of a
                # write, not of a dry run, is counted.
                request_work.note_writer(p.rule, p.kind)
                if not ctx.dry_run:
                    metrics.count_write_derivation_missing(ctx.op.name)
            raise _derivation_refused(out, _derivation_fields(ctx.op))
        raise _refused(out, limit)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    act = p.act if p.kind == "public_client" else ""
    label = dataclasses.replace(
        out, derived_from_run=declared.derived_from_run, derived_from=declared.sent, act=act
    )
    return label, found


def _named(ctx: WriteContext, declared: Declared, rule: WriterRule) -> Declared:
    """The declaration with `@me` read as the writer's personal collection, as the write
    paths read it (`gateway.personal_namespace`), after the refusals that need no read: a
    derived shadow, a person's entry as an item's namespace or in the `labels` of a writer
    under the person rules, and `@me` from a writer with no personal collection. A person
    entry in a bot's `labels` is read as one (`_declared_persons`)."""
    from server.auth.gateway import personal_namespace
    from server.auth.sharing import PERSONAL_ALIAS

    named = (*(declared.labels or ()), *(r.namespace for r in declared.derived_from))
    if any(naming.is_shadow(n) for n in named):
        # Before any reach check: the gate answers no on a shadow, and an item read as
        # missing would leave its namespaces out of the label.
        raise ValidationError(LABEL_SHADOW_TEXT, reason="label_shadow")
    checked = named if rule == "person" else (r.namespace for r in declared.derived_from)
    if any(map(is_person_entry, checked)):
        # An item's entry ('user:...#0') would read as a person's, not a namespace's; a
        # person's label carries no person entry, so a declared one would be lost and the
        # row served wider than asked.
        raise ValidationError(LABEL_PERSON_TEXT, reason="label_person")
    if PERSONAL_ALIAS in named:
        # Read as a literal name, `@me` would be a namespace nobody reads, and its items
        # would add nothing to the label.
        def own(n: str) -> str:
            return personal_namespace(ctx.auth, ctx.org, n)

        try:
            labels = None if declared.labels is None else tuple(map(own, declared.labels))
            refs = [
                dataclasses.replace(r, namespace=own(r.namespace)) for r in declared.derived_from
            ]
        except ValueError:
            raise ValidationError(LABEL_ALIAS_TEXT, reason="label_alias") from None
        declared = dataclasses.replace(
            declared,
            derived_from=tuple(dict.fromkeys(refs)),
            labels=None if labels is None else tuple(dict.fromkeys(labels)),
        )
    return declared


async def declares_derivation(ctx: WriteContext, p: Principal) -> bool:
    """Whether the writer is a bot registered to declare what each write derives from."""
    return await _bot_flag(ctx, p, "declares_derivation")


async def isolates_contexts(ctx: WriteContext, p: Principal) -> bool:
    """Whether the writer is a bot registered to keep its delegating persons' and
    audiences' contexts apart."""
    return await _bot_flag(ctx, p, "isolates_contexts")


async def _bot_flag(
    ctx: WriteContext, p: Principal, flag: Literal["declares_derivation", "isolates_contexts"]
) -> bool:
    """A bot writer's registered flag: by its own token's flags, or for a delegated or
    acting-for token by its bot's row, read past every write that landed; False for a
    person."""
    if p.rule != "bot":
        return False
    if not (p.act or p.impersonated_by):
        return ctx.auth is not None and bool(getattr(ctx.auth.bot_flags, flag))
    if not p.bot_name:
        return False
    row = await machines.get(p.bot_name)
    return row is not None and row["org"] == ctx.org and bool(row.get(flag))


async def item_evidence(
    ctx: WriteContext, run: RunReads, token: RunReads = _NO_READS, cited: RunReads = _NO_READS
) -> rules.ItemEvidence:
    """The per-item reads that attribute the write, from the records its label computation
    loads: `run`, the request run's chain read, which also reads the MCP session's run
    and, for a writer without a token run, the writer identity key; `token`, a bot's token
    run read, which reads its writer identity key; and `cited`, the chain read of the run
    the write cites. Every item entry under a run attributes. One under the writer
    identity key, which the statements bound to `labels_token_run_window_s`, attributes
    too, but for a bot that keeps contexts apart only when it was read for the write's
    delegator and audience (the bot's flags are read only when such an entry is there).
    A mirror read first made by `run_reads.unrecorded_until`, the latest a read may have
    recorded no items, which is read only when the records hold a mirror read, may lack
    its items whatever entries its key holds (`rules.item_evidence`). Such a read of
    `run`'s or `cited`'s runs, like one with no item entry under its run, holds the write
    for as long as the run's record; one of `token`'s while that time is within
    `labels_token_run_window_s`, since a token run's read rows outlive that window and
    under Postgres a repeated read keeps its row's first time. None is named while some
    live replica records no item entries (`run_reads.items_recorded`): no read has one
    then (`rules.compute`). Raises `RunReadsUnavailable` when that time cannot be read."""
    p = ctx.principal
    key = run_reads.writer_key(p, ctx.auth)
    recorded = run_reads.items_recorded()
    mirror_reads = run.mirror_reads | cited.mirror_reads
    until = datetime.min
    if recorded and (mirror_reads or token.mirror_reads):
        until = await run_reads.unrecorded_until()
    records = (run, token, cited)
    items = tuple(e for r in records for e in r.items)
    context: tuple[str, str] | None = None
    if (
        p is not None
        and key
        and any(e.key == key for e in items)
        and await isolates_contexts(ctx, p)
    ):
        context = (p.delegator, ctx.audience)
    return rules.item_evidence(
        items,
        mirror_reads,
        lost={k for r in records for k in r.items_lost},
        writer_key=key,
        context=context,
        recorded=recorded,
        token_reads=token.mirror_reads,
        unrecorded_until=until,
        since=run_reads.window_start(),
        truncated=any(r.items_truncated for r in records),
    )


async def file_under_person(ctx: WriteContext, label: LabelSet, body: MemorySetInput) -> LabelSet:
    """Make the row `body` writes the person's whose entry `label` holds: its `user_id` that
    person's login handle (`person_user`), left as it is for a label that holds none.
    `label` with the `kept_in` of a kept row naming that handle (`stored_under`), the user
    the row is stored under. The user the request named is noted first (`_asked_user`),
    once, for the shared version a kept row filed under its person leaves as it was.
    Raises as `person_user` does."""
    body._asked_user = body._asked_user or body.user_id
    if person := await person_user(ctx, label, body.user_id):
        body.user_id = person
        return stored_under(label, person)
    return label


# --- The outcome of a write drawn from per-item reads ---------------------------------------

# The admin routes a labelled answer of a writer with no person offers, and the change each
# one sends.
_ROUTE_CHANGES: Final[Mapping[Route, str]] = {
    "isolates_contexts": "isolates_contexts=true",
    "label_person_writes": "label_person_writes=true",
}
# The routes a dashboard link answers: the memories of the row's namespace.
_DASHBOARD_ROUTES: Final[frozenset[Route]] = frozenset(
    {"publish_in_dashboard", "request_publication"}
)


# The marks every live replica must run before a row whose label carries items is stored:
# item entries recorded and a label set's items read, a person erasure that tells such rows
# apart, every write over such a row keeping its items, and a person's kept version left
# beside the shared one. Separate migrations, each read.
_PER_ITEM_MARKS: Final = (
    label_scope.PER_ITEM_MIGRATION,
    PERSON_PER_ITEM_MIGRATION,
    label_scope.PER_ITEM_WRITE_MIGRATION,
    label_scope.KEPT_SIDES_MIGRATION,
)


async def per_item_ready() -> bool:
    """Whether a row whose label carries items may be stored: every live replica records
    item entries and reads a label set's items (`label_scope.PER_ITEM_MIGRATION`), its
    person erasure tells such rows apart (`PERSON_PER_ITEM_MIGRATION`), its writes over
    such a row keep the row's items (`label_scope.PER_ITEM_WRITE_MIGRATION`), and none of
    its writes or deletes removes a person's kept version beside the shared one in passing
    (`label_scope.KEPT_SIDES_MIGRATION`). An unread fleet answers False."""
    for mark in _PER_ITEM_MARKS:
        if not await instances.fleet_at_cached(mark):
            return False
    return True


def _too_many_reads() -> LabelTooWideError:
    """The refusal of a write whose run, token run or cited run holds more reads than one
    read takes whole (422 `label_too_wide`, cause `reads`)."""
    return LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")


async def _attributed(ctx: WriteContext, label: LabelSet, found: rules.ItemEvidence) -> LabelSet:
    """`label` once the per-item reads that attribute the write settle it
    (`resolve_outcome`): unchanged when none does, else carrying their items and, for a
    kept or withheld write, the kept entry of its person or of its writer identity. A
    level of item reads too large to read whole refuses as too many reads (422
    `label_too_wide`, cause `reads`)."""
    if found.truncated:
        raise _too_many_reads()
    resolved = await resolve_outcome(ctx, found, requested=ctx.requested)
    return await _settled_label(ctx, label, resolved)


async def restore_reads(ctx: WriteContext) -> tuple[LabelSet, rules.ItemEvidence]:
    """What labels the rows a restore writes as its caller's content, which Loom could not
    verify, read once for the whole restore: the label the caller's reads give a write of
    content into the target that declares nothing, as an ingest write's implicit `labels:
    []` (which stands only when no run of the caller recorded a read), and the per-item
    reads that settle it (`restored_label`). An unlabelled label and no reads with auth
    off. Refuses as `label_for_write` does, 503 `derivation_pending` when a record or the
    label state cannot be read."""
    p = ctx.principal
    if p is None:
        return LabelSet((), (), "person", "person"), rules.ItemEvidence()
    label, found = await _read_label(ctx, p, Declared.implicit_empty(), per_item=True)
    request_work.note_writer(label.writer_rule, label.writer_kind)
    return label, found


async def restored_label(
    ctx: WriteContext, sent: RowLabel, read: LabelSet, found: rules.ItemEvidence
) -> LabelSet:
    """The label a restore stores a row it writes as its caller's content with: `read`, the
    label its caller's reads give (`restore_reads`), with the row's own entries and
    removals `sent` added, as a revision keeps those of the version it replaces
    (`revised`, refused `label_too_wide` where the reads widen it past the limit), then
    settled by the restore's per-item reads `found` as a write's label is
    (`_attributed`): carrying their items, kept or withheld, or refused 422
    `per_item_label_over_limit`."""
    return await _attributed(ctx, revised(sent, read), found)


def held_by_writer(ctx: WriteContext, entry: str) -> bool:
    """Whether the person entry `entry`, plain or kept, names the write's own writer: the
    person its request reads as, or its writer identity (`_holders`), compared in any case
    since an entry lower-cases both (`label_scope.person_of`). Every entry with auth off,
    which has one user; none for a request that holds neither."""
    if ctx.auth is None:
        return True
    person = label_scope.person_of(entry)
    return any(i.lower() == person for i in _holders(ctx.auth))


async def resolve_outcome(
    ctx: WriteContext,
    ev: rules.ItemEvidence,
    *,
    requested: Outcome,
    revising: RevisedRow | None = None,
) -> Resolved:
    """How a write whose per-item reads and cited items are `ev` is settled
    (`rules.decide`), over the row it revises (`revising`), whose items it keeps. 503
    `derivation_pending` while reads it may draw on are not all recorded (`_hold`). 503
    `rollout_incomplete` for an attributed write before `per_item_ready`. The target's
    readers are read and checked against every item's list only when nothing above the
    readers' row settles it (`rules.needs_readers`)."""
    await _hold(ctx, ev)
    items = {*(e.item for e in ev.entries), *ev.cited, *(revising.items if revising else ())}
    return await _resolve(ctx, items, _write_person(ctx, ev, revising), requested, revising)


async def _hold(ctx: WriteContext, ev: rules.ItemEvidence) -> None:
    """503 `derivation_pending` while reads a write may draw on are not all recorded: those
    of a run, or of the run it cites, for good, so only a write from a new run passes
    (`run_incomplete`); the writer identity's until they leave `labels_token_run_window_s`
    (`held_s`, `_identity_held_s`)."""
    if _lost_for_good(ev):
        raise DerivationPendingError(RUN_ITEMS_LOST_TEXT, run_incomplete=True)
    if ev.identity_incomplete or ev.token_unrecorded:
        held_s = await _identity_held_s(ctx, ev)
        raise DerivationPendingError(IDENTITY_ITEMS_LOST_TEXT, held_s=held_s)


def _lost_for_good(ev: rules.ItemEvidence) -> bool:
    """Whether reads a write may draw on were lost for good (`_hold`): item reads a run, a
    run it continues, the run it cites or its MCP session's run lost, or a mirror read with
    no item entry under its run, which only a write from a new run passes."""
    return bool(ev.incomplete or ev.mirror_without_items)


async def refuse_drawn_from_items(ctx: WriteContext, text: str = DECISION_FROM_ITEMS_TEXT) -> None:
    """Refuse a decision's, a review's or a typed record's text, served across its
    namespace with no item, when per-item reads attribute it (`item_reads_for_write`, whose
    own refusals pass through): 422 `derived_from_mirror` with `text` (`_refuse_drawn`).
    Nothing with no writer."""
    if (await item_reads_for_write(ctx)).entries:
        _refuse_drawn(ctx, text)


async def refuse_drawn_from_other_items(
    ctx: WriteContext, own: Callable[[], Awaitable[ItemRef | None]]
) -> None:
    """Refuse the text of a review of a decision stored in an access mirror when per-item
    reads attribute it (`item_reads_for_write`, whose own refusals pass through) to any
    item but the one the decision is read through (`own`, asked only once the reads hold
    an item; None leaves every item another): 422 `derived_from_mirror` with
    `DECISION_FROM_OTHER_ITEMS_TEXT` (`_refuse_drawn`), naming at most
    `write_label_max_items` of those items and counting them all only to a caller every
    one of their lists admits. Each read of the decision checks the list of
    its own item as it stands, and neither the decision nor its review records keep any
    other item, so text drawn from one is refused whatever its list admits now. Nothing
    with no writer."""
    found = await item_reads_for_write(ctx)
    if not found.entries:
        return
    read_through = await own()
    others = sorted({e.item for e in found.entries if e.item != read_through})
    if not others:
        return
    if not await _caller_admitted(ctx.org, others):
        _refuse_drawn(ctx, DECISION_FROM_OTHER_ITEMS_TEXT)
    named = [_item_ref(i) for i in others[: int(settings.write_label_max_items)]]
    _refuse_drawn(ctx, DECISION_FROM_OTHER_ITEMS_TEXT, items=(named, len(others)))


def _refuse_drawn(
    ctx: WriteContext,
    text: str,
    *,
    items: tuple[Sequence[str], int] | None = None,
    next_step: str = "",
) -> NoReturn:
    """422 `derived_from_mirror` with `text` and, for a caller who may be told, `items`:
    the items named and the count of them all; `next_step` in place of the reason's step,
    when given. Counted as a refused write drawn from a mirror unless it is a dry run, which
    stores nothing."""
    if not ctx.dry_run:
        metrics.count_write_derived_from_mirror("refused", cast(Principal, ctx.principal).kind)
    raise DerivedFromMirrorError(text, namespaces=(), items=items, next_step=next_step)


async def _identity_held_s(ctx: WriteContext, ev: rules.ItemEvidence) -> int:
    """How long the writer identity's hold may last, in seconds: until a token run's read
    first made by `unrecorded_until` can no longer stand for a read within
    `labels_token_run_window_s`, and until the newest marker of its lost reads leaves that
    window (`_lost_marker_s`)."""
    start = run_reads.window_start()
    held = 0.0
    if ev.token_unrecorded:
        held = (ev.unrecorded_until - start).total_seconds()
    if ev.identity_incomplete:
        held = max(held, await _lost_marker_s(ctx, start))
    return max(1, math.ceil(held))


async def _lost_marker_s(ctx: WriteContext, start: datetime) -> float:
    """The seconds until the writer identity's newest lost-read marker leaves the window
    that begins at `start` (`run_reads.identity_lost_at`); the whole window, the longest a
    marker holds, when its time cannot be read or no marker is found."""
    window = float(settings.labels_token_run_window_s)
    key = run_reads.writer_key(ctx.principal, ctx.auth)
    if not key:
        return window
    try:
        at = await run_reads.identity_lost_at(ctx.org, key)
    except run_reads.RunReadsUnavailable:
        return window  # the retry hint stays an upper bound
    return window if at is None else min(window, (at - start).total_seconds())


async def _resolve(
    ctx: WriteContext,
    found: Collection[ItemRef],
    person: str,
    requested: Outcome,
    revising: RevisedRow | None,
) -> Resolved:
    """`resolve_outcome` over the items and the person it found: once per call for the
    same user, items, person, request and revised row (`one_call`), so the entries of a
    bulk write that share them read the target's readers and the items' lists once. 503
    `derivation_pending` when a set the write revises or cites lost an item to an erasure
    of its mirror (`label_scope.RETIRED_ITEM`): what it carried can no longer all be named,
    so no outcome over it is settled."""
    items = tuple(sorted(set(found)))
    if not items:
        return rules.NOT_ATTRIBUTED
    if label_scope.RETIRED_ITEM in items:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT)
    key = ("outcome", ctx.org, ctx.target, ctx.user_id, items, person, requested, revising)
    return await _once(key, lambda: _settle(ctx, items, person, requested, revising))


async def _settle(
    ctx: WriteContext,
    items: tuple[ItemRef, ...],
    person: str,
    requested: Outcome,
    revising: RevisedRow | None,
) -> Resolved:
    """`_resolve` over items it sorted, at least one."""
    if not await per_item_ready():
        raise machines.rollout_refusal()
    home = revising.home if revising is not None and revising.home else ctx.target
    person_writes = bool(person) and await _once(
        ("person_writes", ctx.org, ctx.target),
        lambda: namespace_labels.label_person_writes(ctx.org, ctx.target),
    )
    rule = rules.Rule(
        requested=requested,
        label_person_writes=person_writes,
        revising_kept=revising is not None and revising.kept and revising.person == person,
        max_items=int(settings.write_label_max_items),
        kept_max=int(settings.kept_label_max_items),
    )
    admitted: bool | None = None
    if rules.needs_readers(items, person, rule):
        admitted = await _readers_admitted(ctx.org, home, items)
    out = rules.decide(items, person, rule, readers_admitted=admitted)
    if out.outcome == "refused":
        return out
    caller = await _caller_admitted(ctx.org, items)
    outside: int | None = None
    if out.outcome == "labelled" and person:
        outside = 0 if out.by_readers else await _outside(ctx.org, home, items, caller=caller)
    kept_in: tuple[str, str] | None = None
    if out.outcome in ("kept", "withheld"):
        # A first write is stored as its person's row, under the handle a write files it by
        # (`stored_under`); a revision stays the row it revises.
        owner = person if person and revising is None else ctx.user_id
        kept_in = (ctx.target, owner)
    return dataclasses.replace(
        out,
        outside=outside,
        kept_in=kept_in,
        routes=await _routes(ctx, out),
        names_items=caller,
    )


def _write_person(
    ctx: WriteContext, ev: rules.ItemEvidence, revising: RevisedRow | None = None
) -> str:
    """The person a write is made for, lower-cased: the person its request reads as (a
    sign-in session's, a personal token's creator, a delegation's), when one of its item
    entries was read as that person, or it holds items its request read as it writes: those
    its `derived_from` cites, or those of the version it revises, which was served to it;
    '' for none (a bot's own write, a service token)."""
    if ctx.auth is None:
        return ""
    person = run_reads.person_read_as(ctx.auth).lower()
    if not person:
        return ""
    read_now = bool(ev.cited) or (revising is not None and bool(revising.items))
    return person if read_now or any(e.reader_person.lower() == person for e in ev.entries) else ""


async def _readers_admitted(org: str, home: str, items: Sequence[ItemRef]) -> bool:
    """Whether every person who reads `home` is admitted by every item's list: False, so
    the write is kept, when the readers cannot all be named or read (`_people_reading`) or
    the evidence not read."""
    # Imported where it is read: the item checks import the document paths, which label
    # their writes here.
    from server.knowledge.app import item_check

    people = await _people_reading(org, home)
    if people is None:
        return False
    ok = await item_check.check_for_readers(
        org, items, people, stop_at_refusal=True, identities=_identities(org)
    )
    return ok is not None and len(ok) == len(people)


async def _outside(org: str, home: str, items: Sequence[ItemRef], *, caller: bool) -> int | None:
    """How many people who read `home` the items' lists leave out, counted only for a
    caller every item's list admits; None when it cannot be counted."""
    from server.knowledge.app import item_check

    if not caller:
        return None
    people = await _people_reading(org, home)
    if people is None:
        return None
    ok = await item_check.check_for_readers(org, items, people, identities=_identities(org))
    return None if ok is None else len(people) - len(ok)


async def shared_outcome(org: str, home: str, items: Sequence[ItemRef], person: str) -> Resolved:
    """The outcome a share of `person`'s kept row carrying `items` answers: labelled, with
    how many readers of `home` the items' lists leave out, counted and its items named
    only for a caller every item's list admits (`per_item_fields`)."""
    caller = await _caller_admitted(org, items)
    return rules.Resolved(
        "labelled",
        tuple(items),
        person,
        "derived_from_mirror",
        outside=await _outside(org, home, items, caller=caller),
        names_items=caller,
    )


async def _people_reading(org: str, home: str) -> frozenset[str] | None:
    """The people who read `home` (`readers.people_reading`), read once per call
    (`one_call`); None when they cannot all be named, and when the read fails."""
    return await _once(("readers", org, home), partial(_read_people, org, home))


async def _read_people(org: str, home: str) -> frozenset[str] | None:
    try:
        return await readers.people_reading(org, home)
    except Exception as e:  # noqa: BLE001 — unread readers count as not all admitted: kept
        log.warning("readers of %s unread: %s", log_value(home), error_summary(e))
        return None


def _identities(org: str) -> dict[str, ReaderIdentity | None]:
    """The reader identities the item checks of the call being served resolved in `org`,
    which each check adds to (`one_call`), so a bulk write's entries resolve each reader
    once; a fresh memo outside a call."""
    held = _call_reads.get()
    return {} if held is None else held.setdefault(("identities", org), {})


async def _caller_admitted(org: str, items: Sequence[ItemRef]) -> bool:
    """Whether the current request is admitted by every item's list: only then does its
    answer name the items or count the readers they leave out. A write's check, which
    counts as no read (`items_admitted` with `read` false)."""
    admitted = await namespace_labels.items_admitted(org, items, read=False)
    return len(admitted) == len(set(items))


async def _routes(ctx: WriteContext, out: Resolved) -> tuple[Route, ...]:
    """The ways forward the answer offers: for a labelled write with no person, the admin
    routes (`isolates_contexts` for a bot without the flag, `label_person_writes`); for a
    kept write of a token that reads as its creator, `publish_in_dashboard`, and
    `request_publication` when someone could publish it (`_publishers`)."""
    p = ctx.principal
    if out.outcome == "labelled" and not out.person:
        routes: list[Route] = []
        if p is not None and p.rule == "bot" and not await isolates_contexts(ctx, p):
            routes.append("isolates_contexts")
        routes.append("label_person_writes")
        return tuple(routes)
    if out.outcome == "kept" and ctx.auth is not None and ctx.auth.reads_as_creator:
        if await _publishers(ctx, out.items):
            return ("publish_in_dashboard", "request_publication")
        return ("publish_in_dashboard",)
    return ()


async def _publishers(ctx: WriteContext, items: Sequence[ItemRef]) -> bool:
    """Whether anyone could publish a row kept in `ctx`'s target with `items` to that
    target, so its person may ask them from the memory's drawer
    (`publish_requests.holders_for`, over the items and the target; the request itself
    also checks the label's other namespace entries). Never for a row kept in a personal
    collection, which has no target of its own. A read that fails offers no route."""
    from server.auth import sharing
    from server.memory.app import publish_requests

    if sharing.is_personal(ctx.target):
        return False
    try:
        return bool(await publish_requests.holders_for(ctx.org, (), items, ctx.target))
    except Exception as e:  # noqa: BLE001 — a way forward that cannot be read is not offered
        log.info("publication route unread: %s", error_summary(e))
        return False


async def _settled_label(
    ctx: WriteContext, label: LabelSet, resolved: Resolved, *, counted: bool = True
) -> LabelSet:
    """`label` as `resolved` stores it: its items as an item set, under the id that set is
    stored as (`item_set_for`, read once per call for the same items, `one_call`; for a dry
    run, which reads nothing more, its first id), and in place of every kept entry it holds
    (one a revision carries over from the version it replaces), its own: a kept write's
    person's, a withheld write's writer identity's. 422 `per_item_label_over_limit` past
    `kept_label_max_items`, counted by writer kind unless the write is a dry run or not
    `counted` (one no per-item read of its own settled, `_carried_over`). Nothing is
    stored here: `record_write` stores the item set, once the write is settled over the
    version it revises."""
    if resolved.outcome == "none":
        return label
    if resolved.outcome == "refused":
        if counted and not ctx.dry_run:
            metrics.count_write_derived_from_mirror(resolved.outcome, label.writer_kind)
        raise PerItemLabelOverLimitError(cause="kept_limit")
    entries = {e for e in label.entries if not label_scope.is_kept_entry(e)}
    if resolved.outcome == "kept":
        entries.add(label_scope.kept_entry(resolved.person))
    elif resolved.outcome == "withheld":
        entries.add(label_scope.kept_entry(_writer_identity(ctx)))
    items = resolved.items
    if ctx.dry_run:
        set_id = label_scope.item_set_id(items)
    else:
        set_id = await _once(("item_set", ctx.org, items), lambda: item_set_for(ctx.org, items))
    return dataclasses.replace(
        label,
        entries=tuple(sorted(entries)),
        items=items,
        item_set_id=set_id,
        resolved=resolved,
    )


def _writer_identity(ctx: WriteContext) -> str:
    """The writer identity a withheld write is kept for: the one its request's item reads
    are recorded under (`run_reads.writer_key`)."""
    return run_reads.writer_key(ctx.principal, ctx.auth).removeprefix(WRITER_KEY_PREFIX)


# --- Task and run board lines ----------------------------------------------------------------

LINE_KEPT_FOR_ANOTHER_TEXT: Final = (
    "This text would join text that this write leaves in place and you cannot read, so "
    "nothing was stored. Replace every text field of the line in one write, or ask that "
    "text's author to."
)
LINE_ITEMS_GONE_TEXT: Final = (
    "This text would join text this write leaves in place, which drew on restricted items "
    "since removed, so nothing was stored. Replace every text field of the line in one write."
)
# What the answer of a write that drew on no item says of the line kept for another
# identity that its text joined: it names no holder.
LINE_HELD_MESSAGE: Final = (
    "Stored with text another author kept private, which this write left in place: only "
    "that author reads the line."
)


@dataclass(frozen=True, slots=True)
class Line:
    """The per-item outcome a task or run board line is stored with: its item set (0 for
    none) and the one identity that reads its text ('' for every reader its items admit),
    with the label the answer reports (None when the write drew on no item), or, for a
    write that drew on none over a stored line, how the answer describes the line its text
    joined (`left`)."""

    item_set_id: int = 0
    kept_person: str = ""
    label: LabelSet | None = None
    left: Withheld | None = None


NO_LINE: Final = Line()


async def line_label(
    ctx: WriteContext,
    *,
    stored: Line = NO_LINE,
    kept_for_another: str = LINE_KEPT_FOR_ANOTHER_TEXT,
    items_gone: str = LINE_ITEMS_GONE_TEXT,
    migration: int = label_scope.LINE_PER_ITEM_MIGRATION,
    for_person: bool = False,
) -> Line:
    """The line a task or run board text write stores: its own outcome (`resolve_outcome`
    over the item reads that attribute it), joined with `stored`, the line of the text the
    write leaves in place (`_joined`), and its item set stored first (`record_items`). A
    write that drew on no item keeps `stored`, which its answer describes (`_left`). 503
    `derivation_pending` when the reads could not be read, `rollout_incomplete` for an
    attributed line before every live build runs `migration` (by default the one that
    serves lines, `label_scope.LINE_PER_ITEM_MIGRATION`) and for a line its run labels
    that read a mirror before every live replica records item entries; 422 past
    `kept_label_max_items`, and, for a line a person must read (`for_person`: a
    question), for a withheld outcome, which only its writer identity reads
    (`cause: label_limit`); 409 `kept_for_another` when its writer does not read
    `stored`'s text and `items_gone` when its items are gone, each saying its keyword's
    message. Each refusal comes before anything is stored."""
    own = await _own_line(ctx, migration, for_person=for_person)
    if own.label is None:
        return _left(ctx, stored)
    if stored.item_set_id:
        line = await _joined(ctx, own, stored, kept_for_another, items_gone)
    else:
        line = own
    if not ctx.dry_run:
        await record_items(ctx.org, cast(LabelSet, line.label))
    return line


async def _joined(
    ctx: WriteContext, own: Line, stored: Line, kept_for_another: str, items_gone: str
) -> Line:
    """`own` joined with `stored`: one line over both item sets, settled as a memory write
    that revises a row carrying `stored`'s items is (`with_revised_items`), its answer
    saying how it was stored. A kept side stays kept for its holder unless the holder asks
    for `labelled`, and the holder must be the writer. A write never joins text it cannot
    read, kept for another holder or labelled with an item whose list does not admit its
    writer, whom a kept join would let read it (409 `kept_for_another`, saying
    `kept_for_another`). 503 when the stored set's items cannot be read; 409
    `items_gone`, saying `items_gone`, when an erasure or a whole purge took one
    (`whole_item_sets`), since no set holds both."""
    held = stored.kept_person
    if held and (
        (own.kept_person and own.kept_person != held)
        or ctx.auth is None
        or not _held_by(ctx.auth, held)
    ):
        raise PreconditionFailedError(kept_for_another, reason="kept_for_another")
    try:
        whole = await whole_item_sets(ctx.org, (stored.item_set_id,))
    except Exception as e:  # any failure: a line whose items are unknown is not joined
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    if (stored_items := whole.get(stored.item_set_id)) is None:
        # No set stores the items that are left beside the write's.
        raise PreconditionFailedError(items_gone, reason="items_gone")
    if not held and not await _caller_admitted(ctx.org, stored_items):
        # Labelled text a list refuses its writer: a join kept for the writer would serve it.
        raise PreconditionFailedError(kept_for_another, reason="kept_for_another")
    label = cast(LabelSet, own.label)
    known = cast(Resolved, label.resolved)
    # The stored text is one its writer reads, so the join is the writer's person's.
    revising = RevisedRow(stored_items, bool(held), held, ctx.target)
    person = known.person or _write_person(ctx, rules.ItemEvidence(), revising)
    resolved = await _resolve(ctx, {*stored_items, *label.items}, person, ctx.requested, revising)
    if resolved.kept_in is not None:
        # A line stays on its task or run row: it is kept as a first write is, not in place
        # of a revised row.
        resolved = dataclasses.replace(resolved, kept_in=(ctx.target, person or ctx.user_id))
    label = await _settled_label(ctx, label, resolved)
    return Line(label.item_set_id, _line_holder(ctx, resolved), label)


async def _item_reads(ctx: WriteContext, p: Principal) -> rules.ItemEvidence:
    """The per-item reads that attribute a write that takes no label from its writer's reads
    (a task or run board line, a conversation turn, a decision, an extracted memory): those
    of its run, of its MCP session's run and writer identity key, and of a bot's token run
    (`item_evidence`). 503 `derivation_pending` when a record cannot be read; 503
    `rollout_incomplete` for a mirror read its run labels while not every live replica
    records item entries."""
    try:
        (read, own_run), token = await asyncio.gather(
            _once(
                ("run", ctx.org, run_reads.request_run(), p.family, False, True),
                lambda: _run_reads(ctx, p, person_reads=False, items=True),
            ),
            _once(
                ("token", ctx.org, p.token_id, ctx.audience, True),
                lambda: _token_reads(ctx, p, items=True),
            ),
        )
        found = await item_evidence(ctx, read, token)
        if not found.recorded and (token.mirror_reads or (own_run and read.mirror_reads)):
            # Until every live replica records item entries a mirror read may have none: a
            # write its run labels waits for them, as a memory write does (`rules.compute`).
            if p.rule == "bot" or await _labels_person_writes(ctx):
                raise machines.rollout_refusal()
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    return found


async def item_reads_for_write(ctx: WriteContext) -> rules.ItemEvidence:
    """The per-item reads that attribute the bound request's write, read as for a write
    that takes no label from its writer's reads (`_item_reads`, which raises as it does),
    refused or held as that write's label is (`_attributed`): 422 `label_too_wide` (cause
    `reads`) for more reads than one read holds, then 503 `derivation_pending` as
    `resolve_outcome` holds the write (`_hold`); none with auth off."""
    p = ctx.principal
    if p is None:
        return rules.ItemEvidence()
    found = await _item_reads(ctx, p)
    if found.truncated:
        raise _too_many_reads()
    await _hold(ctx, found)
    return found


async def _items_label(ctx: WriteContext, p: Principal) -> LabelSet:
    """The label of a write that takes no label from its writer's reads (`per_item_only`):
    what the per-item reads that attribute it settle (`_attributed`), and nothing else."""
    found = await _item_reads(ctx, p)
    return await _attributed(ctx, LabelSet((), (), p.rule, p.kind), found)


@dataclass(frozen=True, slots=True)
class Attribution:
    """What the per-item reads that attribute a `per_item_only` write make of each of its
    rows (`attribution_of`): the label it stores, and the user it is stored under, its
    person's for a row kept for them, else the request's."""

    label: LabelSet
    user_id: str

    @property
    def apart(self) -> bool:
        """Whether each row is stored apart from the target, in its derived shadow."""
        return self.label.stored_apart


async def attribution_of(ctx: WriteContext) -> Attribution:
    """The label each row of the bound request's write of a `per_item_only` op stores, as
    the per-item reads that attribute the write settle it (`label_for_write`), and the user
    it stores the rows under: for rows kept for a person, that person's login handle
    (`person_user`), which the label's `kept_in` then names (`stored_under`), else the
    request's. Computed before anything is written, so the call refuses there as each
    row's write would: 503 `derivation_pending` while those reads are not all recorded or
    cannot be read, 503 `rollout_incomplete` before `per_item_ready`, 422 `label_too_wide`
    (cause `reads`) for more reads than one read holds, 422 `per_item_label_over_limit`
    past `kept_label_max_items` and 422 `person_entry_user` for rows kept for a person the
    request's `user_id` does not name. Inside `one_call`, each row's label reuses its reads
    and outcome. Nothing apart with auth off."""
    label = await label_for_write(ctx, Declared())
    person = await person_user(ctx, label, ctx.user_id)
    if not person:
        return Attribution(label, ctx.user_id)
    return Attribution(stored_under(label, person), person)


async def _own_line(ctx: WriteContext, migration: int, *, for_person: bool) -> Line:
    """`line_label`'s outcome of the write itself, with no stored line."""
    label = await _own_items(ctx, migration, for_person=for_person)
    if label is None:
        return NO_LINE
    return Line(label.item_set_id, _line_holder(ctx, cast(Resolved, label.resolved)), label)


async def _own_items(ctx: WriteContext, gate: int, *, for_person: bool = False) -> LabelSet | None:
    """The label of a write settled by its own per-item reads alone (`resolve_outcome` over
    `_item_reads`), with no namespace entry: None when no item attributes it or with auth
    off. An attributed write waits for every live build to run the migration `gate`, past
    which it reads such a row (503 `rollout_incomplete`); a write a person must read
    (`for_person`) refuses a withheld outcome, which only its writer identity reads (422
    `per_item_label_over_limit`, cause `label_limit`). Raises as `_item_reads` does, 422
    `label_too_wide` (cause `reads`) for more reads than one read holds, and 422
    `per_item_label_over_limit` past `kept_label_max_items`."""
    p = ctx.principal
    if p is None:
        return None
    found = await _item_reads(ctx, p)
    if found.truncated:
        raise _too_many_reads()
    resolved = await resolve_outcome(ctx, found, requested=ctx.requested)
    if resolved.outcome == "none":
        return None
    if resolved.outcome != "refused":
        await machines.require_fleet_cached(gate)
    if for_person and resolved.outcome == "withheld":
        if not ctx.dry_run:
            metrics.count_write_derived_from_mirror("refused", p.kind)
        raise PerItemLabelOverLimitError(cause="label_limit")
    return await _settled_label(ctx, LabelSet((), (), p.rule, p.kind), resolved)


# --- Conversation turns -----------------------------------------------------------------------

TURN_MARKED_TEXT: Final = (
    "This request served a restricted item whose read is not recorded yet, so the readers "
    "of this turn are unknown; nothing was stored. Retry."
)


async def turn_label(ctx: WriteContext) -> LabelSet | None:
    """The label a conversation turn is stored with: its per-item outcome alone
    (`_own_items`), since a turn takes no entry for the namespaces its writer read; None
    for a turn no item attributes, which is stored in its thread's namespace. A kept turn
    carries its person's kept entry and a withheld one its writer identity's; either, and
    a labelled one, carries the items as an item set and is stored in its target's derived
    shadow (`store_namespace`) once every live build holds turns there
    (`label_scope.TURN_PER_ITEM_MIGRATION`). A request that served an item itself
    (`request_work.mirror_marked`) and whose reads attribute nothing is refused 503
    `derivation_pending`: the item's read is not recorded yet, and the turn would be
    stored for every reader of the thread. A kept turn's answer offers no
    `publish_in_dashboard`: no dashboard page lists a turn, and no declassification lifts
    one (`declassify.NOT_REWRITTEN`). Raises as `_own_items` does."""
    label = await _own_items(ctx, label_scope.TURN_PER_ITEM_MIGRATION)
    if label is None:
        if ctx.principal is not None and request_work.mirror_marked():
            raise DerivationPendingError(TURN_MARKED_TEXT)
        return None
    resolved = label.resolved
    if resolved is None or "publish_in_dashboard" not in resolved.routes:
        return label
    routes = tuple(r for r in resolved.routes if r != "publish_in_dashboard")
    return dataclasses.replace(label, resolved=dataclasses.replace(resolved, routes=routes))


def _left(ctx: WriteContext, stored: Line) -> Line:
    """`stored`, which a write that drew on no item keeps for the text it writes, with how
    its answer describes it: stored for the readers its items admit; kept in the writer's
    own scope, or withheld for its writer identity (a line keeps no reason: a kept one
    answers the general one); or kept for another identity, which it does not name.
    Nothing for no line, or with auth off."""
    held = stored.kept_person
    if not stored.item_set_id or ctx.auth is None:
        return dataclasses.replace(stored, label=None, left=None)
    if not held:
        left = Withheld(
            reason="derived_from_mirror",
            message=WITHHELD_MESSAGES[("labelled", "derived_from_mirror")],
        )
    elif not _held_by(ctx.auth, held):
        left = Withheld(reason="derived_from_mirror", message=LINE_HELD_MESSAGE)
    elif run_reads.person_read_as(ctx.auth).lower() == held:
        left = Withheld(
            reason="derived_from_mirror",
            message=WITHHELD_MESSAGES[("kept", "derived_from_mirror")],
            kept_in=KeptIn(namespace=ctx.target, user_id=held),
        )
    else:
        left = Withheld(
            reason="per_item_label_too_wide",
            message=WITHHELD_MESSAGES[("withheld", "per_item_label_too_wide")],
            kept_in=KeptIn(namespace=ctx.target, user_id=ctx.user_id),
        )
    return dataclasses.replace(stored, label=None, left=left)


def _line_holder(ctx: WriteContext, resolved: Resolved) -> str:
    """The one identity that reads the text of a line settled as `resolved`: its person
    when kept, its writer identity when withheld, '' when labelled."""
    if resolved.outcome == "kept":
        return resolved.person
    return _writer_identity(ctx) if resolved.outcome == "withheld" else ""


def line_holders() -> tuple[str, ...] | None:
    """The identities the bound request holds a kept line by (`_holders`); None with auth
    off, when every request holds every line, and none for a request with no auth."""
    if not settings.auth_actually_required():
        return None
    from server.auth.context import current_auth

    auth = current_auth()
    return () if auth is None else _holders(auth)


def holds_line(kept_person: str) -> bool:
    """Whether the bound request reads the text of a line kept for `kept_person`: a line
    kept for no one, one kept for an identity it holds the line by (`line_holders`), and
    every line with auth off."""
    if not kept_person:
        return True
    held = line_holders()
    return held is None or kept_person in held


def _held_by(auth: AuthInfo, kept_person: str) -> bool:
    """Whether `auth` is the holder of a line kept for `kept_person` (`_holders`)."""
    return kept_person in _holders(auth)


def _holders(auth: AuthInfo) -> tuple[str, ...]:
    """The identities `auth` holds a kept line by: its person (lower-cased, as a kept line
    stores it) and its writer identity."""
    person = run_reads.person_read_as(auth).lower()
    writer = run_reads.writer_key(run_reads.principal(auth), auth).removeprefix(WRITER_KEY_PREFIX)
    return tuple(i for i in (person, writer) if i)


def request_person() -> str:
    """The person the bound request reads as, lower-cased; '' for none."""
    return _reader()[0]


async def revised_row(org: str, row: Any) -> RevisedRow:
    """The row a write revises, as its outcome reads it: the items its label set carries,
    whether its label holds a kept entry and that entry's person, and its target. A row
    of a shadow whose label set or item set cannot be read refuses the write (503
    `derivation_pending`), so a revision never drops the items of what it revises."""
    return (await revised_with_set(org, row))[0]


async def revised_with_set(org: str, row: Any) -> tuple[RevisedRow, int]:
    """`revised_row`, with the id of the item set the row's label carries (0 for none)."""
    namespace = str(rules.column(row, "namespace") or "")
    entries = rules.row_label(row)[0]
    label_set = int(rules.column(row, "label_set_id") or 0)
    item_set = 0
    items: tuple[ItemRef, ...] = ()
    if naming.is_shadow(namespace) and label_set:
        try:
            item_set, items = await items_of_set(org, namespace, label_set)
        except Exception as e:  # any failure: a revision whose items are unknown is not stored
            raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    home = naming.target_of(namespace) if namespace else ""
    kept = any(label_scope.is_kept_entry(e) for e in entries)
    revised = RevisedRow(items=items, kept=kept, person=rules.kept_person(entries), home=home)
    return revised, item_set


async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[ItemRef, ...]]:
    """The item set the label set `label_set` of `shadow` carries and its items
    (`items_of_sets`)."""
    return (await items_of_sets(org, [(shadow, label_set)]))[(shadow, label_set)]


async def items_of_sets(
    org: str, wanted: Collection[tuple[str, int]]
) -> dict[tuple[str, int], tuple[int, tuple[ItemRef, ...]]]:
    """For each (shadow, label set) of `wanted`, the item set that label set carries (0
    for none) and its items as the label set counts them (`namespace_labels.as_counted`):
    a set that lost an item to an erasure of its mirror keeps the retired marker, so a
    label rebuilt from it is read by nobody, as the row it came from is. A set the shadows'
    loaded sets lack (one of a shadow past `namespace_labels.SETS_READ_MAX`, or one stored
    since this process loaded its shadow, whose copy is then dropped) is read by its key
    (`label_sets.items_carried`), then every item set in one read
    (`namespace_labels.item_sets`). LabelStateUnavailable when a label set is not found;
    raises what a read raises."""
    pairs = set(wanted)
    if not pairs:
        return {}
    sets = await namespace_labels.shadow_sets(org, {shadow for shadow, _ in pairs})
    carried = {
        (shadow, s.label_set_id): (s.item_set_id, s.item_count)
        for shadow, held in sets.items()
        for s in held.sets
        if (shadow, s.label_set_id) in pairs
    }
    if missing := pairs - carried.keys():
        for shadow in {shadow for shadow, _ in missing if not sets[shadow].capped}:
            namespace_labels.drop_shadow_sets(org, shadow)
        carried |= await (label_sets_pg if pg.enabled() else label_sets).items_carried(org, missing)
        if missing - carried.keys():
            raise LabelStateUnavailable()
    found = await namespace_labels.item_sets(org, {i for i, _ in carried.values()})
    return {
        pair: (item_set, namespace_labels.as_counted(found[item_set], count) if item_set else ())
        for pair, (item_set, count) in carried.items()
    }


@overload
async def with_revised_items(
    org: str,
    label: LabelSet,
    served: Any,
    *,
    ctx: WriteContext | None,
    carried: LabelSet | None = None,
) -> LabelSet: ...


@overload
async def with_revised_items(
    org: str,
    label: LabelSet | None,
    served: Any,
    *,
    ctx: WriteContext | None,
    carried: LabelSet | None = None,
) -> LabelSet | None: ...


async def with_revised_items(
    org: str,
    label: LabelSet | None,
    served: Any,
    *,
    ctx: WriteContext | None,
    carried: LabelSet | None = None,
) -> LabelSet | None:
    """The label a keyed write stores over the version it is served (`served`), once its
    own label and that version's are joined (`rules.stored_label`): the version's items
    added to the write's, and the outcome settled again over both (`resolve_outcome` with
    the row it revises), so a revision never serves what it revises to a reader that
    version's items refuse, and keeps the version's kept entry only when it is kept again.
    A write that computed no label (a server-internal one, `ctx` None) keeps the
    version's label and items as they are. A write that carries a stored row's label as it
    is (`carried`, memory.move's source's) keeps that label's outcome (`_carried_over`). A
    write over no version, or over one that carries no item, is unchanged."""
    if served is None:
        return label
    revising, item_set = await revised_with_set(org, served)
    if not revising.items:
        return label
    if ctx is None or label is None:
        entries, removed = rules.row_label(served)
        base = label or LabelSet(
            entries, removed, rules.NOT_COMPUTED, rules.NOT_COMPUTED, checked=False
        )
        return dataclasses.replace(base, items=revising.items, item_set_id=item_set)
    if carried is not None:
        return await _carried_over(ctx, label, carried, revising)
    known = label.resolved
    items = {*(known.items if known is not None else ()), *revising.items}
    person = (known.person if known is not None else "") or _write_person(
        ctx, rules.ItemEvidence(), revising
    )
    resolved = await _resolve(ctx, items, person, ctx.requested, revising)
    return await _settled_label(ctx, label, resolved)


async def _carried_over(
    ctx: WriteContext, label: LabelSet, carried: LabelSet, revising: RevisedRow
) -> LabelSet:
    """`label`, a stored label the write carries (`carried`) joined with that of a version
    it revises whose label carries items, settled over both their items with the outcome
    `carried` was stored with, never the writer's: kept for its person when it holds a kept
    entry, labelled otherwise. 422 when that outcome cannot be kept as it was, where the
    row would hold another kept entry than `carried` or none in place of it: it would be
    served to readers `carried` does not admit, or kept from those it does
    (`CARRIED_OUTCOME_TEXT`). No per-item read of the write settled it, so its outcome is
    not counted (`record_carried`). Nothing is stored here."""
    requested: Outcome = "kept" if is_kept(carried) else "labelled"
    items = {*label.items, *revising.items}
    resolved = await _resolve(ctx, items, carried.person, requested, revising)
    settled = await _settled_label(ctx, label, resolved, counted=False)
    if _kept_entries(settled.entries) != _kept_entries(carried.entries):
        raise ValidationError(CARRIED_OUTCOME_TEXT)
    return settled


def refuse_renamed_readers(
    label: LabelSet | None, user_id: str, renamed: RowLabel, renamed_user: str
) -> None:
    """Refuse memory.move's new text, stored with `label` under `user_id`, where it is not
    read as the row it renames, labelled `renamed` under `renamed_user`: stored under
    another user (a person's entry files it under that person), or with other kept entries
    (kept for its person or withheld for its writer, or shared where that row is kept).
    memory.set stores a kept row beside the version every other reader reads, never in
    place of it, and a row of another user is another identity's, while the move retires
    the renamed row for it, so every other reader would lose the fact at both keys. A
    person entry alone changes neither: a row under that person's user that gains one,
    as a bot reading for them labels it, is stored in place of the row as memory.set over
    its key stores it. 422 `renamed_readers` (`RENAMED_READERS_TEXT`), as a move without a
    value is refused another outcome than its row's (`_carried_over`); nothing is stored."""
    if not same_readers(label, user_id, renamed, renamed_user):
        raise ValidationError(RENAMED_READERS_TEXT, reason=RENAMED_READERS)


def same_readers(
    label: LabelSet | None, user_id: str, renamed: RowLabel, renamed_user: str
) -> bool:
    """Whether a row stored with `label` under `user_id`, in place of the row labelled
    `renamed` under `renamed_user` (a move's, a revision's), keeps that row's side: the
    user it is filed under and its kept entries, a person's or a writer identity's, which
    decide whether it is kept for someone or read as the shared version. The rest of
    `label` is not compared: the namespace entries, the items and a person entry
    (`user:<person>/<family>`) joined to it only narrow who among those readers is served
    it, as any label does, and a person entry alone changes neither the user nor the kept
    entries under that person's user (`refuse_renamed_readers`)."""
    entries = label.entries if label is not None else ()
    return user_id == renamed_user and _kept_entries(entries) == _kept_entries(renamed[0])


def _kept_entries(entries: Iterable[str]) -> frozenset[str]:
    """The kept entries of `entries`: a person's or a writer identity's."""
    return frozenset(e for e in entries if label_scope.is_kept_entry(e))


def is_kept(label: LabelSet | None) -> bool:
    """Whether a row of `label` is a kept one (`label_scope.holds_kept`). Such a row leaves
    the shared version of its key as it was."""
    return label is not None and label_scope.holds_kept(label.entries)


async def retire_narrowed_links(
    row: Mapping[str, Any], served: Any, head: Any = None, *, items: Collection[ItemRef] = ()
) -> bool | None:
    """Retire the links `row`, a version a write stores in the derived shadow, would read
    under its key and id (`apart_turns.retire_links`) when it reads them for more readers
    than a version it is written over there (`_retiring`), and return that judgement, which
    the retirement once the row is sent takes (`retire_narrowed_links_landed`). `items`:
    those of `row`'s label, whose label set may not be stored yet. Called right before the
    row is written: a retirement that fails raises with the row unwritten, and so does a
    read of the heads it is judged by or of their items."""
    hidden = await _retiring(row, served, head, items)
    if hidden is not None:
        with privately(hidden):
            await apart_turns.retire_links(
                str(row["org"]),
                str(row["namespace"]),
                str(row["memory_key"]),
                str(row["memory_id"]),
            )
    return hidden


async def retire_narrowed_links_landed(
    row: Mapping[str, Any], hidden: bool | None, *, confirmed: bool, op: str
) -> None:
    """`retire_narrowed_links` again once the row's write was sent, answered or not, for a
    capture's link written between the two (`evidence.unlink_moved`), by the judgement
    that one returned (`hidden`, None for none): `retire_landed_rows`, which records a
    failure for repair under `op`, and does so too when the write is not `confirmed` in.
    Nothing is read again before it."""
    if hidden is None:
        return
    with privately(hidden):
        await retire_landed_rows([row], op=op, confirmed=confirmed)


async def _retiring(
    row: Mapping[str, Any], served: Any, head: Any, items: Collection[ItemRef]
) -> bool | None:
    """Whether a write of `row` retires its links in the derived shadow, and over what:
    None for no retirement, False over the version the write is `served`, True over the
    heads it lands among alone, versions the request may not be served. Either version, of
    `row`'s id in the shadow, holds a kept entry `row` drops (`rules.drops_kept`), a
    deleted head too, whose label columns its tombstone carries; or `row`, carrying the id
    of the version it is served, lands where that version is not (`landings_wider`): on a
    deleted head there at its identity, a live one whose label it reads wider, or one that
    holds another id, or on no head there, and then wider than every live head of its id
    under its key at the other identities there, or none. A keyed write stores the union of
    the served label, so only a writer under the other name leaves such a head: a put-back
    writer that tombstoned the shadow version (`namespace.rollback`, `namespace.restore`, a
    copy rule's copy into the target), whose links stayed; and a restore that wrote the id
    at another agent, or filed it under its person, leaves its heads at another identity.
    The turns those links name were read under such a head's label, and a read judges them
    by the label of the version whose link it follows. A row stored in the target reads no
    link of the shadow, so a version it leaves keeps its links. The heads and items it
    reads, which depend on versions the request may not be served, are read as private
    work (`privately`)."""
    shadow = str(row.get("namespace") or "")
    memory_id = str(row.get("memory_id") or "")
    if not naming.is_shadow(shadow):
        return None

    def here(version: Any) -> bool:
        return version is not None and str(rules.column(version, "namespace")) == shadow

    def drops(version: Any) -> bool:
        return (
            here(version)
            and str(rules.column(version, "memory_id")) == memory_id
            and rules.drops_kept(version, row)
        )

    if drops(served):
        return False
    if drops(head):
        return True
    carried = served is not None and str(rules.column(served, "memory_id")) == memory_id
    if not carried or (here(head) and _same_version(head, served)):
        return None
    set_id = int(row.get("label_set_id") or 0)
    with privately(True):
        (wider,) = await landings_wider(
            [(head if here(head) else None, row)],
            items={set_id: tuple(items)} if set_id else None,
        )
    return True if wider else None


def _same_version(a: Any, b: Any) -> bool:
    return all(
        str(rules.column(a, c)) == str(rules.column(b, c))
        for c in ("namespace", "memory_id", "version")
    )


@contextmanager
def privately(hidden: bool) -> Iterator[None]:
    """The block a retirement, or a read or judgement of heads it depends on, runs in,
    under the op's name (`op_named`): as private work when it is over a version the
    request may not be served, so the request's counted work and ledger row do not tell
    that the version is there; its log lines follow the block."""
    with private_work(logs_after=True) if hidden else nullcontext(), op_named():
        yield


async def links_wider(
    pairs: Sequence[tuple[Any, Mapping[str, Any]]],
    *,
    items: Mapping[int, Collection[ItemRef]] | None = None,
) -> list[bool]:
    """For each (head, row) of `pairs`, whether `row`, a version a write stores in a
    derived shadow over `head`, there, may serve its id's links to readers the turns they
    name were not read for (`rules.reads_links_wider`). The items of the two label sets are
    read where their entries and removals leave it open (`rules.items_asked`), from the
    label sets of `row`'s shadow (`items_of_sets`); `items` holds those of a label set not
    stored yet, by its id: a write's own. Raises what that read raises,
    LabelStateUnavailable for a label set not found, before anything is written."""
    known: dict[int, Collection[ItemRef]] = dict(items or {})
    wanted: dict[str, set[tuple[str, int]]] = {}
    for head, row in pairs:
        if not rules.items_asked(head, row):
            continue
        org, shadow = str(rules.column(row, "org")), str(rules.column(row, "namespace"))
        for version in (head, row):
            set_id = int(rules.column(version, "label_set_id", 0) or 0)
            if set_id and set_id not in known:
                wanted.setdefault(org, set()).add((shadow, set_id))
    for org, sets in sorted(wanted.items()):
        found = await items_of_sets(org, sets)
        known |= {set_id: held for (_, set_id), (_, held) in found.items()}
    return [rules.reads_links_wider(head, row, known) for head, row in pairs]


async def landings_wider(
    pairs: Sequence[tuple[Any, Mapping[str, Any]]],
    *,
    items: Mapping[int, Collection[ItemRef]] | None = None,
    ch: Any = None,
) -> list[bool]:
    """For each (head, row) of `pairs`, `row` a version a writer stores in a derived shadow
    under an id it carries and `head` the version at its identity there, a deleted one
    too, or None for none: whether its links may reach readers the turns they name were
    not read for. Over a head, by that head; over none, by the heads of its id under its
    key there at the other identities (`heads_under_keys`, one read for every such row);
    each as `links_wider_than_heads` judges them. No key is held on the heads read: a
    capture that revises one of them under a label admitting fewer readers after this
    read and links a turn keeps that link when its recheck (`evidence.unlink_moved`) runs
    before the row lands, and a head deleted after this read still counts as live."""
    found = iter(await heads_under_keys([row for head, row in pairs if head is None], ch=ch))
    landings = [(row, [head] if head is not None else next(found)) for head, row in pairs]
    return await links_wider_than_heads(landings, items=items)


async def links_wider_than_heads(
    landings: Sequence[tuple[Mapping[str, Any], Sequence[Any]]],
    *,
    items: Mapping[int, Collection[ItemRef]] | None = None,
) -> list[bool]:
    """For each (row, heads) of `landings`, `row` a version a writer stores in a derived
    shadow and `heads` the heads of its id there it is judged by, deleted ones too:
    whether its links may reach readers the turns they name were not read for. A link
    names a key and an id, not an identity, so each head of its id under its key reads
    them. A link this build writes stands only while no such head, a deleted one too,
    reads it wider than the label its turn was read under: the capture's recheck retires
    it otherwise (`evidence.unlink_moved`), and every writer retires it before storing a
    head that reads it wider. So the row keeps them only beside a live head it reads them
    no wider than (`links_wider`, one read of items for them all), whose readers it adds
    none to. A deleted head serves no reader, and one an older build stored may read them
    wider than their turns' label (the rolling-upgrade rule on a link of a fact stored
    apart), so it keeps nothing. With no live head, as where the memory retention window
    removed a key's versions and left its links and turns, which no window reaches, or a
    write gave the key another id, the row reads them wider. A head of another id reads
    them wider too (`links_wider`)."""
    live = [[h for h in heads if rules.column(h, "tombstoned_at") is None] for _, heads in landings]
    pairs = [(head, row) for (row, _), heads in zip(landings, live, strict=True) for head in heads]
    judged = iter(await links_wider(pairs, items=items))
    return [all([next(judged) for _ in heads]) for heads in live]


async def heads_of_ids(
    rows: Sequence[Mapping[str, Any]], *, ch: Any = None
) -> dict[tuple[str, str, str], list[Any]]:
    """Every head of the ids of `rows`, versions writers store in derived shadows, in the
    namespace each is stored in, at every identity and key, deleted ones too, by (org,
    namespace, id): one read per namespace (`heads_of_ids_for_write`), from the authority,
    on ClickHouse with sequential consistency and the decision settings."""
    import server.memory.store as store

    groups: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        groups.setdefault((str(row["org"]), str(row["namespace"])), set()).add(
            str(row["memory_id"])
        )
    found: dict[tuple[str, str, str], list[Any]] = {}
    with sequential_reads(), decision_reads():
        for (org, namespace), ids in sorted(groups.items()):
            held = await store.heads_of_ids_for_write(
                org, namespace, sorted(ids), ch=ch, strong=True, include_tombstoned=True
            )
            found |= {(org, namespace, mid): heads for mid, heads in held.items()}
    return found


async def heads_under_keys(rows: Sequence[Mapping[str, Any]], *, ch: Any = None) -> list[list[Any]]:
    """For each of `rows`, the heads of its id under its key where it is stored, at every
    identity, deleted ones too (`heads_of_ids`)."""
    if not rows:
        return []
    found = await heads_of_ids(rows, ch=ch)
    return [
        [
            head
            for head in found.get((str(r["org"]), str(r["namespace"]), str(r["memory_id"])), [])
            if str(rules.column(head, "memory_key")) == str(r["memory_key"])
        ]
        for r in rows
    ]


# The failure recorded for a write sent and not confirmed in: its row may land after the
# retirement that followed it.
UNCONFIRMED = "the write was sent and not confirmed in"


async def retire_landed_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    op: str,
    confirmed: bool,
    only: Collection[str] | None = None,
    ch: Any = None,
) -> None:
    """The second retirement of a write that stores `rows`, memory versions, in a derived
    shadow under labels admitting more readers (`apart_turns.retire_links_of`, one call
    per shadow): run once the write was sent, answered or not, whatever the steps after it
    did, for a capture's link written since the retirement before the insert. With `only`,
    evidence ids, the links to those turns alone, for a writer that wrote those links. The
    rows may be in, so a retirement that fails does not fail the write: it is recorded for
    the repair loop (`projection_failures.LINKS_RETIRE`, under `op`), which retires the
    rows' links again, every one written by the bound it records. A write not `confirmed`
    in is recorded too, after a retirement that ran: its rows may land later, past a
    capture's recheck, and the repair retires the links written until that bound."""
    for (org, shadow), group in _by_shadow(rows).items():
        try:
            await apart_turns.retire_links_of(
                org,
                shadow,
                [(str(r["memory_key"]), str(r["memory_id"])) for r in group],
                only=only,
                ch=ch,
            )
        except Exception as e:  # noqa: BLE001 — the rows may be in; the repair retires their links
            log.warning("retirement of links once a write was sent failed (repaired): %s", e)
            await _record_unretired(group, op=op, error=e, ch=ch)
            continue
        if not confirmed:
            await _record_unretired(group, op=op, error=UNCONFIRMED, ch=ch)


def _by_shadow(
    rows: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        groups.setdefault((str(row["org"]), str(row["namespace"])), []).append(row)
    return groups


@dataclass
class Landing:
    """What the write `links_retired` surrounds reports of its rows: `send` right before
    its insert or commit is sent, from which they may be in, and `confirm` once they are
    confirmed in. `retired` holds the tombstones the retirement before the block wrote
    (`apart_turns.retire_links_of`), for a writer that gives the links back when its write
    landed nothing (`apart_turns.restore_turn_links`)."""

    sent: bool = False
    confirmed: bool = False
    retired: list[dict[str, Any]] = field(default_factory=list)

    def send(self) -> None:
        self.sent = True

    def confirm(self) -> None:
        self.sent = self.confirmed = True


@asynccontextmanager
async def links_retired(
    rows: Sequence[Mapping[str, Any]], *, op: str, ch: Any = None
) -> AsyncIterator[Landing]:
    """Around the one write of `rows`, memory versions a writer stores in a derived shadow
    under labels that may admit more readers than the versions they replace there: a
    declassification's, or a stored version put back (`links_wider`). The rows' links to
    turns stored there are retired before the block (`apart_turns.retire_links_of`), where
    a retirement that fails raises with nothing written, and again once it ends, if its
    write was sent (`retire_landed_rows`), for a capture's link written between the two.
    The block reports its write to the `Landing` it is given. A Postgres commit that raised
    wrote nothing, unless its answer was lost (`high_fence.may_have_landed`), so a write
    refused there is not sent; a ClickHouse insert is sent from inside its fences, past
    every refusal. A write refused before it was sent records nothing. The retirements
    depend on the label of a version the request may not be served, so they run as
    private work under the op's name (`privately`)."""
    from server.memory.app.high_fence import may_have_landed

    landing = Landing()
    with privately(True):
        for (org, shadow), group in _by_shadow(rows).items():
            landing.retired += await apart_turns.retire_links_of(
                org, shadow, [(str(r["memory_key"]), str(r["memory_id"])) for r in group], ch=ch
            )
    try:
        yield landing
    except BaseException as e:
        if pg.enabled() and not landing.confirmed and not may_have_landed(e):
            landing.sent = False
        raise
    finally:
        if landing.sent and rows:
            with privately(True):
                await retire_landed_rows(rows, op=op, confirmed=landing.confirmed, ch=ch)


async def _record_unretired(
    rows: Sequence[Mapping[str, Any]], *, op: str, error: BaseException | str, ch: Any
) -> None:
    """The `LINKS_RETIRE` failures of a retirement `retire_landed_rows` could not run, or
    ran before its rows may land, one per identity of the shadow the rows are stored
    under, naming their keys and ids, and its bound: this clock's time, by which the links
    its repair retires were written (`through`)."""
    from server.memory.app.projection_failures import LINKS_RETIRE, record_projection_failure

    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        groups.setdefault((str(row.get("agent") or ""), str(row.get("user_id") or "")), []).append(
            row
        )
    through = naive_utc_now().isoformat()
    for (agent, user_id), group in sorted(groups.items()):
        memory_ids = [str(r["memory_id"]) for r in group]
        try:
            await record_projection_failure(
                org=str(group[0]["org"]),
                namespace=str(group[0]["namespace"]),
                agent=agent,
                projection=LINKS_RETIRE,
                source_operation=op,
                source_resource_id=memory_ids[0],
                memory_keys=[str(r["memory_key"]) for r in group],
                error=error,
                payload={"memory_ids": memory_ids, "through": through},
                user_id=user_id,
                ch=ch,
            )
        except Exception as e:  # noqa: BLE001 — the rows are stored; nothing else can record it
            log.error("projection failure log failed for %s: %s", LINKS_RETIRE, e)


async def kept_user(ctx: WriteContext | None, label: LabelSet | None, user_id: str) -> str | None:
    """The login handle a row of `label` moves to when it is kept for its person and would
    be stored under another user (`user_id`): settled kept over a version stored for the
    whole target (`with_revised_items`), it is the person's own version beside that one,
    never a replacement of it. None when it stays where it is: a write the server makes
    (`ctx` None), and a row that is not a person's kept one. Raises as `person_user`
    does."""
    if ctx is None or label is None or not label.person or not is_kept(label):
        return None
    handle = await person_user(ctx, label, user_id)
    return None if handle.lower() == user_id.lower() else handle


def over_other_side(pair: Pair[Any], head: Any, *, kept: bool) -> bool:
    """Whether a keyed write's row, a kept one when `kept`, would land on the live `head`
    of `pair` under its name and identity, one row key, and rewrite a version it does not
    revise: a kept row over the shared version, and any row over a kept version other
    than the request's own (`pair.kept`), or over its own one when the row is not kept
    and the request is served, or compared against, the shared version (`pair.served`).
    A request's own kept version takes its kept revision and the labelled one of a
    request served it. A deleted `head` is none: a memory row's deletion is its
    `tombstoned_at`, a document's its `superseded_at`."""
    if head is None or any(
        rules.column(head, deleted) is not None for deleted in ("tombstoned_at", "superseded_at")
    ):
        return False
    if pair.kept_version(head):
        return not (head is pair.kept and (kept or head is pair.served))
    return kept


def refuse_over_other_side(
    pair: Pair[Any], head: Any, label: LabelSet | None, *, document: bool = False
) -> None:
    """Refuse a keyed write of `label` whose row would rewrite the live `head`, a version
    it does not revise (`over_other_side`). Nothing is stored, and each version stays as
    it was. The refusal is 422 `kept_beside_shared`, or `row_key_held` when the request
    does not read `head` (`Pair.admitted`): that one confirms a version it does not read
    holds the row key, and names nothing else of it. `document` words it for a
    document's address."""
    if not over_other_side(pair, head, kept=is_kept(label)):
        return
    if not pair.admitted((head,)):
        text = DOCUMENT_ROW_KEY_HELD_TEXT if document else ROW_KEY_HELD_TEXT
        raise ValidationError(text, reason="row_key_held")
    text = KEPT_DOCUMENT_BESIDE_SHARED_TEXT if document else KEPT_BESIDE_SHARED_TEXT
    raise ValidationError(text, reason="kept_beside_shared")


def with_shared_unchanged(label: LabelSet | None, shared: Any) -> LabelSet | None:
    """`label` whose kept row's answer names `shared`, the shared version of its key the
    write left as it was (`withheld.shared_unchanged`): its memory id and key. Unchanged
    for any other row, and when there is no shared version."""
    resolved = label.resolved if label is not None else None
    if label is None or resolved is None or resolved.outcome != "kept" or shared is None:
        return label
    ref = (str(rules.column(shared, "memory_id")), str(rules.column(shared, "memory_key")))
    return dataclasses.replace(label, resolved=dataclasses.replace(resolved, shared_unchanged=ref))


def stored_under(label: LabelSet, user_id: str) -> LabelSet:
    """`label` with the `kept_in` of its kept or withheld row naming `user_id`, the user
    the row is stored under when that is fixed only once the label is settled: a person's
    row is stored under their login handle as the directory spells it (`person_user`),
    and a document is one row at its address whatever its user, so a document revision
    kept for its person is that person's."""
    resolved = label.resolved
    if resolved is None or resolved.kept_in is None or resolved.kept_in[1] == user_id:
        return label
    kept_in = (resolved.kept_in[0], user_id)
    return dataclasses.replace(label, resolved=dataclasses.replace(resolved, kept_in=kept_in))


def per_item_fields(label: LabelSet | None) -> dict[str, Any]:
    """A stored row's answer parts of its per-item outcome: `withheld` for a kept or
    withheld row (with `kept_in`), for a labelled row of a writer with no person, and for
    a labelled row whose outside readers cannot be counted; `withheld_from_readers` for a
    labelled row of a person whose items' lists leave readers out. Nothing for a row no
    item attributes, and nothing that names an item to a caller an item's list refuses."""
    resolved = label.resolved if label is not None else None
    if resolved is None or resolved.reason is None:
        return {"withheld": None, "withheld_from_readers": None}
    if resolved.outcome == "labelled" and resolved.person and resolved.outside is not None:
        return {"withheld": None, "withheld_from_readers": resolved.outside or None}
    kept_in = (
        KeptIn(namespace=resolved.kept_in[0], user_id=resolved.kept_in[1])
        if resolved.kept_in is not None
        else None
    )
    named = resolved.items if resolved.names_items else None
    shown = int(settings.write_label_max_items)
    shared = resolved.shared_unchanged
    withheld = Withheld(
        reason=resolved.reason,
        message=WITHHELD_MESSAGES[(resolved.outcome, resolved.reason)],
        kept_in=kept_in,
        ways_forward=[_way(r, resolved) for r in resolved.routes],
        items=None if named is None else [_item_ref(i) for i in named[:shown]],
        items_total=None if named is None else len(named),
        shared_unchanged=(
            None if shared is None else SharedUnchanged(memory_id=shared[0], key=shared[1])
        ),
    )
    return {"withheld": withheld, "withheld_from_readers": None}


def _way(route: Route, resolved: Resolved) -> WayForward:
    if route in _DASHBOARD_ROUTES:
        # The memories of the row's namespace, whose drawer publishes or asks for it.
        home = resolved.kept_in[0] if resolved.kept_in is not None else ""
        return WayForward(route=route, link=f"/memories?{urlencode({'namespace': home})}")
    return WayForward(route=route, change=_ROUTE_CHANGES[route])


def _item_ref(item: ItemRef) -> str:
    """An item as a write names it in `derived_from`."""
    return EvidenceRef("knowledge", item.mirror, item.source_uri).text


def per_item_applied(labels: Iterable[LabelSet | None]) -> list[Applied] | None:
    """The answer's `applied`: set once when a write asked to be kept and was stored
    labelled, its writer having no person; None for a call served as sent."""
    if any(
        label is not None and label.resolved is not None and label.resolved.applied
        for label in labels
    ):
        return [
            Applied(
                field="per_item_outcome", requested="kept", served="labelled", reason="no_person"
            )
        ]
    return None


async def person_user(
    ctx: WriteContext, label: LabelSet, requested: str, *, text: str = PERSON_ENTRY_USER_TEXT
) -> str:
    """The user a write of `label` stores: the person of its person entry, by their login
    handle as the directory spells it, so a user erasure under that handle reaches the row;
    '' when it holds none. Raises 422 `person_entry_user` (`text`) when the request named
    another concrete user, compared in any case; an address is read as the handle the
    directory ties it to. Raises 503 when the directory cannot be read, or its read of the
    person's handle ended at its bound with none (`_stored_handle`): the row is stored
    under no other spelling."""
    person = label.person
    if not person:
        return ""
    handle = await _stored_handle(ctx, person)
    if requested in ("", "-", "*") or requested.lower() == handle.lower():
        return handle
    if "@" in requested and (await aliases.canonical_subject(ctx.org, requested)).lower() == (
        handle.lower()
    ):
        return handle
    raise ValidationError(text, reason="person_entry_user")


async def _stored_handle(ctx: WriteContext, person: str) -> str:
    """The login handle, as the directory stores it, of `person` (lower-cased, as a person
    entry names it): the write's audience's when it names the person, which the request's
    reach resolved already; else the account whose handle it is in any case, verified or
    not, or for an address no handle is, the person it is tied to, read once per call
    (`one_call`). `person` as named when no account is it. Raises 503
    `BACKEND_UNAVAILABLE` where the read of that handle ended at its bound with none that
    is the name (`aliases.TooManySpellings`): the account's handle may be stored past the
    bound, so the write is filed under no other spelling."""
    if rules.is_person_entry(ctx.audience) and rules.person_of(ctx.audience) == person:
        return ctx.audience.removeprefix(PERSON_ENTRY_PREFIX)

    async def directory() -> str:
        try:
            handle = await aliases.account_handle(ctx.org, person)
        except aliases.TooManySpellings as e:
            raise BackendUnavailableError(HANDLE_UNREAD_TEXT) from e
        if handle is None and "@" in person:
            handle = await aliases.canonical_subject(ctx.org, person)
        return handle or person

    return await _once(("handle", ctx.org, person), directory)


def _derivation_fields(op: Operation) -> str:
    """The fields besides `labels` that declare a write's derivation on `op`, as a refusal
    names them: the working-memory writes take no `derived_from`."""
    if "derived_from" in op.input_model.model_fields:
        return "derived_from, derived_from_run"
    return "derived_from_run"


def _refused(out: Refusal, limit: int) -> ValidationError:
    """The 422 a refusal of the label rules answers for a label that cannot be stored: a
    mirror among what it names, or more namespaces than `limit` or more than one person.
    A derivation refusal is a write's to answer (`_derivation_refused`, or pending)."""
    named, names = _listed(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=named
        )
    if out.reason != "label_too_wide":
        raise AssertionError(f"a {out.reason} refusal is no label that cannot be stored")
    if out.cause == "persons":
        return LabelTooWideError(
            LABEL_PERSONS_TEXT.format(names=names),
            namespaces=named,
            limit=1,
            cause=out.cause,
        )
    return LabelTooWideError(
        LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
        namespaces=named,
        limit=limit,
        cause=out.cause,
    )


# Why a kind's or a decision's row is never stored apart, the first sentence of each
# refusal of one (`write._KIND_ROW_APART`, its held forms and its move form,
# `KIND_ROW_SHADOW_TEXT`, `KIND_COPY_APART_TEXT`, `KIND_COPY_OVER_TEXT`).
KIND_ROW_STORED: Final = (
    "A decision's, requirement's, hypothesis's or experiment's row is stored in its "
    "namespace, beside the typed record written with it, which a redaction pairs with the "
    "namespace's versions of the key."
)
# A revision or a restore of a kind's or a decision's row stored in a derived shadow
# (`refuse_kind_row_in_shadow`); a write that would store one there is refused in
# `write._set_fetch_existing`.
KIND_ROW_SHADOW_TEXT: Final = (
    KIND_ROW_STORED + " This row is stored apart from the namespace, under a label, so a "
    "version {op} wrote from it would be stored apart too. Nothing was written. Write the "
    "content again from a call that reads none of the label and is served no labelled "
    "version of the key, or save it with memory.set under a type of no kind and without the "
    "`decision` tag."
)
# memory.amend of such a row: it corrects a past span and keeps the current text, so the
# way out is the current text written where a record pairs with it, then amended there.
KIND_ROW_AMEND_TEXT: Final = (
    KIND_ROW_STORED + " This row is stored apart from the namespace, under a label, so a "
    "correction memory.amend wrote of it would be stored apart too. Nothing was written. "
    "Write the key's current text again from a call that reads none of the label and is "
    "served no labelled version of the key, then amend that."
)
# A copy of a kind's or a decision's row whose label stores it apart
# (`_copied_kind_row`).
KIND_COPY_APART_TEXT: Final = (
    KIND_ROW_STORED + " A copy keeps its source's type and tags, and this copy's label "
    "names namespaces or a person not every reader of the destination reads: {names}. "
    "Nothing was copied. Save the content there with memory.set under a type of no kind "
    "and without the `decision` tag."
)
# A copy whose label stores it apart over such a row of the destination at its key
# (`retires_kind_row`).
KIND_COPY_OVER_TEXT: Final = (
    KIND_ROW_STORED + " Such a row holds this copy's key in the destination, and this "
    "copy's label names namespaces or a person not every reader there reads: {names}, so "
    "the copy would be stored apart and supersede that row. Nothing was copied. Copy it "
    "under another target_key, one that holds no such row."
)


def is_kind_row(memory_type: str, tags: Collection[str]) -> bool:
    """A row whose typed record its kind's or decision's ops write beside it: of a kind's
    type (`KIND_TYPES`), or tagged a decision."""
    return memory_type in KIND_TYPES or is_decision(memory_type, tags)


def kind_row_apart(label: LabelSet, memory_type: str, tags: Collection[str]) -> bool:
    """Whether a row of `memory_type` and `tags` written with `label` would be a kind's or
    a decision's row (`is_kind_row`) in its target's derived shadow (`stored_apart`),
    beside no typed record: a copy refuses it (`_copied_kind_row`) and a namespace.restore
    leaves it out (`snapshot_rows.restore_plan`)."""
    return label.stored_apart and is_kind_row(memory_type, tags)


def retires_kind_row(pair: Pair[Any], stored_in: str, label: LabelSet) -> bool:
    """Whether a keyed write of `label` whose row lands in `stored_in` supersedes a kind row
    of the namespace itself (`is_kind_row`) that the request reads: when `label` stores the
    row apart, one of the key's versions under the target that go with it (`Pair.others`,
    which a memory.set and a copy tombstone once the row is in), whatever type and tags
    the row has. That row's record would stay paired with a version no reader is served.
    A kept row supersedes none, and a version the request does not read is never judged,
    as it is never compared: it is superseded as any such version is."""
    if not label.stored_apart:
        return False
    retired = pair.admitted(pair.others(stored_in, kept=is_kept(label)))
    return any(
        is_kind_row(str(rules.column(r, "memory_type", "")), rules.column(r, "tags") or ())
        for r in retired
    )


def refuse_kind_row_in_shadow(
    op: str,
    namespace: str,
    memory_type: str,
    tags: Collection[str],
    *,
    text: str = KIND_ROW_SHADOW_TEXT,
) -> None:
    """Refuse 422 `label_too_wide`, cause `record`, a revision, an amend or a restore of a
    kind's or a decision's row stored in a derived shadow (`naming.is_shadow`): one a
    previous build stored there, or a memory.consolidate summary, which judges no kind's
    row, in `text` (`KIND_ROW_AMEND_TEXT` for an amend). The refusal names none of its
    label, which the caller may not read."""
    if naming.is_shadow(namespace) and is_kind_row(memory_type, tags):
        raise not_carried(text.replace("{op}", op), (), cause="record")


def _copied_kind_row(src: Any, label: LabelSet) -> LabelSet:
    """`label`, the label of a copy of `src` (`label_for_copy`), unless `src` is a kind's or
    a decision's row and `label` stores the copy apart (`LabelSet.stored_apart`): refused
    422 `label_too_wide`, cause `record`. The copy keeps its source's type and tags, so it
    would be such a row in the destination's derived shadow, beside no typed record. Judged
    by the source row the caller is served and the label its copy computes, whose
    namespaces the refusal names, before the destination is read, so it says nothing of a
    row the caller is not served."""
    if kind_row_apart(label, src.memory_type, src.tags):
        raise not_carried(KIND_COPY_APART_TEXT, label.names, cause="record")
    return label


def not_carried(text: str, names: Sequence[str], *, cause: str) -> LabelTooWideError:
    """The 422 `label_too_wide` (limit 0) of a write whose row is stored where no label
    naming `names` can ride it, such as a typed record in its namespace: `text` formatted
    with the names, at most `LABELS_MAX` of them listed and the rest counted."""
    named, listed = _listed(names)
    return LabelTooWideError(text.format(names=listed), namespaces=named, limit=0, cause=cause)


def _derivation_refused(out: Refusal, fields: str) -> DerivationRequiredError:
    """The 422 `derivation_required` of a write that declares no derivation where it needs
    one, naming `fields` (`_derivation_fields`) beside `labels`."""
    named, names = _listed(out.namespaces)
    if out.setting:
        return DerivationRequiredError(
            PERSONAL_AGENT_TEXT.format(fields=fields),
            setting=out.setting,
            mcp_message=PERSONAL_AGENT_MCP_TEXT,
        )
    if out.namespaces:
        return DerivationRequiredError(
            DERIVATION_REQUIRED_READ_TEXT.format(names=names, fields=fields),
            namespaces=named,
            mcp_message=DERIVATION_REQUIRED_READ_MCP_TEXT.format(names=names),
        )
    return DerivationRequiredError(
        DERIVATION_REQUIRED_TEXT.format(fields=fields), mcp_message=DERIVATION_REQUIRED_MCP_TEXT
    )


def _listed(names: Sequence[str]) -> tuple[tuple[str, ...], str]:
    """The namespaces a refusal names, at most `_NAMES_LISTED`, and its text for them,
    which counts the rest."""
    named = tuple(names[:_NAMES_LISTED])
    rest = len(names) - len(named)
    return named, ", ".join(named) + (f" and {rest} more" if rest else "")


async def _evidence(
    ctx: WriteContext, p: Principal, declared: Declared, *, items: bool
) -> tuple[Evidence, TargetFacts, rules.ItemEvidence]:
    """The write's evidence, what holds for its target over the namespaces it names, and the
    per-item reads that attribute it, for an op that stores content or ingests it (`items`);
    for another op, the items its `derived_from` cites alone, which refuse it. For a
    person's write, whether the target labels people's writes is read first, from the org's
    cached settings (`namespace_labels.label_person_writes`). The run records, the items,
    the writer's reach on the declared namespaces and the declared person entries are read
    at once, the first failure cancelling the rest; then the label state of the declared
    namespaces and of the items' targets in one read (`run_reads.label_state`), and the
    target's facts (`target_facts`). Inside `one_call` the setting and the run records are
    read once for every entry of the call. An ingest op's implicit `labels: []` stands only
    when neither the request's run nor its token's run recorded a read; otherwise those
    reads label the write."""
    person_reads = p.rule == "person" and await _labels_person_writes(ctx)
    # A person's run labels a write only where the target labels people's writes; an op
    # that stores or ingests content reads it for the items it read wherever it writes.
    labels_run = p.rule == "bot" or person_reads
    rid, cites = run_reads.request_run(), declared.derived_from_run
    # Tasks awaited together, so each result keeps its own type.
    run = asyncio.ensure_future(
        _once(
            ("run", ctx.org, rid, p.family, person_reads, items),
            lambda: _run_reads(ctx, p, person_reads=person_reads, items=items),
        )
    )
    token = asyncio.ensure_future(
        _once(
            ("token", ctx.org, p.token_id, ctx.audience, items),
            lambda: _token_reads(ctx, p, items=items),
        )
    )
    cited = asyncio.ensure_future(
        _once(
            ("cited", ctx.org, cites, p.family, person_reads, items),
            lambda: _cited_reads(ctx, p, cites, person_reads=person_reads, items=items),
        )
    )
    cited_rows = asyncio.ensure_future(_item_rows(ctx, declared.derived_from))
    reached = asyncio.ensure_future(_declared_reach(ctx, declared.labels))
    persons = asyncio.ensure_future(_declared_persons(ctx, declared.labels))
    await gather_or_cancel(run, token, cited, cited_rows, reached, persons)
    (raw, present), tok, cit = run.result(), token.result(), cited.result()
    present = present and labels_run
    own = raw if present else _NO_READS
    if any(r.truncated for r in (own, tok, cit)):
        raise _too_many_reads()
    rows, (read, unread) = cited_rows.result(), reached.result()
    carried = {e for row in rows for e in evidence_of(row)}
    targets = sorted({naming.target_of(str(row["namespace"])) for row in rows})
    known = await run_reads.label_state(ctx.org, [*read, *targets], without_defaults=unread)
    # A declared namespace the writer does not read adds its own entry alone.
    kept = {entry_text(ServedEntry(n, int(known[n].incarnation))) for n in unread}
    declared_entries = {entry_text(e) for e in run_reads.served_entries(known, read)} | kept
    served = run_reads.served_entries(known, targets, bot=run_reads.working_bot(p))
    item_entries = carried | {entry_text(e) for e in served}
    implicit = declared.implicit and not (own.recorded or tok.recorded)
    # A cited run's audiences are the writer's own when the run is of its family; a
    # companion writer's citation names the person alone.
    own_cited = cit.begin is not None and cit.begin.family == p.family
    ev = Evidence(
        run=tuple(sorted(own.entries)),
        run_recorded=own.recorded,
        run_present=present,
        run_incomplete=own.incomplete or cit.incomplete,
        run_audiences=tuple(sorted({*own.audiences, *(cit.audiences if own_cited else ())})),
        token_run=tuple(sorted(tok.entries)),
        token_recorded=tok.recorded,
        cited_run=tuple(sorted(cit.entries)),
        cited=bool(declared.derived_from_run),
        cited_audiences=() if own_cited else tuple(sorted(cit.audiences)),
        derived_from=tuple(sorted(item_entries)),
        derived_from_given=bool(declared.derived_from),
        declared=tuple(sorted({*declared_entries, *persons.result()})),
        labels_given=declared.labels is not None and (implicit or not declared.implicit),
        unread=tuple(sorted(kept)),
        implicit=implicit,
        request_audience=ctx.audience,
        complete=declared.complete,
    )
    evidence = (*ev.run, *ev.token_run, *ev.cited_run, *ev.derived_from, *ev.declared)
    names = {entry_namespace(e) for e in evidence if not is_person_entry(e)}
    facts = await target_facts(ctx, names, person_reads=person_reads)
    found = await item_evidence(ctx, raw, tok, cit) if items else rules.ItemEvidence()
    return ev, facts, dataclasses.replace(found, cited=await _cited_items(ctx.org, rows))


async def _labels_person_writes(ctx: WriteContext) -> bool:
    """Whether the write's target labels people's writes, read once per call."""
    return await _once(
        ("person_writes", ctx.org, ctx.target),
        lambda: namespace_labels.label_person_writes(ctx.org, ctx.target),
    )


async def _run_reads(
    ctx: WriteContext, p: Principal, *, person_reads: bool, items: bool
) -> tuple[RunReads, bool]:
    """The record of the request's run and the runs it continues, under the rule the
    recorder writes it by, and whether the run is the writer's: it is when its begin row
    names the writer's family, or when it is the caller's own session run whose begin row
    was lost with its reads (its incomplete marker then says so). It is looked up for a
    run that labels the write (a bot's, or a person's into a target that labels people's
    writes, `person_reads`) and for a write whose item reads attribute it (`items`), with
    its markers for either of the last two (`marked_reads`): a run that lost reads refuses
    a person's write, and a key that lost item reads holds a write its items attribute.
    With no run of the writer's, such a write reads the item reads of its MCP session and
    of its writer identity key alone, then their markers."""
    if not (p.rule == "bot" or person_reads or items):
        return _NO_READS, False
    rid = run_reads.request_run()
    session = run_context.current_session_run()
    # The MCP session's run holds the writer's item reads, and so does the writer identity
    # key, which rides the token run's statement for a bot that has one; their rows join
    # the run's first statement, and only the caller's own are recorded there.
    writer = "" if _reads_token_run(p) else run_reads.writer_key(p, ctx.auth)
    beside = (rules.run_key(session) if session else "", writer)
    own = False
    if rid:
        b = await run_reads.family_of_run(ctx.org, rid)
        own = b.family == p.family if b is not None else rid == session
    if own:
        read = run_reads.marked_reads if person_reads or items else run_reads.label_reads
        return await read(ctx.org, rules.run_key(rid), chain=True, extra_keys=beside), True
    held = [k for k in beside if k]
    if not items or not held:
        return _NO_READS, False
    reads = await run_reads.marked_reads(ctx.org, held[0], chain=False, extra_keys=held[1:])
    return reads, False


async def _token_reads(ctx: WriteContext, p: Principal, *, items: bool) -> RunReads:
    """What a bot's token read for the write's delegator and audience, and the item reads
    under its writer identity key, which join the same statement whether or not the write
    names a run; with their markers for a write whose item reads attribute it (`items`)."""
    if not _reads_token_run(p):
        return _NO_READS
    key = rules.token_run_key(p, ctx.audience)
    writer = (run_reads.writer_key(p, ctx.auth),)
    read = run_reads.marked_reads if items else run_reads.label_reads
    return await read(ctx.org, key, chain=False, extra_keys=writer)


def _reads_token_run(p: Principal) -> bool:
    """Whether a write reads its writer's token run: a bot's, with a token."""
    return p.rule == "bot" and bool(p.token_id)


async def _cited_reads(
    ctx: WriteContext, p: Principal, run_id: str, *, person_reads: bool, items: bool
) -> RunReads:
    """The reads of the run the write cites, once the writer may cite it; with its markers
    for a person's write that a run's lost reads refuse (`person_reads`) and for a write
    whose item reads attribute it (`items`)."""
    if not run_id:
        return _NO_READS
    return await run_reads.cited(ctx.org, run_id, p, marked=person_reads or items)


async def _declared_reach(
    ctx: WriteContext, names: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """The namespaces `labels` declares that the writer reads, and those it does not. One
    it reads adds its own entry with those its default label names, as a read of it
    records; one it does not read adds its own entry alone, which the removal rules keep
    (`Evidence.unread`), so neither a refusal nor the label's width says what that
    namespace's settings or grants hold. A person entry is read apart
    (`_declared_persons`)."""
    wanted = sorted({n for n in names or () if not is_person_entry(n)})
    if not wanted:
        return [], []
    reached = await gather_or_cancel(*(_reaches(ctx.org, n) for n in wanted))
    read = [n for n, ok in zip(wanted, reached, strict=True) if ok]
    unread = [n for n, ok in zip(wanted, reached, strict=True) if not ok]
    return read, unread


async def _declared_persons(ctx: WriteContext, names: Sequence[str] | None) -> list[str]:
    """The person entries `labels` declares, each naming its person as a reader is matched
    (`_reader_entry`)."""
    return await gather_or_cancel(
        *(_reader_entry(ctx, n) for n in names or () if is_person_entry(n))
    )


async def _reader_entry(ctx: WriteContext, entry: str) -> str:
    """A declared person entry with its person by login handle, lower-cased, as a request
    reads as them (`label_scope.AdmitContext`): an address is read as the handle the
    directory ties it to, so the row it labels is served to that person. The bot part is
    kept."""
    person = rules.person_of(entry)
    if "@" not in person:
        return entry
    _, slash, bot = entry.partition("/")
    handle = await aliases.canonical_subject(ctx.org, person)
    return f"{PERSON_ENTRY_PREFIX}{handle.lower()}{slash}{bot}"


async def _item_rows(ctx: WriteContext, refs: Sequence[EvidenceRef]) -> list[Mapping[str, Any]]:
    """The namespace and label columns of the `derived_from` items the writer reads. The
    items of one namespace are read together, `_ITEM_READS` namespaces at a time, and an
    item the writer may not read is left out, as a missing one is: it contributes nothing.
    A found item contributes its namespace and the namespaces its default label names, and
    the entries its own label carries and its removals name; an item of a working
    namespace of the writer's bot contributes that default label in place of the namespace
    (`run_reads.served_entries`). Inside `one_call` the items of a namespace are read once
    for every entry of the call that cites them."""
    keys: dict[tuple[str, str], list[str]] = {}
    for r in refs:
        keys.setdefault((r.kind, r.namespace), []).append(r.key)
    read = await bounded_gather(
        _ITEM_READS,
        (
            _once(("items", ctx.org, kind, ns, *wanted), partial(_items, ctx.org, kind, ns, wanted))
            for (kind, ns), wanted in keys.items()
        ),
    )
    return [row for rows in read for row in rows]


def evidence_of(row: Any) -> tuple[str, ...]:
    """What a stored row (a mapping or an object with the label columns) passes on to a
    write built from it, beside its namespace's own entries: every entry of its label and
    the holder (`<namespace>#<incarnation>`) of every removal it carries, lapsed or not."""
    entries, removed = rules.row_label(row)
    return tuple(sorted({*entries, *map(label_scope.removal_holder, removed)}))


async def _cited_items(org: str, rows: Sequence[Mapping[str, Any]]) -> tuple[ItemRef, ...]:
    """The per-item entries of the `derived_from` items the writer reads (`_item_rows`):
    a mirrored copy's own, by its address, and those each cited row's label carries, every
    shadow row's item set read at once (`items_of_sets`). 503 `derivation_pending` when an
    item set cannot be read, so a write never drops the items of what it cites."""
    wanted = {
        (str(r["namespace"]), int(r["label_set_id"]))
        for r in rows
        if r.get("label_set_id") and naming.is_shadow(str(r["namespace"]))
    }
    try:
        held = await items_of_sets(org, wanted)
    except Exception as e:  # any failure: a write whose cited items are unknown is not stored
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    found = {i for _, carried in held.values() for i in carried}
    found.update(
        ItemRef(str(r["namespace"]), str(r["source_uri"]))
        for r in rows
        if r.get("source_uri") and naming.is_mirror_name(str(r["namespace"]))
    )
    return tuple(sorted(found))


async def _cited_rows(org: str, namespace: str, keys: list[str]) -> list[dict[str, Any]]:
    """The key, version and label columns of the live heads at `keys` in `namespace`'s
    derived shadow, under any identity the request's scope reads and under any label
    (`memory_repo.label_rows_by_keys`), read uncounted in the request
    (`ch.uncounted_in_request`): a hidden head there must add to no count the writer is
    served. No rows for a reserved namespace, which has no shadow. Raises what the read
    raises, past its bound of rows too."""
    if naming.is_reserved_name(namespace):
        return []
    import server.memory.store as memory_repo

    with uncounted_in_request():
        return await memory_repo.label_rows_by_keys(
            org, naming.shadow_of(namespace), keys, scope=request_scope()
        )


def _heads(rows: Iterable[Mapping[str, Any]]) -> set[tuple[Any, ...]]:
    """`rows` by key, version and label columns, as two reads of them compare."""
    return {
        (
            r["memory_key"],
            r["version"],
            r["label_set_id"],
            tuple(r["input_namespaces"]),
            tuple(r["reach_removed"]),
        )
        for r in rows
    }


async def _items(
    org: str, kind: str, namespace: str, keys: list[str]
) -> Sequence[Mapping[str, Any]]:
    """The items at `keys` of one namespace as the writer reads them, by their namespace
    and label columns; none when it may not read the namespace. A memory is read under
    the scope that checks the items of the label sets its heads carry in the namespace's
    derived shadow alone, those its loaded copy lacks read by id
    (`namespace_labels.citing`), as a document is (`document_reads.readable_heads`): the
    key, version and label columns of the heads there are read each time, uncounted inside
    a request and counted outside one, in a worker pass or the CLI (`_cited_rows`), and
    once more after the heads, so a head stored between the two reads refuses the write
    rather than read as missing under a scope that did not check its set.
    Raises `LabelStateUnavailable` when its reach on the namespace could not be verified,
    when that scope could not be read whole, when the items could not be read, or when a
    cited head changed so, and `LabelSetsPastBound` when cited sets whose entries the
    writer holds are past a bound of that scope: an item it may have read is never left
    out of the label."""
    if not await _reaches(org, namespace):
        return ()
    try:
        if kind == "memory":
            import server.memory.store as memory_repo

            cited = await _cited_rows(org, namespace, keys)
            # The keys under any agent, user and session the request's own scope reads.
            identity = memory_repo.Identity(
                org=org, namespace=namespace, agent="*", user_id="*", session_id="*"
            )
            async with namespace_labels.citing(org, namespace, cited):
                heads = await memory_repo.label_heads_by_keys(identity, keys, scope=request_scope())
            # A head stored there since may carry a set the scope did not check, or another
            # head's set under removals of its own.
            if not _heads(await _cited_rows(org, namespace, keys)) <= _heads(cited):
                raise LabelStateUnavailable("A memory the write cites changed as it was read.")
            return heads
        from server.knowledge.app import document_reads

        return await document_reads.readable_heads(org, namespace, keys)
    except LabelStateUnavailable:
        raise
    except Exception as e:  # an unread item refuses the write (503), never drops from its label
        raise LabelStateUnavailable("An item the write names could not be read.") from e


async def _reaches(org: str, namespace: str) -> bool:
    """Whether the writer reads `namespace`, as the request's own reach decides it. Raises
    `LabelStateUnavailable` when a refusal could not be verified: a namespace the writer
    may read is never answered as one it does not."""
    from server.auth import authz

    allowed = await authz.row_reach(org, namespace, Role.VIEWER)
    if allowed is None:
        raise LabelStateUnavailable("The writer's reach on a namespace could not be verified.")
    return allowed


async def target_facts(
    ctx: WriteContext, names: Collection[str], *, person_reads: bool = False
) -> TargetFacts:
    """What holds now for the write's target over the namespaces its evidence names: what
    the grants and label settings hold (`namespace_labels.target_grants`), a person
    writer's own personal collection, and whether the target labels people's writes
    (`person_reads`, as the caller read it)."""
    return await _target_facts(
        ctx.org, ctx.target, names, _person_writer(ctx), person_reads=person_reads
    )


def _person_writer(ctx: WriteContext) -> str:
    """The person the write's credential acts as in its org when its writer follows the
    person rules (`own_namespace.person_behind`); '' for any other writer."""
    p = ctx.principal
    if p is None or p.rule != "person":
        return ""
    return own_namespace.person_behind(ctx.auth, ctx.org)


async def _target_facts(
    org: str, target: str, names: Collection[str], person: str, *, person_reads: bool
) -> TargetFacts:
    """`target_facts` for a write into `target` by `person` ('' for a writer who is no
    person)."""
    if not names:
        return TargetFacts(target, label_person_writes=person_reads)
    g = await namespace_labels.target_grants(org, target, names)
    everyone: dict[str, RemovalRule] = {n: "everyone" for n in g.granted_everyone}
    everyone.update(dict.fromkeys(g.org_readable, "org_readable"))
    return TargetFacts(
        namespace=target,
        default_label=g.default_label,
        public_reachable=g.public_reachable,
        granted_public=g.granted_public,
        granted_everyone=everyone,
        # The target itself is no source its label carries (`rules.compute` drops it): a
        # decision mined from a mirror's document into that mirror names no mirror.
        mirrors=frozenset(n for n in names if naming.is_mirror_name(n) and n != target),
        personal_collection=await _personal_collection(org, person, names),
        label_person_writes=person_reads,
    )


async def shadow_rows_withheld(org: str, namespace: str) -> int:
    """The rows of `namespace`'s derived shadow that stay withheld from the public once
    `namespace` is granted to it: those whose label set carries items, which a read for an
    audience never admits, or names a person or a namespace the public does not reach
    then. Only the label sets the request's label scope admits, the rows its removal
    entries do not leave out and the memory rows inside its read scope are counted, so no
    row the caller cannot read is; past the label sets one read loads
    (`namespace_labels.SETS_READ_MAX`), the rest are not, and the count is a lower bound.
    Raises `LabelStateUnavailable` when the scope could not read the shadow's sets whole
    (`shadows_unread`), rather than answer a count short of them."""
    shadow = naming.shadow_of(namespace)
    label = await label_scope.scope(org, [namespace])
    if label.shadows_unread:
        raise LabelStateUnavailable()
    admitted = set(label.shadows.get(shadow, ()))
    if not admitted:
        return 0
    held = (await namespace_labels.shadow_sets(org, [shadow])).get(shadow)
    sets = [
        (s.label_set_id, s.item_set_id, {label_scope.entry_namespace(e) for e in s.entries})
        for s in (held.sets if held else ())
        if s.label_set_id in admitted
    ]
    # A set that carries items is withheld whatever it names, so only the others' grants
    # are read.
    named = set().union(*(names for _, items, names in sets if not items))
    public = label_scope.public_reach(
        label_scope.with_change(
            await namespace_labels.primitives(org, named),
            label_scope.GrantChange("grant", namespace, subject=PUBLIC),
        )
    )
    withheld = {i for i, items, names in sets if items or not names <= public}
    if not withheld:
        return 0
    # One read of the shadow, counted by label set: it binds no id, and stops at the first
    # `SETS_READ_MAX` ids, as one read of the sets does.
    rows = await shadow_set_rows(
        org, shadow, scope=request_scope(), label=label, limit=namespace_labels.SETS_READ_MAX
    )
    return sum(n for i, n in rows.items() if i in withheld)


async def label_for_copy(org: str, src: Any, target: str, writer: WriteContext | str) -> LabelSet:
    """The label of a copy of the stored row `src` into `target`, under the removal rules
    that hold for `target` now: a removal `src` carries, lapsed or not, stays in the
    copy's label or in its removals.

    A copy is labelled as its writer's write into `target` citing `src` alone. A copy a
    caller asked for (`memory.copy_to`, `memory.cross_promote`) is the caller's, its
    `WriteContext`, under its writer rules. A copy rule's copy is its owner's, the person on
    whose standing the rule runs (their subject): it is labelled as that person's
    `memory.copy_to` would be. A copy with no principal behind its writer, a context with
    none bound or an empty subject, is derived from `src` as a derivation leg's row is
    (`derive_label`), which names the source. Either way the target's facts are read as
    the writer's `memory.set` reads them. A person's own reach stands in for what it reads
    where the target does not label people's writes, so the source namespace itself stays
    out of a person's copy there; every other copy passes it on as a read of it does
    (`run_reads.served_entries`). What a reader of the row needs beside it always travels:
    the source's default label and everything `src` carries (`evidence_of`). Raises 422
    `label_too_wide` or `derived_from_mirror` for a label that cannot be stored,
    `derived_from_mirror` too for a row whose label carries items, which a copy does not
    carry; 422 `label_too_wide` with cause `record` for a copy of a kind's or a decision's
    row whose label stores it apart (`_copied_kind_row`); 503 `derivation_pending` when the
    label state cannot be read, and 503 `rollout_incomplete` until every build stores what
    the label needs. The writer rule and kind go on the call's ledger row, as
    `label_for_write` puts them. With auth off the one user reads every namespace, so no
    copy is labelled, as no write is."""
    if not settings.auth_actually_required():
        return LabelSet((), (), "person", "person")
    p: Principal | None = None
    person = ""
    if isinstance(writer, WriteContext):
        p, person = writer.principal, _person_writer(writer)
    elif writer:
        p = Principal(
            subject=writer,
            act="",
            impersonated_by="",
            rule="person",
            kind="person",
            family="",
            token_id="",
            delegator="",
        )
        person = writer
    if p is None:
        return _copied_kind_row(src, await derive_label(org, target, (src,)))
    by_person = p.rule == "person"
    source = naming.target_of(str(src.namespace))
    if (await revised_row(org, src)).items:
        raise DerivedFromMirrorError(UNCARRIED_ITEMS_TEXT, namespaces=())
    try:
        person_reads = by_person and await namespace_labels.label_person_writes(org, target)
        shares = by_person and not person_reads
        known = await run_reads.label_state(org, [source])
        served = run_reads.served_entries(known, [source], bot=run_reads.working_bot(p))
        passed = {entry_text(e) for e in served if not (shares and e.namespace == source)}
        items = tuple(sorted({*evidence_of(src), *passed}))
        names = {entry_namespace(e) for e in items if not is_person_entry(e)}
        facts = await _target_facts(org, target, names, person, person_reads=person_reads)
    except LabelStateUnavailable as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(
        Evidence(derived_from=items, derived_from_given=True),
        facts,
        p.rule,
        p.kind,
        max_namespaces=limit,
        family=p.family,
    )
    return _copied_kind_row(src, await _stored(out, limit))


async def derive_label(org: str, target: str, sources: Sequence[SourceRef]) -> LabelSet:
    """The label of a row a derivation leg writes into `target` from the stored rows
    `sources` (document heads, memory rows), under the removal rules that hold for `target`
    now: the one label computation every worker-side leg reaches
    (`server.workers.derivation_census.DERIVATION_LEGS`). A leg answers no request, so it
    has no run, token or item evidence: each source passes on the entries of its namespace
    with its default label's, and everything it carries (`evidence_of`), as a bot's write
    citing it would. A removal a source carries, lapsed or not, stays in the label or in
    its removals. Raises 422 `derived_from_mirror` for a source in an access mirror or one
    whose label carries items, which a derived row does not carry, and `label_too_wide`;
    503 `derivation_pending` when the label state cannot be read, and 503
    `rollout_incomplete` until every build stores what the label needs. Within a request,
    the writer rule and kind go on its ledger row. With auth off the one user reads every
    namespace, so no derived row is labelled, as no write is."""
    if not settings.auth_actually_required():
        return LabelSet((), (), "person", "person")
    revised = await asyncio.gather(*(revised_row(org, src) for src in sources))
    if any(r.items for r in revised):
        raise DerivedFromMirrorError(UNCARRIED_ITEMS_TEXT, namespaces=())
    homes = sorted({r.home for r in revised})
    try:
        known = await run_reads.label_state(org, homes)
        served = {entry_text(e) for e in run_reads.served_entries(known, homes)}
        evidence = tuple(sorted(served.union(*map(evidence_of, sources))))
        names = {entry_namespace(e) for e in evidence if not is_person_entry(e)}
        facts = await _target_facts(org, target, names, "", person_reads=False)
    except LabelStateUnavailable as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(
        Evidence(derived_from=evidence, derived_from_given=True),
        facts,
        "bot",
        "workload",
        max_namespaces=limit,
        family="",
    )
    return await _stored(out, limit)


async def _stored(out: LabelSet | Refusal, limit: int) -> LabelSet:
    """A copy's or a derived row's computed label, once it can be stored: the 422 its
    refusal answers, or 503 `rollout_incomplete` until every live build stores a label
    that names a namespace or serves one that drops one. Its writer rule and kind go on
    the call's ledger row."""
    if isinstance(out, Refusal):
        raise _refused(out, limit)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    request_work.note_writer(out.writer_rule, out.writer_kind)
    return out


async def _personal_collection(org: str, person: str, names: Collection[str]) -> str:
    """`person`'s own personal collection among `names`; '' for none, and for no person."""
    from server.auth import sharing
    from server.auth.personal_namespace import namespace_owner
    from server.core.ch import get_client

    person = person.lower()
    if not person:
        return ""
    for n in sorted(names):
        if not sharing.is_personal(n):
            continue
        try:
            owner = await namespace_owner(get_client(), org, n)
        except Exception as e:  # an unread owner refuses the write (503), never decides a removal
            raise LabelStateUnavailable("A personal collection's owner could not be read.") from e
        if owner and owner.lower() == person:
            return n
    return ""


# --- One current version per key --------------------------------------------------------


def _reader() -> tuple[str, Rows]:
    """The person the request reads as ('' for none, and with auth off) and the per-item
    rows it reads under: a key's kept side is served only to its person, under a mode
    other than `none` (`rules.pair_of`)."""
    from server.auth.context import current_auth

    auth = current_auth() if settings.auth_actually_required() else None
    person = run_reads.person_read_as(auth).lower() if auth is not None else ""
    rows = per_item_scope.current().rows if label_scope.lets_in_per_item() else Rows.NONE
    return person, rows


def _unknown_sets(scope: LabelScope, heads: Sequence[Any]) -> dict[str, set[int]]:
    """By shadow, the label sets of `heads` whose entries the scope's loader did not read,
    each neither readable nor known kept, so whether it is kept is unknown: one a shadow's
    loaded sets lack (`scope.loaded`), past `namespace_labels.SETS_READ_MAX` in a shadow
    read short or stored since the loaded copy was cached (on another replica than the
    writer's, until the label set watermark moves), and any of a shadow no loader read: one
    whose sets could not be read, and every shadow of a request with no caller, whose
    scope loads none."""
    unknown: dict[str, set[int]] = {}
    for row in heads:
        shadow = str(rules.column(row, "namespace") or "")
        label = int(rules.column(row, "label_set_id", 0) or 0)
        if not label or not naming.is_shadow(shadow):
            continue
        known = (scope.loaded, scope.shadows, scope.kept)
        if not any(label in ids.get(shadow, ()) for ids in known):
            unknown.setdefault(shadow, set()).add(label)
    return unknown


def _with_kept(scope: LabelScope, more: Mapping[str, Collection[int]]) -> LabelScope:
    kept = dict(scope.kept)
    for shadow, ids in more.items():
        kept[shadow] = kept.get(shadow, frozenset()) | frozenset(ids)
    return dataclasses.replace(scope, kept=kept)


async def with_capped_kept(org: str, scope: LabelScope, heads: Sequence[Any]) -> LabelScope:
    """`scope` with the kept sets among `heads`, versions of one or more keys or
    addresses of `org`, that its loader could not know (`_unknown_sets`): each is read by
    its id in `org` (`namespace_labels.sets_by_id`, one statement per such shadow), which
    the caller names, since a head may carry no org and an unread scope names none, and
    added to `kept` when its entries hold a kept entry (`label_scope.holds_kept`), so
    `rules.on_kept_side` answers for every head as the head's own entries do. Inside a
    request the reads run uncounted in it (`ch.uncounted_in_request`): a head the request
    is not served may carry such a set, and must add nothing to the request's counted
    work. A failed read refuses the call (503 `label_state_unavailable`), with nothing
    written: a head is neither removed in passing nor taken for a kept one, and so does a
    call that names no org. A shadow read whole takes no statement. Every pair reader
    calls it before `rules.pair_of`."""
    unknown = _unknown_sets(scope, heads)
    if not unknown:
        return scope
    if not org:
        raise LabelStateUnavailable(KEPT_SETS_UNREAD_TEXT)
    more: dict[str, set[int]] = {}
    for shadow, ids in unknown.items():
        try:
            with uncounted_in_request():
                found = await namespace_labels.sets_by_id(org, shadow, ids)
        except Exception as e:  # any failure refuses the call: no head is taken for kept or shared
            raise LabelStateUnavailable(KEPT_SETS_UNREAD_TEXT) from e
        more[shadow] = {i for i in ids if label_scope.holds_kept(found.get(i, ()))}
    return _with_kept(scope, more)


def held_kept(scope: LabelScope, heads: Sequence[Any]) -> LabelScope:
    """`with_capped_kept` where no statement may run, inside a transaction that holds a
    row's lock: an unknown set of `heads` is judged by the entries of the head that
    carries it, which that transaction reads with every label column
    (`pg_working_memory.write`), so it is kept exactly when they hold a kept entry."""
    unknown = _unknown_sets(scope, heads)
    more: dict[str, set[int]] = {}
    for row in heads:
        shadow = str(rules.column(row, "namespace") or "")
        label = int(rules.column(row, "label_set_id", 0) or 0)
        if label in unknown.get(shadow, ()) and rules.holds_kept(row):
            more.setdefault(shadow, set()).add(label)
    return _with_kept(scope, more) if more else scope


def held_block_pair[R](rows: Sequence[R], scope: LabelScope) -> Pair[R]:
    """A working-memory block's rows split as `pair_versions` splits them, inside the
    block's transaction, where no statement may run: the kept sets among the rows are
    known from their own entries (`held_kept`)."""
    person, per_item = _reader()
    current = held_kept(scope, rows)
    return rules.pair_of(rows, current, person=person, per_item=per_item)


class Judged(NamedTuple):
    """What a write or delete judged of its target's documents by the ids of their label
    sets (`writes.judge_addresses`): the addresses, the label columns of the live heads
    there in the target's derived shadow, read whatever their label, and those of their
    sets the judgement reads."""

    uris: frozenset[str]
    heads: tuple[Mapping[str, Any], ...]
    served: frozenset[int] = frozenset()

    def sets(self) -> frozenset[int]:
        """The label sets the heads carry."""
        return frozenset(u64(int(h.get("label_set_id") or 0)) for h in self.heads)


def judgement(
    uris: Collection[str], heads: Sequence[Mapping[str, Any]], scope: LabelScope
) -> Judged:
    """`Judged` of `heads`, the heads at `uris`, by `scope`, the scope that judged their
    sets (`namespace_labels.judged_at`)."""
    read = {u64(i) for ids in scope.shadows.values() for i in ids}
    sets = {u64(int(h.get("label_set_id") or 0)) for h in heads}
    return Judged(frozenset(uris), tuple(heads), frozenset(sets & read))


# By target, what the running write or delete judged of its documents (`deciding`), bound
# to the principal it runs as, as the request's label scopes are (`scope_memo`).
_deciding: contextvars.ContextVar[tuple[object, Mapping[str, Judged]] | None] = (
    contextvars.ContextVar("loom_label_deciding", default=None)
)
UNJUDGED_DOCUMENT_TEXT: Final = (
    "A document at the address carries a label set the write did not judge; nothing was changed."
)


def _judged_by_caller() -> Mapping[str, Judged]:
    """By target, what the running write or delete judged as its caller (`deciding`)."""
    from server.auth.context import current_auth

    held = _deciding.get()
    return held[1] if held is not None and held[0] is current_auth() else {}


def judged(target: str) -> Judged | None:
    """What the running write or delete judged of `target`'s documents, or None."""
    return _judged_by_caller().get(target)


def deciding(target: str, held: Judged) -> None:
    """Note that the running write or delete judged `held` of `target`'s documents
    (`writes.judge_addresses`): from here on, a split of a document at one of those
    addresses under a scope that may hide it from a caller who reads it refuses
    (`unjudged`)."""
    from server.auth.context import current_auth

    _deciding.set((current_auth(), {**_judged_by_caller(), target: held}))


@contextmanager
def deciding_in_block() -> Iterator[None]:
    """Inside the block, what a write or delete judges (`deciding`) holds there alone."""
    token = _deciding.set(_deciding.get())
    try:
        yield
    finally:
        _deciding.reset(token)


def unjudged(row: Any, scope: LabelScope) -> bool:
    """Whether `scope` may take `row`, a document at an address the running write or
    delete judged (`deciding`), for one its request is not served though the request
    reads it: a row of the target's derived shadow that `scope` does not read, under a set
    the judgement read, or under one no head there carried then (stored since) that
    `scope` does not judge by its entries alone, as it judges a loaded set that carries no
    items. A set the judgement hid is decided as `scope` decides it."""
    namespace = str(rules.column(row, "namespace") or "")
    held = judged(naming.target_of(namespace))
    label = u64(int(rules.column(row, "label_set_id", 0) or 0))
    if held is None or str(rules.column(row, "source_uri") or "") not in held.uris:
        return False
    if not label or not naming.is_shadow(namespace) or label in scope.shadows.get(namespace, ()):
        return False
    if label in held.served or label in held.sets():
        return label in held.served
    entries = [str(e) for e in rules.column(row, "input_namespaces", ()) or ()]
    return label not in scope.loaded.get(namespace, ()) or label != label_identity(entries, 0)


def _refuse_unjudged(scope: LabelScope, rows: Sequence[Any]) -> None:
    """Raise `LabelStateUnavailable` (`retryable`, nothing was written) when one of `rows`,
    documents a write or delete decides over, is one `scope` cannot judge (`unjudged`)."""
    if _deciding.get() is not None and any(unjudged(row, scope) for row in rows):
        raise LabelStateUnavailable(UNJUDGED_DOCUMENT_TEXT, retryable=True)


async def _split_all[K, R](
    org: str,
    groups: Mapping[K, Sequence[R]],
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    documents: bool = False,
) -> dict[K, Pair[R]]:
    """Each of `groups`, one key's or address's live versions in `org`, split by `scope`
    for the request's person and per-item rows (`rules.pair_of`), once the kept sets among
    all of them are known (`with_capped_kept`): a capped shadow's unknown sets take one
    read for every group. `documents`: the groups are documents, which a write or delete
    of their target refuses to split under a scope that cannot judge one
    (`_refuse_unjudged`)."""
    person, per_item = _reader()
    rows = [r for group in groups.values() for r in group]
    current = await with_capped_kept(org, scope, rows)
    if documents:
        _refuse_unjudged(current, rows)
    return {
        k: rules.pair_of(
            rows, current, own_actor=own_actor, table=table, person=person, per_item=per_item
        )
        for k, rows in groups.items()
    }


async def pair_versions[R](
    org: str,
    rows: Sequence[R],
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    documents: bool = False,
) -> Pair[R]:
    """`_split_all` of one key's, address's or working-memory block's live versions
    `rows`."""
    split = await _split_all(
        org, {0: rows}, scope, own_actor=own_actor, table=table, documents=documents
    )
    return split[0]


async def served_by[K, R](
    org: str,
    groups: Mapping[K, Sequence[R]],
    scope: LabelScope,
    *,
    table: str = "",
    documents: bool = False,
) -> dict[K, R | None]:
    """The version of each of `groups`, one key's or address's live versions, that the
    request is served, as `key_pair` serves one (a person's kept version to that person
    alone, never under the per-item mode `none`), or None: for a read that compares
    against it and removes nothing. Versions of `table`, a table that names its writer
    (`label_scope.OWN_ACTOR_COLUMNS`), carry it, and the request is served its own of a set
    it reads on its own rows alone (`LabelScope.own_only`), as `key_pairs` serves them. A
    capped shadow's unknown sets take one read for every group (`_split_all`), which
    `documents` says are documents."""
    split = await _split_all(org, groups, scope, table=table, documents=documents)
    return {k: pair.served for k, pair in split.items()}


async def serves(org: str, row: Any) -> bool:
    """Whether the request is served `row`, a version a write fetched whatever its label,
    as `key_pair` serves a key's version (`served_by`): under the request's label scope of
    the row's target, a kept version to its person alone, never under the per-item mode
    `none`."""
    target = naming.target_of(str(rules.column(row, "namespace") or ""))
    current = await label_scope.scope(org, [target])
    return (await served_by(org, {0: [row]}, current))[0] is not None


async def key_pair(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    strong: bool = True,
    own_actor: str = "",
) -> Pair[MemoryRow]:
    """The key's live versions under its target and the target's derived shadow, split by
    the request's label scope of the target: the version it is served, and the rest.
    `own_actor`, a write's writer (`memory.update_by_id`, `memory.delete`,
    `memory.unpin`), is served its own shadow versions too."""
    import server.memory.store as memory_repo

    rows = await memory_repo.live_heads_of_key(
        identity, memory_key, scope=scope, strong=strong, own_actor=own_actor
    )
    return await split_key(identity, rows, own_actor=own_actor)


async def split_key(
    identity: Identity, rows: Sequence[MemoryRow], *, own_actor: str = ""
) -> Pair[MemoryRow]:
    """`key_pair`'s split of a key's live versions `rows` (`memory_repo.live_heads_of_key`)
    by the request's label scope of the target, its person's kept version on the kept
    side. The version served, a writer's own too, is noted for the request's audit rows
    that name it (`audit_label.note`)."""
    current = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
    pair = await pair_versions(
        identity.org, rows, current, own_actor=own_actor, table="loom.memory"
    )
    if pair.served is not None:
        audit_label.note(pair.served)
    return pair


async def key_pairs(
    identity: Identity, memory_keys: Sequence[str]
) -> dict[str, Pair[dict[str, Any]]]:
    """`key_pair` for many keys of one identity at once, as a bulk write reads them: each
    key's live head under the target and under its derived shadow, with its version, label
    columns and writer alone, in one sequentially consistent read, split by the request's
    label scope of the target as `key_pair` splits it. A key with no live head under either
    name is absent. The read takes the heads whatever the caller reads, and holds the
    request's store figures back in an org that may hold one the caller is not served
    (`memory_repo.label_heads_by_identity_keys`), as `key_pair`'s read does."""
    import server.memory.store as memory_repo

    target = naming.target_of(identity.namespace)
    held = await memory_repo.label_heads_by_identity_keys(
        [
            (identity.org, name, identity.agent, identity.user_id, identity.session_id, key)
            for name in (target, naming.shadow_of(target))
            for key in dict.fromkeys(memory_keys)
        ]
    )
    rows: dict[str, list[dict[str, Any]]] = {}
    for key, row in held.items():
        rows.setdefault(key[5], []).append(row)
    current = await label_scope.scope(identity.org, [target])
    return await _split_all(identity.org, rows, current, table="loom.memory")


async def record_pair(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    identity: tuple[str, str, str] | None = None,
    ch: Any = None,
) -> Pair[ActiveRecord]:
    """The key's active records under its target and the target's derived shadow (the
    writer `identity`'s alone when given), split by the request's label scope of the
    target as `key_pair` splits a memory key's versions."""
    from server.memory.store import records as records_store

    rows = await records_store.active_records_of_key(
        org, namespace, schema_name, memory_key, identity=identity, ch=ch
    )
    current = await label_scope.scope(org, [naming.target_of(namespace)])
    return await pair_versions(org, rows, current)


async def document_pair[D](org: str, namespace: str, rows: Sequence[D]) -> Pair[D]:
    """The live documents of one address under `namespace`'s target and its derived
    shadow (`rows`), split by the request's label scope of the target as `key_pair` splits
    a memory key's versions, a person's kept version on the kept side. The served one is
    noted for the request's audit rows that name it (`audit_label.note`)."""
    current = await label_scope.scope(org, [naming.target_of(namespace)])
    pair = await pair_versions(org, rows, current, documents=True)
    if pair.served is not None:
        audit_label.note(pair.served)
    return pair


async def document_pairs[K, D](
    org: str, groups: Mapping[K, Sequence[D]], scope: LabelScope
) -> dict[K, Pair[D]]:
    """`document_pair` for many addresses at once (`groups`: each address's live documents
    under a target and its derived shadow), split by `scope`, the request's label scope of
    that target, from one read of the kept sets among them all (`_split_all`): a capped
    shadow's unknown sets are read by their ids once. Each served one is noted for the
    request's audit rows that name it."""
    pairs = await _split_all(org, groups, scope, documents=True)
    for pair in pairs.values():
        if pair.served is not None:
            audit_label.note(pair.served)
    return pairs


async def supersede_other_name(rows: Sequence[MemoryRow], op: str) -> None:
    """Tombstone `rows`, a key's live versions under the other name than the row a keyed
    write or a copy by `op` stored, with their vectors and chunks (`_tombstone_superseded`):
    the key lives on in that row, so nothing else derived from it goes. A failure is logged
    and left: the row stands, and reads resolve the two names by the served version."""
    if not rows:
        return
    try:
        await _tombstone_superseded(rows, op)
    except Exception as e:  # noqa: BLE001 — the stored row stands; reads resolve the pair
        log.warning("%s: a version under the other name was left: %s", op, error_summary(e))


async def _tombstone_superseded(rows: Sequence[MemoryRow], op: str) -> None:
    """`handlers.tombstone_unannounced` of `rows`, superseded under `SUPERSEDED_TRACE`."""
    from server.memory.app.handlers import tombstone_unannounced

    await tombstone_unannounced(rows, trace=SUPERSEDED_TRACE, op=op, superseded=True)


@contextmanager
def unserved_apart() -> Iterator[None]:
    """The block as `remove_unserved` runs its work, for work over rows the request is not
    served that the same call over none of them never runs (the end of what a hidden
    document left at an address a write lands on, the retirement of its held rows): inside
    a request, private work under the op's name with copies of the request's memos, whose
    log lines are logged once it ends from no request (`private_work` with `logs_apart`);
    outside one, or inside other private work, as written. Its notes never reach a
    `degraded`. A label scope the work decides by is built before it."""
    with degradations.scoped():
        if codes_only() or not request_work.in_request():
            yield
            return
        with private_work(logs_apart=True), op_named(), request_work.memos_apart():
            yield


# What `remove_unserved` logs of a failure where the request's diagnostics withhold lines.
_UNSERVED_LEFT_WITHHELD = (
    "a removal of rows a request is not served failed, and they stay for the next write or delete"
)


async def remove_unserved(
    op: str,
    count: int,
    work: Callable[[], Awaitable[Any]],
    *,
    left: str | Callable[[], str] = "",
    withheld: str = _UNSERVED_LEFT_WITHHELD,
) -> None:
    """Run `work()`, the removal of `count` rows that a write or delete by `op` leaves and
    that its request is not served (a version or a document under the other name, a key's
    versions a delete is not served, a block's row, an active record), which the same call
    over none of them never sends, on the request and before its answer, as private work.
    Its statements, under Postgres its commits included, count in no `ch` or `pg` part of
    `Server-Timing`, no figure of the ledger row and no step of the write trace, carry the
    op alone in `log_comment` (`ch.op_named`) and no request id, and record no span. Its
    notes reach no `degraded` (`degradations.scoped`), what it logs (a failure retiring a
    removed row's vectors or chunks among it) is logged once it ends for the operator from
    no request (`diagnostics.private_work` with `logs_apart`), and the request's memos it
    reads and fills are copies (`request_work.memos_apart`), so no later read of the
    request runs fewer statements for it. The request's time still includes it. A failure
    leaves what was not removed, for the key's next write or delete, and is logged for the
    operator from no request (`diagnostics.log_apart`), as `left` says, or as what it
    returns once the work stopped (by default, that `count` rows stay), with the op and
    the error. Where the request's diagnostics withhold lines (other private work, a
    request a mirror leg marked), what the work logs is dropped and the failure is the
    fixed text `withheld` alone. Outside a request (a worker's pass, the CLI) it runs as
    written, for no caller."""
    if not count:
        return
    try:
        with unserved_apart():
            await work()
    except Exception as e:  # noqa: BLE001 — the caller's own work stands; the rows stay
        said = left() if callable(left) else left
        stays = said or f"{count} row(s) the request is not served stay"
        log_apart(log, logging.WARNING, withheld, "%s: %s: %s", op, stays, error_summary(e))


async def supersede_unserved(rows: Sequence[MemoryRow], op: str) -> None:
    """`_tombstone_superseded` of `rows`, versions under the other name that the request
    is not served, on the request as private work (`remove_unserved`)."""
    await remove_unserved(op, len(rows), partial(_tombstone_superseded, rows, op))


async def supersede_others(pair: Pair[MemoryRow], rows: Sequence[MemoryRow], op: str) -> None:
    """Tombstone `rows`, versions of `pair` under the other name than the row `op` stored:
    those the request is served (`supersede_other_name`), then the rest as private work
    (`supersede_unserved`), so the request sends and counts what the same write with none
    of them does."""
    await supersede_other_name(pair.admitted(rows), op)
    await supersede_unserved(pair.hidden_of(rows), op)


# Not a setting: how many tombstones of hidden versions under the other name a process runs
# at once after the answer (`supersede_hidden`). Past it a write tombstones them on the
# request (`supersede_unserved`).
_HIDDEN_SUPERSEDES_MAX = 64
_superseding: set[asyncio.Task[Any]] = set()


async def supersede_hidden(rows: Sequence[MemoryRow], op: str) -> None:
    """`supersede_other_name` of `rows`, versions under the other name that the request
    is not served, which a write at a new key has none of, as the process's work after
    the answer rather than the request's. It is a task the request does not wait for
    (`after_write.schedule`, whose `drain` lets it land at shutdown), queued with no
    request bag bound, so it is no step of the request (`write_trace.timed_step`), and
    run uncounted (`ch.uncounted_in_request`) with a note list of its own
    (`degradations.scoped`): its statements, under Postgres its commit and the wait for
    its publication included, count for no request and add nothing to its time, carry
    the op and no request id in `system.query_log`, and record no span, and no note of
    it reaches the request's `degraded`. Its log lines, a failure's warning included,
    are logged once it ends, for the operator, from no request (`logs_apart`). The
    caller's row is stored first; a crash or a failure before the tombstone lands leaves
    two live versions, which reads resolve by the served one. At most
    `_HIDDEN_SUPERSEDES_MAX` run at once on a process: past it the write tombstones the
    versions on the request before it answers, as private work (`supersede_unserved`),
    so no bound leaves one live, and counts them by op
    (`loom.labels.supersede_on_request`). The bound is the process's alone, never the
    verdict steps' (`set_after_answer.answers_before_verdict`), which a later write
    would then wait for and answer."""
    if not rows:
        return
    loop = asyncio.get_running_loop()
    # A task of a closed loop never ends: only this loop's live ones count.
    _superseding.difference_update(
        [t for t in _superseding if t.done() or t.get_loop() is not loop]
    )
    if len(_superseding) >= _HIDDEN_SUPERSEDES_MAX:
        metrics.count_labels_supersede_on_request(op, len(rows))
        await supersede_unserved(rows, op)
        return
    with request_work.bind(None):
        task = after_write.schedule(_supersede_uncounted(rows, op), name=f"{op}.supersede-hidden")
    # Only narrows the type: `schedule` returns None with no running loop, and there is one.
    if task is not None:
        _superseding.add(task)
        task.add_done_callback(_superseding.discard)


async def _supersede_uncounted(rows: Sequence[MemoryRow], op: str) -> None:
    # In a copy of the request's context, which holds its request id: the lines are logged
    # from no request.
    with degradations.scoped(), uncounted_in_request(logs_apart=True):
        await supersede_other_name(rows, op)


# The label sets and removal entries this process stored or found live, so a later write
# of the same label writes neither again. Put only once both inserts were acknowledged.
# Each is keyed by its target's incarnation, which an erasure of the target moves before it
# deletes the target's label state. A removal entry counts as known only while the org's
# removal summary, as this process holds it, holds the entry live: a count that clears an
# entry moves the summary's watermark, and this process reads the summary again.
_known_sets: TtlCache[tuple[str, str, int, int], bool] = TtlCache(
    3600, name="memory.label_sets_written", maxsize=100_000
)
_known_removals: TtlCache[tuple[str, str, int, RemovalKey], bool] = TtlCache(
    3600, name="memory.label_removals_written", maxsize=100_000
)


def store_namespace(target: str, label: LabelSet) -> str:
    """Where a write of `label` into `target` is stored: the target's derived shadow when
    the label names a namespace or carries items (`stored_apart`), the target itself
    otherwise."""
    return naming.shadow_of(target) if label.stored_apart else target


def label_columns(label: LabelSet) -> dict[str, Any]:
    """The label columns of a head row the write stores. A dependent row (chunks,
    embeddings) takes `label_set_id` and `reach_removed` from its head."""
    return {
        "input_namespaces": list(label.entries),
        "label_set_id": label.label_set_id,
        "reach_removed": list(label.reach_removed),
        "derived_from_run": label.derived_from_run,
    }


async def record_write(
    org: str, target: str, label: LabelSet, *, actor: str, as_stored: bool = False
) -> None:
    """Store what a row of `label` written into `target` needs before the row: its label
    set under the target's shadow and each removal entry in the target's summary, by
    waited inserts (Postgres under its authority). A row is never stored without its
    entries; an entry whose row is not stored only adds a predicate. A label set the
    shadow holds live, or a removal entry the summary holds and no count cleared, is not
    written again, and an estimate is never lowered. A label set stored or made live again,
    or whose insert failed and so may have landed, moves the org's label set watermark,
    and a removal entry stored, or held live where this process's summary lacks it, moves
    its removal watermark, so every process reads them again. Raises
    `DerivationPendingError` when the target's label state cannot be read or a write
    fails, and before anything is stored when an entry or removal names a namespace at
    another incarnation than its current one (`_fenced`): nothing of the write is stored,
    and the caller retries. `as_stored`: the label of rows as they were stored, which a
    restore, an import, a declassification or a reconcile writes again, is stored whatever
    incarnation it names. A label this write's per-item reads settled stores its item set
    before anything else (`record_items`)."""
    incarnation = await _fenced(org, target, label, with_set=True, as_stored=as_stored)
    if label.attributed:
        await record_items(org, label)
    if incarnation is not None:
        await _record_entries(
            org, target, label, incarnation=incarnation, actor=actor, with_set=True
        )


async def record_carried(org: str, target: str, label: LabelSet, *, actor: str) -> None:
    """`record_write` for a stored label a write carries as it is: a rename's, as its row's
    (`_carried_over`), and a decision move's, as a change request ask's it copies into the
    other store of its collection (`decision_moves._carry_ask_labels`). Its item set, label
    set and removal entries are stored the same way, and its outcome is counted nowhere,
    since no per-item read of the write settled it (`loom.write.derived_from_mirror`)."""
    incarnation = await _fenced(org, target, label, with_set=True)
    if label.attributed:
        await record_items(org, label, counted=False)
    if incarnation is not None:
        await _record_entries(
            org, target, label, incarnation=incarnation, actor=actor, with_set=True
        )


async def record_removals(org: str, target: str, label: LabelSet, *, actor: str) -> None:
    """The item set of `label` when its per-item reads settled it, and its removal entries,
    stored as `record_write` stores them, for a write whose own transaction stores the
    label set with its row (a Postgres working-memory write). Raises
    `DerivationPendingError` as `record_write` does."""
    incarnation = await _fenced(org, target, label, with_set=False)
    if label.attributed:
        await record_items(org, label)
    if incarnation is not None:
        await _record_entries(
            org, target, label, incarnation=incarnation, actor=actor, with_set=False
        )


async def _fenced(
    org: str, target: str, label: LabelSet, *, with_set: bool, as_stored: bool = False
) -> int | None:
    """The target's incarnation, for a write that stores label state (its set when
    `with_set`, its removal entries); None for one that stores none. Unless `as_stored`,
    read in one statement with the incarnation of every namespace the label's entries and
    removals name, the label state the row needs too: one that names an earlier
    incarnation, of a label computed before an erasure of that namespace, refuses the write
    with `LABEL_ERASED_TEXT`, whether this process stored its set before or not. No reader
    holds that incarnation, and the erasure's step reads what the name reaches once, after
    it gives the name its new incarnation (`label_reach.erase_label_reached`), so a row
    stored now would stay after the erasure."""
    stores = (with_set and label.stored_apart) or bool(label.reach_removed)
    entries = () if as_stored else (*label.entries, *label.reach_removed)
    if not stores and not _entry_namespaces(entries):
        return None
    facts, stale = await _current(org, entries, target)
    if stale:
        raise DerivationPendingError(LABEL_ERASED_TEXT)
    return facts[target].incarnation if stores else None


class LabelErased(Exception):
    """A row about to be stored whose label names an incarnation an erasure replaced since
    the label was computed, or a label set its shadow holds no more: no reader holds it,
    so the row is not stored."""


async def erased_since(org: str, entries: Iterable[str]) -> bool:
    """Whether a label or removal entry of `entries` names an incarnation an erasure
    replaced (`domain.labels.stale_entry`), read in one statement; False when none names a
    namespace. A writer whose insert comes long after its label was computed and checked
    (`record_write`), past a model call, page fetches or an embedding call, or in a retry,
    asks again right before it. DerivationPendingError (`LABEL_STATE_TEXT`) when the
    incarnations cannot be read."""
    named = tuple(entries)
    if not _entry_namespaces(named):
        return False
    return (await _current(org, named))[1]


async def set_erased_since(org: str, shadow: str, columns: Mapping[str, Any]) -> bool:
    """`erased_since` for a dependent row of `shadow` with the label `columns`
    (`label_scope.DEPENDENT_COLUMNS`): its removal entries and the entries of its label
    set, as this process's copy of the shadow's live sets holds them
    (`namespace_labels.shadow_sets`), or else as that one set read by id
    (`namespace_labels.live_sets_by_id`), for a set stored since the copy was read or past
    those a read loads. True too when the shadow holds the set no more, since no read
    serves its rows then. DerivationPendingError (`LABEL_STATE_TEXT`) when the sets cannot
    be read."""
    set_id = u64(int(columns.get("label_set_id") or 0))
    entries: tuple[str, ...] = ()
    if set_id:
        try:
            held = (await namespace_labels.shadow_sets(org, [shadow]))[shadow]
            found = next((s for s in held.sets if s.label_set_id == set_id), None)
            if found is None:
                read = await namespace_labels.live_sets_by_id(org, shadow, [set_id])
                found = next((s for s in read if s.label_set_id == set_id), None)
        except Exception as e:  # any failure: a row whose label is unknown is not stored
            raise DerivationPendingError(LABEL_STATE_TEXT) from e
        if found is None:
            return True
        entries = found.entries
    return await erased_since(org, (*entries, *(columns.get("reach_removed") or ())))


def _entry_namespaces(entries: Iterable[str]) -> list[str]:
    """The namespaces label or removal `entries` name, sorted, each once."""
    return sorted({label_scope.removal_parts(e)[0] for e in entries if not is_person_entry(e)})


async def _current(
    org: str, entries: Sequence[str], *also: str
) -> tuple[Mapping[str, NamespaceLabelFacts], bool]:
    """The label facts of `also` and of each namespace `entries` name, read in one
    statement (`namespace_labels.facts`), and whether an entry names an incarnation other
    than its namespace's current one. DerivationPendingError (`LABEL_STATE_TEXT`) when
    unread."""
    named = _entry_namespaces(entries)
    try:
        facts = await namespace_labels.facts(org, [*also, *named])
    except LabelStateUnavailable as e:
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    return facts, bool(stale_entry(entries, {n: facts[n].incarnation for n in named}))


async def _record_entries(
    org: str, target: str, label: LabelSet, *, incarnation: int, actor: str, with_set: bool
) -> None:
    """`record_write` past the item set, under the target's `incarnation`: the label set
    (when `with_set`) and the removal entries."""
    shadow = naming.shadow_of(target)
    keys = [label_scope.removal_parts(e) for e in label.reach_removed]
    try:
        live = await namespace_labels.live_removals(org, target) if keys else None
    except LabelStateUnavailable as e:
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    set_key = (org, shadow, incarnation, label.label_set_id)
    new_set = with_set and label.stored_apart and _known_sets.get(set_key) is None
    held = live or frozenset()
    new_keys = [
        k
        for k in keys
        if k not in held or _known_removals.get((org, target, incarnation, k)) is None
    ]
    if not new_set and not new_keys:
        return
    writes: list[Awaitable[Any]] = [_write_removals(org, target, new_keys, actor)]
    if new_set:
        writes.append(_write_set(org, shadow, label, actor))
    # Both inserts run to their end, and what either stored is announced when the other
    # failed: the retry finds a stored set live and stores nothing, so it never announces
    # it. Every process reads the summary again at its next poll, and the sets.
    done = await asyncio.gather(*writes, return_exceptions=True)
    stored = not isinstance(done[0], BaseException)
    try:
        lacked = live is not None and any(k not in live for k in new_keys)
        if done[0] is True or (stored and lacked):
            await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
        # A set insert that failed may have landed, and its retry would find the set live.
        if new_set and done[1] is not False:
            await grant_cache.changed(org, kind=namespace_labels.SETS)
            namespace_labels.drop_shadow_sets(org, shadow)
        for result in done:
            if isinstance(result, BaseException):
                raise result
    except Exception as e:  # any failure: an entry not stored stores no row, the caller retries
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    if new_set:
        _known_sets.put(set_key, True)
    for k in new_keys:
        _known_removals.put((org, target, incarnation, k), True)


async def set_stored(org: str, target: str) -> None:
    """Announce a label set that a Postgres transaction stored, or made live again, under
    `target`'s shadow with the row that carries it, or may have stored when its commit's
    answer was lost: every process reads the shadow's sets again, as after `record_write`.
    The row is stored by then, so a watermark not moved is logged, not raised."""
    try:
        await grant_cache.changed(org, kind=namespace_labels.SETS)
    except Exception as e:  # noqa: BLE001 — the row landed; the TTL bounds the sets elsewhere
        log.warning("label sets: watermark for org %s not moved: %s", log_value(org), log_value(e))
    namespace_labels.drop_shadow_sets(org, naming.shadow_of(target))


async def item_set_for(org: str, items: Collection[label_scope.ItemRef]) -> int:
    """The id the item set of `items` is stored under (0 for none): its first generation
    no whole purge retired (`label_scope.item_set_id`), so a label that carried a retired
    set stays unreadable whatever is written at the address later. Raises
    `DerivationPendingError` when the read fails; ValueError, before any read, for an
    item `label_scope.item_key` refuses."""
    set_id = label_scope.item_set_id(items)
    if not set_id:
        return 0
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    try:
        generation = 0
        while await store.retired(org, set_id):
            generation += 1
            set_id = label_scope.item_set_id(items, generation)
    except Exception as e:  # any failure: a set of unknown id names no row, the caller retries
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    return set_id


async def whole_item_sets(org: str, ids: Iterable[int]) -> dict[int, tuple[ItemRef, ...]]:
    """Those of `ids`, the item sets of task and run lines, that hold every item they were
    stored with, each with its items, sorted. A line keeps no count of its items, as a
    label set does (`namespace_labels.as_counted`), so a set is whole when its items give
    its id at the first generation no whole purge had retired when it was stored
    (`item_set_for`); a retired generation stays retired. A set holding no item or the
    retired marker is left out, and so is one an erasure of a mirror cut short, whose
    items give another id. A set whose items give its id at once costs no read; the rest
    read the sets their items would be stored under, one round per generation, through
    the request's item sets (`namespace_labels.item_sets`). Raises what a read raises."""
    sets = await namespace_labels.item_sets(org, ids)
    whole: dict[int, tuple[ItemRef, ...]] = {}
    pending = {
        i: items for i, items in sets.items() if items and label_scope.RETIRED_ITEM not in items
    }
    generation = 0
    while pending:
        at = {i: label_scope.item_set_id(items, generation) for i, items in pending.items()}
        whole.update((i, pending.pop(i)) for i, stored_as in at.items() if stored_as == i)
        if not pending:
            break
        # Another id at this generation: the set was stored past it only if it is retired.
        earlier = await namespace_labels.item_sets(org, (at[i] for i in pending))
        pending = {
            i: items
            for i, items in pending.items()
            if label_scope.RETIRED_ITEM in earlier.get(at[i], ())
        }
        generation += 1
    return whole


async def record_item_set(org: str, items: Collection[label_scope.ItemRef]) -> int:
    """Store the item set of `items` under its id (`item_set_for`) and answer that id (0
    for none), the one a label that carries them names, before that label set and before
    any row that carries it, by a waited insert (Postgres under its authority). No process
    remembers a set as stored, since a purge in any process can retire it. Raises
    `DerivationPendingError` when a read or the write fails: the caller stores neither,
    and retries; ValueError, before any read, for an item `label_scope.item_key` refuses;
    and under the Postgres authority ValidationError (422) for an item it cannot store
    (`pg.refuse_unstorable`), which no retry stores."""
    set_id = await item_set_for(org, items)
    if set_id:
        await _insert_items(org, set_id, items)
    return set_id


async def record_opaque_item_set(org: str, items: Collection[label_scope.ItemRef]) -> int:
    """Store `items` as an item set under a new random id, which no item key derives, and
    answer that id: what a record read by people the items' lists may not admit names, since
    a set's own id is a digest of its item keys that a guessed item can be checked against.
    No label set names it, so the first boot under the Postgres memory authority copies it
    as the record names it (`label_state_boot`), and an erasure of an item's document or
    mirror reaches it as it reaches every item set. Raises `DerivationPendingError` when
    the insert fails."""
    set_id = secrets.randbits(64) or 1
    await _insert_items(org, set_id, items)
    return set_id


async def record_items(org: str, label: LabelSet, *, counted: bool = True) -> None:
    """Store the item set of `label`, which this write's per-item reads settled
    (`LabelSet.attributed`), under the id it names, before its label set and any row that
    carries it, and count the write's outcome by writer kind: when the write that stores
    it is past its checks (a precondition, a quota, a conflict), right before its row. So
    a write counts each attempt at its row: one whose commit sends it back to its checks
    (a moved verdict, a moved admission) counts again, and one its commit refuses has
    counted. Raises `DerivationPendingError` when the insert fails: nothing of the write is
    stored, and the caller retries; ValidationError as `record_item_set` does. Not
    `counted`, as `_settled_label` takes it, for a label no per-item read of its write
    settled (`record_carried`): the set is stored and nothing is counted."""
    await _insert_items(org, label.item_set_id, label.items)
    if counted and label.resolved is not None:
        metrics.count_write_derived_from_mirror(label.resolved.outcome, label.writer_kind)


async def _insert_items(org: str, set_id: int, items: Collection[label_scope.ItemRef]) -> None:
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    try:
        await store.insert_set(org, set_id, items)
    except ValidationError:
        raise  # refused for good: a retry would send the same item
    except Exception as e:  # a set not stored names no row: the caller retries
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e


async def sets_carrying(
    org: str, items: Collection[label_scope.ItemRef]
) -> dict[tuple[str, int], frozenset[label_scope.ItemRef]]:
    """(shadow, label set id) -> those of `items` its item set holds, for each live label
    set whose item set holds one: the item sets that hold one (`items_held`, through their
    item indexes), then the label sets that carry those sets, from Postgres under its
    authority. What finds the rows whose label carries one of a person's items. Raises
    what a read raises."""
    on_pg = pg.enabled()
    held = await (label_item_sets_pg if on_pg else label_item_sets).items_held(org, items)
    if not held:
        return {}
    carried = await (label_sets_pg if on_pg else label_sets).carrying(org, held)
    return {(shadow, label_set_id): held[set_id] for shadow, label_set_id, set_id in carried}


async def rows_carrying_items(
    org: str, items: Collection[label_scope.ItemRef], limit: int
) -> tuple[int, bool]:
    """How many live rows carry a label whose item set holds one of `items`, at most
    `limit`, and whether more do: what a retirement of the items leaves served to nobody.
    No label scope: the caller is told counts alone."""
    from server.memory.store import label_item_upkeep

    by_shadow: dict[str, list[int]] = {}
    for shadow, set_id in sorted(await sets_carrying(org, items)):
        by_shadow.setdefault(shadow, []).append(set_id)
    counted = 0
    for shadow, set_ids in by_shadow.items():
        rows = await label_item_upkeep.rows_carrying(org, shadow, set_ids, limit - counted + 1)
        counted += len(rows)
        if counted > limit:
            return limit, True
    return counted, False


# A re-point's label sets name no principal: `worker:` is a kind no token's actor takes, and
# `process:items-repoint` would read as a service account of that name (`trust.subject_of`).
REPOINT_ACTOR: Final = "worker:items-repoint"


async def repoint_items(org: str, mapping: Mapping[ItemRef, ItemRef]) -> int:
    """Re-point the per-item labels that carry an item of `mapping` to the item it maps to,
    for a source retired in favour of a survivor that holds the same documents. Each live
    label set that carries a mapped item (`sets_carrying`) is stored again with its item
    set's items mapped (`record_item_set`, then the label set under its `label_identity`),
    and each live row of its shadow that carries it gets a new version under the new set,
    every other column as it was, held to the head it read (`build_memory_version_row`),
    with its vectors and chunks relabelled as a declassification relabels them. The rows
    then read under the survivor's lists. A set that lost an item for good (it carries
    `RETIRED_ITEM`) is left as it is: no list admits it again. A row whose head moved since
    it was read is left to the next call. Returns the rows re-pointed. Raises what a read
    or a write raises: what was re-pointed stays so, and a call again re-points the rest."""
    moved = _moved(mapping)
    if not moved:
        return 0
    done = 0
    for shadow, old_set in sorted(await sets_carrying(org, moved)):
        found = await _repointable(org, shadow, old_set)
        if found is None:
            continue
        items, entries = found
        new_items = tuple(sorted({moved.get(i, i) for i in items}))
        label = LabelSet(
            entries=tuple(entries),
            reach_removed=(),
            writer_rule="",
            writer_kind="",
            items=new_items,
            item_set_id=await record_item_set(org, new_items),
        )
        if await _write_set(org, shadow, label, REPOINT_ACTOR):
            await set_stored(org, naming.target_of(shadow))
        done += await _repoint_rows(org, shadow, old_set, label.label_set_id)
    return done


async def repoint_left(org: str, mapping: Mapping[ItemRef, ItemRef]) -> bool:
    """Whether a live row still carries a label set that `repoint_items` re-points for
    `mapping`: one it left because the row's head moved or its write was contended, which
    a call again re-points. A set it leaves as it is is not counted."""
    from server.memory.store import label_item_upkeep

    for shadow, label_set_id in sorted(await sets_carrying(org, _moved(mapping))):
        if await label_item_upkeep.rows_carrying(
            org, shadow, [label_set_id], 1
        ) and await _repointable(org, shadow, label_set_id):
            return True
    return False


def _moved(mapping: Mapping[ItemRef, ItemRef]) -> dict[ItemRef, ItemRef]:
    return {
        old: new for old, new in mapping.items() if old != new and old != label_scope.RETIRED_ITEM
    }


async def _repointable(
    org: str, shadow: str, label_set_id: int
) -> tuple[tuple[ItemRef, ...], tuple[str, ...]] | None:
    """The items and entries of a label set of `shadow` that a re-point stores again; None
    for one it leaves as it is: a set that lost an item for good (it carries
    `RETIRED_ITEM`), which no list admits again, or one whose item set or entries are not
    found."""
    item_set, items = await items_of_set(org, shadow, label_set_id)
    entries = (await namespace_labels.sets_by_id(org, shadow, [label_set_id])).get(label_set_id)
    if not item_set or label_scope.RETIRED_ITEM in items or entries is None:
        return None
    return items, entries


async def _repoint_rows(org: str, shadow: str, old_set: int, new_set: int) -> int:
    """Store a new version of each live row of `shadow` under `old_set`, under `new_set`, a
    page at a time; how many were."""
    import server.memory.store as memory_repo
    from server.core.ch import get_client
    from server.memory.app import publish_requests
    from server.memory.store import label_item_upkeep
    from server.memory.store.pg_memory import AdmissionContendedError
    from server.memory.store.rows import version_over

    done = 0
    skipped: set[str] = set()
    ch = get_client()
    while True:
        rows = await label_item_upkeep.rows_carrying(org, shadow, [old_set])
        ids = [r.memory_id for r in rows if r.memory_id not in skipped]
        if not ids:
            return done
        heads = await memory_repo.heads_by_ids_for_write(org, shadow, ids, strong=True)
        for memory_id in ids:
            head = heads.get(memory_id)
            if head is None or int(head.label_set_id or 0) != old_set:
                skipped.add(memory_id)
                continue
            new = memory_repo.build_memory_version_row(
                head,
                version=version_over(head),
                updated_at=memory_repo.written_now(),
                label_set_id=new_set,
            )
            try:
                await memory_repo.insert_versions_over_heads([new], [head], ch=ch, exact=True)
            except AdmissionContendedError:
                skipped.add(memory_id)
                continue
            done += 1
            await publish_requests.withdraw_on_revision(org, head, new)
            await relabel_in_place(
                head,
                version=new["version"],
                label_set_id=new_set,
                reach_removed=head.reach_removed,
                ch=ch,
                op="item re-point",
            )


async def relabel_in_place(
    row: Any,
    *,
    version: int,
    label_set_id: int,
    reach_removed: Sequence[str],
    ch: Any,
    op: str,
) -> None:
    """Relabel what `row` feeds once its version `version` is stored where it is under the
    label set `label_set_id` and `reach_removed` (a declassification that leaves the row in
    place, an item re-point): the vectors of its key re-emitted under that label, at
    `version` when its content hash is a real one, then its own chunks
    (`set_chunks.relabel_row_chunks`). A vector failure is logged under `op` and leaves them
    under the old label, served to fewer readers, never more."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks
    from server.memory.domain.redaction_lineage import is_content_hash

    identity = (row.org, row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)
    hashes = {identity: row.content_sha256} if is_content_hash(row.content_sha256) else {}
    mirror: dict[str, Any] = {"label_set_id": label_set_id, "reach_removed": list(reach_removed)}
    if hashes:
        mirror["version"] = version
    try:
        await memory_repo.reemit_embedding_rows_for_keys(
            [(identity, mirror)], ch=ch, of_content=hashes
        )
    except Exception as e:  # noqa: BLE001 — the row's new version stands; its old vectors serve fewer readers
        log.warning("%s: vector relabel failed (non-fatal): %s", op, type(e).__name__)
    await set_chunks.relabel_row_chunks(
        row, label_set_id=label_set_id, reach_removed=reach_removed, ch=ch
    )


async def _write_set(org: str, shadow: str, label: LabelSet, actor: str) -> bool:
    """Store the set of `label` under `shadow` unless the shadow holds it live; whether it
    was stored or made live again, keeping what the shadow held of it but `removed`."""
    set_id, entries = label.label_set_id, label.entries
    items = {"item_set_id": label.item_set_id, "item_count": len(label.items)}
    if pg.enabled():
        return await label_sets_pg.insert_set(org, shadow, set_id, entries, actor=actor, **items)
    held = await label_sets.stored_set(org, shadow, set_id)
    if held is not None and not held["removed"]:
        return False
    await label_sets.insert_set(org, shadow, set_id, entries, actor=actor, held=held, **items)
    return True


async def _write_removals(org: str, target: str, keys: list[RemovalKey], actor: str) -> bool:
    """Store the entries of `keys` the summary lacks or holds cleared; whether one was. An
    entry written again keeps what the summary held of it but `cleared`."""
    if not keys:
        return False
    if pg.enabled():
        return await label_sets_pg.insert_removals(org, target, keys, actor=actor)
    held = await label_sets.removal_entries(org, target, keys)
    stale = [(k, held.get(k)) for k in keys if k not in held or held[k].cleared]
    await label_sets.insert_removals(org, target, stale, actor=actor)
    return bool(stale)


def carries_label(label: LabelSet) -> bool:
    """Whether a write of `label` stores label columns: it names an entry, carries items
    or drops an entry."""
    return label.stored_apart or bool(label.reach_removed)


async def entry_label(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None, served: Any = None
) -> LabelSet | ValidationError:
    """`label_for_write` for one entry of a bulk write, over the version it replaces when
    that version is served to the writer (`replaced`, and with its items `served`, the
    row: `with_revised_items`): its label, or the 422 that refuses that entry alone. A 503
    (a record or label state that could not be read, a fleet still upgrading) refuses the
    whole call."""
    try:
        label = await label_for_write(ctx, declared, replaced=replaced)
        if served is None:
            return label
        return await with_revised_items(ctx.org, label, served, ctx=ctx)
    except ValidationError as e:
        return e


def past_alone_max() -> ValidationError:
    """The refusal of a bulk entry to write alone (a label that names or drops a namespace,
    over its own or the version it replaces) past the first `ALONE_MAX` of its call: each
    is a single write, with its own embedding, check and inserts. It refuses that entry
    alone, before any write; the call's other entries are stored."""
    return ValidationError(
        ALONE_MAX_TEXT.format(limit=ALONE_MAX),
        reason=ALONE_OVER_LIMIT,
        limit=ALONE_MAX,
    )


def refusal_text(e: LoomServerError) -> str:
    """The message of the refusal `e` as the request's transport words it: over MCP its
    `mcp_message` when it has one, which names only the fields MCP lists."""
    said = getattr(e, "mcp_message", "")
    if said and call_transport() == "mcp":
        return str(said)
    return str(e.to_detail().get("message") or "")


def refused_detail(e: HTTPException | LoomServerError) -> dict[str, Any]:
    """The wire detail of the 4xx `e` that refused a bulk entry, for its label or its write
    alone, or of the 5xx that left it unwritten, with a code and a message: a Loom error's
    message as the request's transport words it (`refusal_text`), a detail that is text as
    the message, and the status as the code of a detail that names none."""
    if isinstance(e, LoomServerError):
        detail = {**e.to_detail(), "message": refusal_text(e)}
    elif isinstance(e.detail, Mapping):
        detail = dict(e.detail)
    else:
        detail = {"message": str(e.detail or "")}
    return {**detail, "code": str(detail.get("code", "")) or str(e.status_code)}


# The codes whose `reason` is a word the server chose. Any other's can be text a person
# wrote, as a lock's and a blacklist entry's are.
_REASONED: Final = frozenset(
    {"AUTH_INSUFFICIENT", "DRAFT_LIMIT", "OVERLOADED", "PRECONDITION_FAILED", "VALIDATION_FAILED"}
)
_WORD: Final = re.compile(r"[a-z][a-z0-9_]*")


def refusal_word(code: str, reason: str) -> str:
    """The one word that says why a bulk entry was refused: the refusal's `reason` where it
    is a word of the server's own, else its `code`."""
    return reason if code in _REASONED and _WORD.fullmatch(reason) else code


def reply_fields(label: LabelSet, *, stored: bool) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed, and the
    namespaces the label of the row it `stored` names: none when it stored no row (a merge,
    a restatement or a dry run)."""
    return {
        "label_checked": label.checked,
        "input_namespaces": list(label.names) if stored else [],
    }


def row_fields(label: LabelSet, *, stored: bool) -> dict[str, Any]:
    """The answer fields of a row the write stored under `label`: `reply_fields` and its
    per-item outcome (`per_item_fields`), which a dry run answers too."""
    return {**reply_fields(label, stored=stored), **per_item_fields(label)}


def answer_fields(label: LabelSet, *, stored: bool) -> dict[str, Any]:
    """The answer fields of a write that stores one row under `label`: `row_fields`, and
    `applied` when its per-item outcome was served otherwise (`per_item_applied`)."""
    return {**row_fields(label, stored=stored), "applied": per_item_applied([label])}


def count_stored(op: str, label: LabelSet) -> None:
    """Count a stored write that rests on what it declared: one declared as content from
    outside Loom, sent (`external`) or an ingest op's own (`implicit`), or one declared
    complete; and a bot's write whose label left out what only its token run read."""
    if label.declaration in ("external", "implicit"):
        metrics.count_write_label_declared_empty(op, label.declaration)
    elif label.declaration == "complete":
        metrics.count_write_derivation_declared_complete(op)
    if label.token_run_excluded:
        metrics.count_write_token_run_excluded(op)


def audit_fields(label: LabelSet | None) -> dict[str, Any]:
    """The label fields of a write's audit row, when its wire handler computed a label:
    the writer rule and kind, whether the label was computed, the declaration it rests on,
    the run it cites, and, when there are any, the `derived_from` references it sent
    (`audited_refs`), the namespaces only a bot's token run read (`token_run_excluded`),
    those a declared-complete label leaves out (`excluded_reads`) and a public client's bot
    (`act`)."""
    if label is None:
        return {}
    out: dict[str, Any] = {
        "writer_rule": label.writer_rule,
        "writer_kind": label.writer_kind,
        "label_checked": label.checked,
        "declaration": label.declaration,
        "derived_from_run": label.derived_from_run,
    }
    if label.derived_from:
        out["derived_from"] = audited_refs(label)
    if label.token_run_excluded:
        out["token_run_excluded"] = list(label.token_run_excluded)
    if label.excluded_reads:
        out["excluded_reads"] = list(label.excluded_reads)
    if label.act:
        out["act"] = label.act
    return out


def audited_refs(label: LabelSet) -> list[str]:
    """The `derived_from` references of `label` its write's audit row keeps: every one,
    unless the label carries per-item items, when its documents' (`knowledge:`) are left
    out. A stored write whose own read resolves a citation to a per-item item carries that
    item (`resolve_outcome`); one it does not resolve, as of an item whose list no longer
    admits the writer, adds no item, as a missing document adds none. A reference names
    its document by an address, which can end in an upstream title's words, while
    `loom.audit_log` outlives the item and every erasure. The label does not say which
    reference reached which item, so every document reference of such a write is left
    out; one of any other write stays, for the cited items of `governance.labelled_list`
    (`declassify.cited`). A memory key stays."""
    if not label.items:
        return list(label.derived_from)
    return [r for r in label.derived_from if parse_ref(r).kind != "knowledge"]


# What `audit_fields` says, past the writer rule and kind, of a label computed from the
# writer's reads alone.
_FROM_READS: Final[dict[str, Any]] = {
    "label_checked": True,
    "declaration": "",
    "derived_from_run": "",
}


# The label fields of a bulk write that are its call's, not an entry's: the writer rule and
# kind, and a public client's bot.
_CALL_FIELDS: Final = ("writer_rule", "writer_kind", "act")
# The stored entries one bulk write's audit row names, at most; its `count` counts them all.
AUDITED_ENTRIES: Final = 200


def bulk_audit_fields(
    entries: Sequence[tuple[str, LabelSet]], *, most: int | None = None
) -> dict[str, Any]:
    """The label fields of a bulk write's one audit row over its stored `entries` (key,
    label): those of the call (the writer rule and kind, a public client's bot),
    `token_run_excluded` once when every entry leaves out the same namespaces of the token
    run, and by key the other fields (`audit_fields`) of each entry whose label is not
    computed from the writer's reads alone: one it declared, one that cites a run or
    items, and each whose `token_run_excluded` is not every entry's. `most`: of the first
    that many such entries alone, for a row that names no entry besides them (a source
    worker's batch). A row that names its first `AUDITED_ENTRIES` entries
    (knowledge.bulk_add, memory.bulk_set) passes those entries and no bound, so each label
    it keeps is a named entry's."""
    rows = [(key, audit_fields(label)) for key, label in entries]
    out: dict[str, Any] = {}
    for _, fields in rows:
        out.update((name, fields.pop(name)) for name in _CALL_FIELDS if name in fields)
    # The token run is the call's, but each entry's label keeps what it names of it.
    excluded = {tuple(fields.get("token_run_excluded", ())) for _, fields in rows}
    if len(excluded) == 1:
        for _, fields in rows:
            fields.pop("token_run_excluded", None)
        if shared := excluded.pop():
            out["token_run_excluded"] = list(shared)
    declared = dict(islice(((k, f) for k, f in rows if f != _FROM_READS), most))
    if declared:
        out["labels"] = declared
    return out


# --- Derived rows ------------------------------------------------------------------------


async def derivation_gated() -> bool:
    """Whether every live build carries a derived row's removals
    (`label_scope.DERIVED_LABEL_MIGRATION`); an unread fleet answers False. Read once per
    pass: before it, a row that carries removals feeds no derivation."""
    return await derivation_fleet_state() is True


async def derivation_fleet_state() -> bool | None:
    """`derivation_gated`, None for a fleet that cannot be read: for a caller that undoes
    what a derivation wrote while the gate is shut, which an unread fleet must not."""
    return await instances.fleet_state_cached(label_scope.DERIVED_LABEL_MIGRATION)


def derive_from[R: Mapping[str, Any]](worker: str, rows: Sequence[R], *, gated: bool) -> list[R]:
    """The rows of `rows` `worker` may derive from (`rules.derivable`), the rest counted in
    `loom.labels.derivation_skipped`."""
    kept, skipped = rules.derivable(rows, gated=gated)
    if skipped:
        metrics.count_labels_derivation_skipped(worker, skipped)
        log.debug(
            "%s: %d labelled or removal-carrying row(s) left out of a derivation", worker, skipped
        )
    return kept


# --- Erasure of a label namespace -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reached:
    """What an erasure of a label namespace reaches in one other namespace: its rows of a
    label set naming it, and those carrying a removal entry naming it."""

    label_set_ids: tuple[int, ...] = ()
    entries: tuple[str, ...] = ()


async def label_reached_rows(org: str, names: Sequence[str], *, before: int) -> dict[str, Reached]:
    """What an erasure of the label namespaces `names` reaches outside them and their
    shadows, which the namespace steps erase: each shadow holding a label set with an entry
    naming one of them, and each target (and its shadow) whose summary holds a removal
    entry naming one, at every incarnation below `before`, so a later erasure of a name
    still reaches rows an earlier one left. A row of namespace `n` is reached when
    `label_set_id IN sets OR hasAny(reach_removed, entries)` holds for `n`'s `Reached`."""
    shadows = [naming.shadow_of(n) for n in names]
    store = label_sets_pg if pg.enabled() else label_sets
    sets: dict[str, set[int]] = {}
    entries: dict[str, set[str]] = {}
    for shadow, set_id in await store.sets_naming(org, names, shadows, before):
        sets.setdefault(shadow, set()).add(set_id)
    for target, entry in await store.entries_naming(org, names, before):
        for n in (target, naming.shadow_of(target)):
            entries.setdefault(n, set()).add(entry)
    return {
        n: Reached(tuple(sorted(sets.get(n, ()))), tuple(sorted(entries.get(n, ()))))
        for n in sorted({*sets, *entries} - {*names, *shadows})
    }


async def reach_plan(org: str, reached: Mapping[str, Reached]) -> dict[str, Any]:
    """Which of `reached` the current request may erase, taken at request time, since a
    saga step runs with no token: every row (`"org"`) with auth off or for an org-wide
    admin; else, for each reached namespace whose target the caller administers, the label
    set ids of its rows the caller's label scope admits (0 for a target's unlabelled rows,
    a shadow's readable sets, of which the label scope loads at most
    `namespace_labels.SETS_READ_MAX`, 50,000), at most `label_removals_max` of them. A row
    the plan leaves out stays, counted as outside the erasure's scope. A retryable 503
    `grants_unread` when a target's admin check could not be read, or when the label scope
    of a target's shadow is not whole (`shadows_unread`: its sets, or the grant of a
    namespace one names, could not be read; `label_reached_rows` reaches a target only with
    its shadow): the saga keeps the plan for every run and replay, so it never leaves out a
    target or a set because a read failed."""
    from server.auth import authz
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None or authz.org_reach(auth, org):
        return {"label_reach": "org"}
    plan: dict[str, list[int]] = {}
    room = settings.label_removals_max
    for target in sorted({naming.target_of(n) for n in reached}):
        if room <= 0:
            break
        administers = await authz.row_reach(org, target, Role.ADMIN)
        if administers is None:
            raise BackendUnavailableError(
                REACH_PLAN_UNREAD_TEXT, reason="grants_unread", retryable=True
            )
        if not administers:
            continue
        scope = await label_scope.scope(org, [target])
        if scope.shadows_unread:
            raise BackendUnavailableError(
                REACH_PLAN_UNREAD_TEXT, reason="grants_unread", retryable=True
            )
        for n in (target, naming.shadow_of(target)):
            if (r := reached.get(n)) is None:
                continue
            readable = {0} if n == target else set(scope.shadows.get(n, ()))
            # A row reached by a removal entry may carry any set the caller reads.
            ids = readable if r.entries else readable & set(r.label_set_ids)
            plan[n] = sorted(ids)[:room]
            room -= len(plan[n])
    return {"label_reach": plan}


# Each target's lapsed removal entries as `view_of` read them, kept for the rows of one
# answer: an answer of many rows reads each of its targets' once.
Lapses = dict[str, Mapping[str, tuple[Removal, LapseReason]]]


async def view_of(
    org: str,
    row: LabelledRow | Mapping[str, Any],
    lapses: Lapses | None = None,
    *,
    disclosable: bool = False,
) -> LabelView | None:
    """The label a read serves with `row`, a row the reader is served: its label
    namespaces, whether its label holds a person's entry, and its removal entries that
    lapsed whose namespace the reader holds, each with why. For a memory row
    (`disclosable`) that carries items, what the caller may do with them
    (`disclosure.row_facts`). None for a row with neither a label entry, a lapsed entry nor
    such a fact: no reader learns of a label from a row it is not served. An answer of many
    rows passes one `lapses` for them all."""
    from server.auth import authz
    from server.memory.app import disclosure

    entries, removed = rules.row_label(row)
    facts = (
        await disclosure.row_facts(
            org,
            str(rules.column(row, "namespace") or ""),
            entries,
            int(rules.column(row, "label_set_id", 0) or 0),
            str(rules.column(row, "memory_id", "") or ""),
            hash_text(rules.column(row, "content_sha256", "")),
            memory_type=str(rules.column(row, "memory_type", "") or ""),
            tags=list(rules.column(row, "tags", ()) or ()),
        )
        if disclosable
        else disclosure.NO_FACTS
    )
    offered = facts != disclosure.NO_FACTS
    if not entries and not removed and not offered:
        return None
    lapsed: list[LapsedEntry] = []
    if removed:
        target = naming.target_of(str(rules.column(row, "namespace") or ""))
        held = None if lapses is None else lapses.get(target)
        if held is None:
            try:
                held = await namespace_labels.lapses(org, target)
            except LabelStateUnavailable:
                held = {}  # nothing is shown as lapsed while the summary cannot be read
            if lapses is not None:
                lapses[target] = held
        for e in removed:
            if e not in held:
                continue
            removal, reason = held[e]
            if await authz.row_reach(org, removal.namespace, Role.VIEWER) is True:
                lapsed.append(LapsedEntry(namespace=removal.namespace, reason=reason))
    names, person = label_scope.label_names(entries)
    if not names and not person and not lapsed and not offered:
        return None
    return LabelView(
        namespaces=names,
        person_only=person,
        lapsed=lapsed,
        can_disclose=facts.can_disclose,
        disclosure_target=facts.disclosure_target,
        can_share=facts.can_share,
        can_request_publication=facts.can_request_publication,
    )
