"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

Every op marked `stores_content` or `ingest` computes it in its wire handler, before any
lock or retry (`label_for_write`), one entry at a time on a bulk op, where the request's
run evidence is read once for all entries (`one_call`). An ingest op declares an implicit
`labels: []`, used only when neither the request's run nor its token's run recorded a
read; a source that carries content built from Loom reads refuses an entry that declares
nothing (`source_entry_declaration`). The evidence is the request's run and the
runs it continues; for a bot, the run of its token for the write's delegator and audience,
used only when the run recorded nothing; the run the write cites (`derived_from_run`),
once the writer may cite it; the items `derived_from` names that the writer reads; and the
namespaces `labels` declares. The pure rules (`server.memory.domain.labels.compute`) drop
what every reader of the target reaches anyway, and refuse a label that names an access
mirror or more namespaces than `write_label_max_namespaces`, and a bot's write that
declares no derivation.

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
answer says which (`reply_fields`, `per_item_applied`). A revision keeps the items of the
version it replaces (`with_revised_items`). Nothing carrying items is stored before every
live build reads and erases such rows (`per_item_ready`).
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from urllib.parse import urlencode

from server.auth import aliases, machines, namespace_labels, own_namespace, reach
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import grant_cache, label_scope, naming, pg, request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivedFromMirrorError,
    LabelTooWideError,
    LoomServerError,
    PerItemLabelOverLimitError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import ItemRef, LapseReason, Removal, RemovalRule
from server.core.read_envelope import Applied
from server.core.ttl_cache import TtlCache
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.identity.app import readers
from server.knowledge.app import item_check
from server.knowledge.domain.sources import KnowledgeSource, json_object
from server.memory.api.models_declassify import LabelView, LapsedEntry
from server.memory.api.models_labels import (
    DERIVED_FROM_REFS_MAX,
    WITHHELD_MESSAGES,
    KeptIn,
    WayForward,
    Withheld,
)
from server.memory.app import run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Outcome,
    Pair,
    Principal,
    Refusal,
    Resolved,
    RevisedRow,
    RowLabel,
    TargetFacts,
    ns_of,
)
from server.memory.domain.run_reads import READS_MAX, WRITER_KEY_PREFIX, RunReads, entry_text
from server.memory.store import label_item_sets, label_item_sets_pg, label_sets, label_sets_pg
from server.memory.store.label_sets import RemovalKey
from server.observability import metrics, run_context
from server.observability.invocation import call_transport
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.api.models_labels import LabelFields
    from server.memory.store import Identity, MemoryRow
    from server.memory.store.records import ActiveRecord
    from server.operations.base import Operation

DERIVATION_REQUIRED_TEXT: Final = (
    "This bot write declares no derivation and its run recorded no read: send derived_from, "
    "derived_from_run, or labels ([] for content from outside Loom)."
)
# MCP lists `labels` and hides `derived_from` and `derived_from_run`.
DERIVATION_REQUIRED_MCP_TEXT: Final = (
    "This write declares no derivation and its run recorded no read: send labels naming the "
    "namespaces the content came from, or labels: [] for content from outside Loom."
)
DERIVATION_REQUIRED_READ_TEXT: Final = (
    "labels: [] declares content from outside Loom, but this writer's run read: {names}. "
    "Send derived_from, derived_from_run or labels naming them."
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
LABEL_TOO_WIDE_TEXT: Final = (
    "This write's label names {n} namespaces after removals, past "
    "write_label_max_namespaces ({limit}): {names}."
)
LABEL_PERSONS_TEXT: Final = (
    "This write derives from reads made for more than one person ({names}); write for one "
    "person per run."
)
TOO_MANY_READS_TEXT: Final = (
    "This run's record holds more namespaces than one label can be computed from; begin a "
    "new run for this write."
)
DERIVATION_PENDING_TEXT: Final = (
    "The record of this run's reads could not be read, so this write's label is unknown; "
    "nothing was stored. Retry."
)
RUN_INCOMPLETE_TEXT: Final = (
    "This run lost reads while their record could not be stored, so this write's label is "
    "unknown; nothing was stored. Begin a new run for this write."
)
LABEL_SHADOW_TEXT: Final = (
    "labels and derived_from name namespaces, not derived shadows: name the namespace "
    "without its ~derived suffix."
)
DECLARES_DERIVATION_TEXT: Final = (
    "derived_from_complete is accepted only from a bot registered with --declares-derivation"
)
PERSONAL_AGENT_TEXT: Final = (
    "This namespace labels people's writes (label_person_writes), and this agent token sent "
    "no run, derived_from or labels, so Loom cannot see what it read. Send X-Loom-Run-Id, "
    "derived_from_run, derived_from or labels."
)
PERSON_ENTRY_USER_TEXT: Final = (
    "this write carries a person's entry, so its user_id is that person's"
)
DERIVED_SOURCE_TEXT: Final = (
    "This source carries content built from Loom reads: send labels or derived_from_run "
    "with each entry."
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
# The derived_from items read at once.
_ITEM_READS: Final = 8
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
        """The reference as the write sends it and its audit row keeps it."""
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
        labels = None if input.labels is None else tuple(input.labels)
        return cls(tuple(refs), input.derived_from_run, labels, input.derived_from_complete)

    @classmethod
    def implicit_empty(cls) -> Declared:
        """An ingest op's declaration: `labels: []` while its runs recorded no read."""
        return cls(labels=(), implicit=True)


def source_derived(source: KnowledgeSource) -> bool:
    """Whether a source carries content built from Loom reads: the `derived` of the
    options its worker registration stored; False when absent, and for a source with no
    worker registration."""
    history = source.worker_history
    return history is not None and json_object(history.options_json).get("derived") is True


def source_entry_declaration(source: KnowledgeSource, entry: Declares) -> Declared:
    """The declaration an entry `source` carries in is labelled from: its own `labels` and
    `derived_from_run` when it sends either. One that sends neither takes the implicit
    `labels: []`, unless the source carries content built from Loom reads
    (`source_derived`), which refuses it (422 `derivation_required`, cause
    `derived_source`)."""
    if entry.labels is not None or entry.derived_from_run:
        sent = None if entry.labels is None else tuple(entry.labels)
        return Declared(labels=sent, derived_from_run=entry.derived_from_run)
    if source_derived(source):
        raise DerivationRequiredError(DERIVED_SOURCE_TEXT, cause="derived_source")
    return Declared.implicit_empty()


# The run evidence the call being served has read, by what was read (`one_call`).
_call_reads: contextvars.ContextVar[dict[tuple[str, ...], Any] | None] = contextvars.ContextVar(
    "labels_call_reads", default=None
)


@contextmanager
def one_call() -> Iterator[None]:
    """Label a call's entries from one read of its run evidence: inside, every
    `label_for_write` shares the request run's record, the token run's and whether the
    target labels people's writes, each read once. A failed read is not kept."""
    token = _call_reads.set({})
    try:
        yield
    finally:
        _call_reads.reset(token)


async def _once[T](key: tuple[str, ...], read: Callable[[], Awaitable[T]]) -> T:
    """`read()`, once per `key` inside `one_call`; on every call outside it."""
    held = _call_reads.get()
    if held is None:
        return await read()
    if key not in held:
        held[key] = await read()
    found: T = held[key]
    return found


@dataclass(frozen=True, slots=True)
class WriteContext:
    """The write a label is computed for: its org, target namespace and op, the request's
    authorization, its writer (None with auth off) and the audience it reads for ('' for
    the caller alone). For a write drawn from per-item reads: the user it names, the
    outcome it asks for (`per_item_outcome`), and whether it is a dry run, which stores
    nothing."""

    org: str
    target: str
    op: Operation
    auth: AuthInfo | None
    principal: Principal | None
    audience: str
    user_id: str = "-"
    requested: Outcome = "auto"
    dry_run: bool = False

    @classmethod
    def current(
        cls,
        org: str,
        target: str,
        op: str,
        *,
        user_id: str = "-",
        requested: Outcome = "auto",
        dry_run: bool = False,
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
            user_id=user_id,
            requested=requested,
            dry_run=dry_run,
        )


async def label_for_write(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None
) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow` for a declaration that names a
    derived shadow, `declares_derivation_required` for `derived_from_complete` from a writer
    not registered to declare, `derivation_unknown` for a run it may not cite,
    `derived_from_mirror` for an op that stores no content, `label_too_wide`,
    `derivation_required` on an op that is not stable, and on every op a personal agent's
    undeclared write into a namespace that labels people's writes; 503
    `derivation_pending` when a record or label state it needs could not be read, or a
    person's run lost reads there. A stable op stores a bot's undeclared write without a
    label (`checked` false). Last, a label that names a namespace waits for every live
    build to store labelled rows, and one that drops a namespace for every reader of the
    target for every build to apply removals: 503 `rollout_incomplete` until then. An op
    that stores content then takes the per-item reads that attribute the write
    (`resolve_outcome`): its label carries their items, and the write may be kept, withheld
    or refused (422 `per_item_label_over_limit`). `replaced`: the label of the version the
    write revises, when that version is served to the writer, which the answer keeps
    (`labels.union`). The writer rule and kind go on the call's ledger row."""
    label = await _computed(ctx, declared)
    if replaced is not None:
        label = rules.union(replaced, label)
    request_work.note_writer(label.writer_rule, label.writer_kind)
    return label


async def _computed(ctx: WriteContext, declared: Declared) -> LabelSet:
    """`label_for_write`'s label from the write's own evidence and declarations."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person")
    named = (*(declared.labels or ()), *(r.namespace for r in declared.derived_from))
    if any(naming.is_shadow(n) for n in named):
        # Before any reach check: the gate answers no on a shadow, and an item read as
        # missing would leave its namespaces out of the label.
        raise ValidationError(LABEL_SHADOW_TEXT, reason="label_shadow")
    if declared.complete and not await declares_derivation(ctx, p):
        raise ValidationError(DECLARES_DERIVATION_TEXT, reason="declares_derivation_required")
    per_item = ctx.op.stores_content
    try:
        person_reads = p.rule == "person" and await _once(
            ("person_writes", ctx.org, ctx.target), lambda: _labels_person_writes(ctx)
        )
        # A person's run labels a write only where the target labels people's writes; an op
        # that stores content reads it for the items it read wherever it writes.
        labels_run = p.rule == "bot" or person_reads
        (read, present), token, cited, (items, cited_items), decl = await asyncio.gather(
            _once(
                ("run", ctx.org, run_reads.request_run(), p.family, str(labels_run), str(per_item)),
                lambda: _run_reads(ctx, p, labels_run=labels_run, items=per_item),
            ),
            _once(("token", ctx.org, p.token_id, ctx.audience), lambda: _token_reads(ctx, p)),
            _once(
                ("cited", ctx.org, declared.derived_from_run, p.family),
                lambda: _cited_reads(ctx, p, declared.derived_from_run),
            ),
            _item_entries(ctx, declared.derived_from),
            _declared_entries(ctx.org, declared.labels),
        )
        present = present and labels_run
        run = read if present else _NO_READS
        if run.truncated or token.truncated or cited.truncated:
            raise LabelTooWideError(
                TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads"
            )
        # An ingest op's implicit `labels: []` stands only when no run recorded a read;
        # otherwise those reads label the write.
        implicit = declared.implicit and not (run.recorded or token.recorded)
        # A cited run's audiences are the writer's own when the run is of its family; a
        # companion writer's citation names the person alone.
        own_cited = cited.begin is not None and cited.begin.family == p.family
        ev = Evidence(
            run=tuple(sorted(run.entries)),
            run_recorded=run.recorded,
            run_present=present,
            run_incomplete=run.incomplete or cited.incomplete,
            run_audiences=tuple(sorted({*run.audiences, *(cited.audiences if own_cited else ())})),
            token_run=tuple(sorted(token.entries)),
            token_recorded=token.recorded,
            cited_run=tuple(sorted(cited.entries)),
            cited=bool(declared.derived_from_run),
            cited_audiences=() if own_cited else tuple(sorted(cited.audiences)),
            derived_from=items,
            derived_from_given=bool(declared.derived_from),
            declared=decl,
            labels_given=declared.labels is not None and (implicit or not declared.implicit),
            implicit=implicit,
            request_audience=ctx.audience,
            complete=declared.complete,
        )
        names = {ns_of(e) for e in (*ev.run, *ev.token_run, *ev.cited_run, *items, *decl)}
        names = {n for n in names if not rules.is_person_entry(n)}
        facts = await target_facts(ctx, names, person_reads=person_reads)
        found = None
        if per_item:
            found = await item_evidence(ctx, read, token, cited)
            found = dataclasses.replace(found, cited=cited_items)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    if cited_items and not per_item:
        raise DerivedFromMirrorError(UNCARRIED_ITEMS_TEXT, namespaces=())
    limit = int(settings.write_label_max_namespaces)
    item_mirrors = frozenset(i.mirror for i in cited_items) if per_item else None
    out = rules.compute(
        ev, facts, p.rule, p.kind, max_namespaces=limit, family=p.family, item_mirrors=item_mirrors
    )
    if isinstance(out, Refusal):
        if out.reason == "derivation_pending":
            raise DerivationPendingError(RUN_INCOMPLETE_TEXT)
        if out.reason == "derivation_required" and not out.setting and ctx.op.maturity == "stable":
            metrics.count_write_derivation_missing(ctx.op.name)
            unchecked = LabelSet(
                (),
                (),
                p.rule,
                p.kind,
                checked=False,
                unchecked_reason="derivation_required",
                derived_from_run=declared.derived_from_run,
            )
            return unchecked if found is None else await _attributed(ctx, unchecked, found)
        raise _refused(out, limit)
    if not ctx.op.ingest:
        count_declaration(ctx.op.name, out)
    if out.token_run_excluded:
        metrics.count_write_token_run_excluded(ctx.op.name)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise run_reads.rollout_incomplete()
    act = p.act if p.kind == "public_client" else ""
    label = dataclasses.replace(out, derived_from_run=declared.derived_from_run, act=act)
    return label if found is None else await _attributed(ctx, label, found)


def count_declaration(op: str, label: LabelSet) -> None:
    """Count a write of `op` whose label stands on what it declared: `labels: []`, sent
    (`external`) or an ingest op's own (`implicit`), or `derived_from_complete`. A write
    counts it when its label is computed; an ingest op, once its copy is stored."""
    if label.declaration in ("external", "implicit"):
        metrics.count_write_label_declared_empty(op, label.declaration)
    elif label.declaration == "complete":
        metrics.count_write_derivation_declared_complete(op)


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
    The mirrors without item entries are those `run`'s and `cited`'s runs read with no item
    entry under the same run. A token run's are left out: its namespace rows outlive the
    window that bounds its writer identity's item entries, so they cannot tell a mirror an
    older build served from one whose item entries aged out, and a bot's write in no run
    names none."""
    p = ctx.principal
    key = run_reads.writer_key(p, ctx.auth)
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
        run.mirror_reads | cited.mirror_reads,
        incomplete=any(r.items_incomplete for r in records),
        truncated=any(r.items_truncated for r in records),
        writer_key=key,
        context=context,
    )


# --- The outcome of a write drawn from per-item reads ---------------------------------------

# The routes a kept or withheld answer offers, by name, and the change each one sends.
_ROUTE_CHANGES: Final[Mapping[str, str]] = {
    "isolates_contexts": "isolates_contexts=true",
    "label_person_writes": "label_person_writes=true",
}


# The marks every live replica must run before a row whose label carries items is stored:
# item entries recorded and a label set's items read, a person erasure that tells such rows
# apart, and every write over such a row keeping its items. Separate migrations, each read.
_PER_ITEM_MARKS: Final = (
    label_scope.PER_ITEM_MIGRATION,
    PERSON_PER_ITEM_MIGRATION,
    label_scope.PER_ITEM_WRITE_MIGRATION,
)


async def per_item_ready() -> bool:
    """Whether a row whose label carries items may be stored: every live replica records
    item entries and reads a label set's items (`label_scope.PER_ITEM_MIGRATION`), its
    person erasure tells such rows apart (`PERSON_PER_ITEM_MIGRATION`), and its writes
    over such a row keep the row's items (`label_scope.PER_ITEM_WRITE_MIGRATION`). An
    unread fleet answers False."""
    for mark in _PER_ITEM_MARKS:
        if not await machines.fleet_at_cached(mark):
            return False
    return True


async def _attributed(ctx: WriteContext, label: LabelSet, found: rules.ItemEvidence) -> LabelSet:
    """`label` once the per-item reads that attribute the write settle it
    (`resolve_outcome`): unchanged when none does, else carrying their items and, for a
    kept or withheld write, the kept entry of its person or of its writer identity. A
    level of item reads too large to read whole refuses as too many reads (422
    `label_too_wide`, cause `reads`)."""
    if found.truncated:
        raise LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")
    resolved = await resolve_outcome(ctx, found, requested=ctx.requested)
    return await _settled_label(ctx, label, resolved)


async def resolve_outcome(
    ctx: WriteContext,
    ev: rules.ItemEvidence,
    *,
    requested: Outcome,
    revising: RevisedRow | None = None,
) -> Resolved:
    """How a write whose per-item reads and cited items are `ev` is settled
    (`rules.decide`), over the row it revises (`revising`), whose items it keeps. 503
    `derivation_pending` when a key its reads were gathered under lost item reads, or a
    run read a mirror with no item entry; 503 `rollout_incomplete` for an attributed write
    before `per_item_ready`. The target's readers are read and checked against every
    item's list only when nothing above the readers' row settles it
    (`rules.needs_readers`)."""
    if ev.incomplete or ev.mirror_without_items:
        raise DerivationPendingError(RUN_INCOMPLETE_TEXT)
    items = {*(e.item for e in ev.entries), *ev.cited, *(revising.items if revising else ())}
    return await _resolve(ctx, items, _write_person(ctx, ev, revising), requested, revising)


async def _resolve(
    ctx: WriteContext,
    found: Collection[ItemRef],
    person: str,
    requested: Outcome,
    revising: RevisedRow | None,
) -> Resolved:
    """`resolve_outcome` over the items and the person it found."""
    items = tuple(sorted(set(found)))
    if not items:
        return rules.NOT_ATTRIBUTED
    if not await per_item_ready():
        raise run_reads.rollout_incomplete()
    home = revising.home if revising is not None and revising.home else ctx.target
    person_writes = bool(person) and await _once(
        ("person_writes", ctx.org, ctx.target), lambda: _labels_person_writes(ctx)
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
        outside = 0 if out.by_readers else await _outside(ctx, home, items, caller=caller)
    kept_in: tuple[str, str] | None = None
    if out.outcome in ("kept", "withheld"):
        # A first write is stored as its person's row; a revision stays the row it revises.
        kept_in = (ctx.target, (revising is None and person) or ctx.user_id)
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
    """Whether every person who reads `home` is admitted by every item's list: False when
    the readers cannot all be named (`readers.people_reading`) or the evidence not read."""
    people = await readers.people_reading(org, home)
    if people is None:
        return False
    ok = await item_check.check_for_readers(org, items, people, stop_at_refusal=True)
    return ok is not None and len(ok) == len(people)


async def _outside(
    ctx: WriteContext, home: str, items: Sequence[ItemRef], *, caller: bool
) -> int | None:
    """How many people who read `home` the items' lists leave out, counted only for a
    caller every item's list admits; None when it cannot be counted."""
    if not caller:
        return None
    people = await readers.people_reading(ctx.org, home)
    if people is None:
        return None
    ok = await item_check.check_for_readers(ctx.org, items, people)
    return None if ok is None else len(people) - len(ok)


async def _caller_admitted(org: str, items: Sequence[ItemRef]) -> bool:
    """Whether the current request is admitted by every item's list: only then does its
    answer name the items or count the readers they leave out."""
    return len(await namespace_labels.items_admitted(org, items)) == len(set(items))


async def _routes(ctx: WriteContext, out: Resolved) -> tuple[str, ...]:
    """The ways forward the answer offers: for a labelled write with no person, the admin
    routes (`isolates_contexts` for a bot without the flag, `label_person_writes`); for a
    kept write of a token that reads as its creator, `publish_in_dashboard`."""
    p = ctx.principal
    if out.outcome == "labelled" and not out.person:
        keeps_apart = p is not None and await isolates_contexts(ctx, p)
        bot = p is not None and p.rule == "bot"
        return (*(() if keeps_apart or not bot else ("isolates_contexts",)), "label_person_writes")
    if out.outcome == "kept" and ctx.auth is not None and ctx.auth.reads_as_creator:
        return ("publish_in_dashboard",)
    return ()


async def _settled_label(ctx: WriteContext, label: LabelSet, resolved: Resolved) -> LabelSet:
    """`label` as `resolved` stores it: its items as an item set, under the id that set is
    stored as (`item_set_for`; for a dry run, which reads nothing more, its first id), and
    in place of every kept entry it holds (one a revision carries over from the version it
    replaces), its own: a kept write's person's, a withheld write's writer identity's. 422
    `per_item_label_over_limit` past `kept_label_max_items`, counted by writer kind unless
    the write is a dry run. Nothing is stored here: `record_write` stores the item set,
    once the write is settled over the version it revises."""
    if resolved.outcome == "none":
        return label
    if resolved.outcome == "refused":
        if not ctx.dry_run:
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
        set_id = await item_set_for(ctx.org, items)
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
    "This text would join text kept for another author that this write leaves in place, so "
    "nothing was stored. Replace every text field of the line in one write, or ask its "
    "author to."
)


@dataclass(frozen=True, slots=True)
class Line:
    """The per-item outcome a task or run board line is stored with: its item set (0 for
    none) and the one identity that reads its text ('' for every reader its items admit),
    with the label the answer reports (None when the write drew on no item). A question's
    line also names its `readers`: when set, the only identities served the row at all."""

    item_set_id: int = 0
    kept_person: str = ""
    label: LabelSet | None = None
    readers: tuple[str, ...] = ()


NO_LINE: Final = Line()


async def line_label(
    ctx: WriteContext,
    *,
    stored: Line = NO_LINE,
    migration: int = label_scope.LINE_PER_ITEM_MIGRATION,
    for_person: bool = False,
) -> Line:
    """The line a task or run board text write stores: its own outcome (`resolve_outcome`
    over the item reads that attribute it), joined with `stored`, the line of the text the
    write leaves in place, and its item set stored first (`record_items`). A write that
    drew on no item keeps `stored`. A joined line carries both item sets and is kept for
    the holder of either side; 409 when both sides are kept, for different holders. 503
    `derivation_pending` when the reads could not be read, `rollout_incomplete` for an
    attributed line before every live build runs `migration` (by default the one that
    serves lines, `label_scope.LINE_PER_ITEM_MIGRATION`); 422 past `kept_label_max_items`,
    and, for a line a person must read (`for_person`: a question), for a withheld outcome,
    which only its writer identity reads (`cause: label_limit`). Each refusal comes before
    anything is stored."""
    own = await _own_line(ctx, migration, for_person=for_person)
    if own.label is None:
        return dataclasses.replace(stored, label=None)
    label = own.label
    if stored.item_set_id:
        if stored.kept_person and own.kept_person and stored.kept_person != own.kept_person:
            raise PreconditionFailedError(LINE_KEPT_FOR_ANOTHER_TEXT, reason="kept_for_another")
        try:
            sets = await namespace_labels.item_sets(ctx.org, (stored.item_set_id,))
        except Exception as e:  # any failure: a line whose items are unknown is not joined
            raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
        kept_items = sets.get(stored.item_set_id, ())
        if not kept_items:
            # A purge retired the stored set: its items are unknown, so nothing joins it.
            raise DerivationPendingError(DERIVATION_PENDING_TEXT)
        items = tuple(sorted({*kept_items, *label.items}))
        if len(items) > int(settings.kept_label_max_items):
            raise PerItemLabelOverLimitError(cause="kept_limit")
        set_id = (
            label_scope.item_set_id(items) if ctx.dry_run else await item_set_for(ctx.org, items)
        )
        label = dataclasses.replace(label, items=items, item_set_id=set_id)
    if not ctx.dry_run:
        await record_items(ctx.org, label)
    return Line(label.item_set_id, stored.kept_person or own.kept_person, label, stored.readers)


async def _own_line(ctx: WriteContext, migration: int, *, for_person: bool) -> Line:
    """`line_label`'s outcome of the write itself, with no stored line."""
    p = ctx.principal
    if p is None:
        return NO_LINE
    try:
        (read, _), token = await asyncio.gather(
            _once(
                ("run", ctx.org, run_reads.request_run(), p.family, "False", "True"),
                lambda: _run_reads(ctx, p, labels_run=False, items=True),
            ),
            _once(("token", ctx.org, p.token_id, ctx.audience), lambda: _token_reads(ctx, p)),
        )
        found = await item_evidence(ctx, read, token)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    if found.truncated:
        raise LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")
    resolved = await resolve_outcome(ctx, found, requested=ctx.requested)
    if resolved.outcome == "none":
        return NO_LINE
    if resolved.outcome != "refused" and not await machines.fleet_at_cached(migration):
        raise run_reads.rollout_incomplete()
    if for_person and resolved.outcome == "withheld":
        if not ctx.dry_run:
            metrics.count_write_derived_from_mirror("refused", p.kind)
        raise PerItemLabelOverLimitError(cause="label_limit")
    label = await _settled_label(ctx, LabelSet((), (), p.rule, p.kind), resolved)
    holder = {"kept": resolved.person, "withheld": _writer_identity(ctx)}.get(resolved.outcome, "")
    return Line(label.item_set_id, holder, label)


def line_holders() -> tuple[str, ...] | None:
    """The identities the bound request holds a kept line by: its person (lower-cased, as
    a kept line stores it) and its writer identity; None with auth off, when every request
    holds every line, and none for a request with no auth."""
    if not settings.auth_actually_required():
        return None
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        return ()
    person = run_reads.person_read_as(auth).lower()
    writer = run_reads.writer_key(run_reads.principal(auth), auth).removeprefix(WRITER_KEY_PREFIX)
    return tuple(i for i in (person, writer) if i)


def holds_line(kept_person: str) -> bool:
    """Whether the bound request reads the text of a line kept for `kept_person`: a line
    kept for no one, one kept for an identity it holds the line by (`line_holders`), and
    every line with auth off."""
    if not kept_person:
        return True
    held = line_holders()
    return held is None or kept_person in held


async def revised_row(org: str, row: Any) -> RevisedRow:
    """The row a write revises, as its outcome reads it: the items its label set carries,
    whether its label holds a kept entry and that entry's person, and its target. A row
    of a shadow whose label set or item set cannot be read refuses the write (503
    `derivation_pending`), so a revision never drops the items of what it revises."""
    return (await _revised(org, row))[0]


async def _revised(org: str, row: Any) -> tuple[RevisedRow, int]:
    """`revised_row`, with the id of the item set the row's label carries (0 for none)."""
    namespace = str(rules.column(row, "namespace") or "")
    kept = next((e for e in rules.row_label(row)[0] if label_scope.is_kept_entry(e)), "")
    label_set = int(rules.column(row, "label_set_id") or 0)
    item_set = 0
    items: tuple[ItemRef, ...] = ()
    if naming.is_shadow(namespace) and label_set:
        try:
            item_set, items = await items_of_set(org, namespace, label_set)
        except Exception as e:  # any failure: a revision whose items are unknown is not stored
            raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    person = "" if not kept or label_scope.is_writer_entry(kept) else label_scope.person_of(kept)
    home = naming.target_of(namespace) if namespace else ""
    return RevisedRow(items=items, kept=bool(kept), person=person, home=home), item_set


async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[ItemRef, ...]]:
    """The item set the label set `label_set` of `shadow` carries and its items
    (`items_of_sets`)."""
    return (await items_of_sets(org, [(shadow, label_set)]))[(shadow, label_set)]


async def items_of_sets(
    org: str, wanted: Collection[tuple[str, int]]
) -> dict[tuple[str, int], tuple[int, tuple[ItemRef, ...]]]:
    """For each (shadow, label set) of `wanted`, the item set that label set carries (0
    for none) and its items: the shadows' label sets read again from the store when this
    process does not hold one, then every item set in one read
    (`namespace_labels.item_sets`). LabelStateUnavailable when a label set or its item set
    is not found."""
    pairs = set(wanted)
    if not pairs:
        return {}
    item_set_of: dict[tuple[str, int], int] = {}
    for attempt in (0, 1):
        sets = await namespace_labels.shadow_sets(org, {shadow for shadow, _ in pairs})
        held = {
            (shadow, s.label_set_id): s.item_set_id for shadow, kept in sets.items() for s in kept
        }
        missing = pairs - held.keys()
        item_set_of = {p: held[p] for p in pairs - missing}
        if not missing:
            break
        if attempt:
            raise LabelStateUnavailable()
        for shadow in {shadow for shadow, _ in missing}:
            namespace_labels.drop_shadow_sets(org, shadow)
    found = await namespace_labels.item_sets(org, set(item_set_of.values()))
    out: dict[tuple[str, int], tuple[int, tuple[ItemRef, ...]]] = {}
    for pair, item_set in item_set_of.items():
        items = found.get(item_set) if item_set else ()
        if items is None:
            raise LabelStateUnavailable()
        out[pair] = (item_set, tuple(sorted(set(items))))
    return out


async def with_revised_items(
    org: str, label: LabelSet | None, served: Any, *, ctx: WriteContext | None
) -> LabelSet | None:
    """The label a keyed write stores over the version it is served (`served`), once its
    own label and that version's are joined (`rules.stored_label`): the version's items
    added to the write's, and the outcome settled again over both (`resolve_outcome` with
    the row it revises), so a revision never serves what it revises to a reader that
    version's items refuse, and keeps the version's kept entry only when it is kept again.
    A write that computed no label (a server-internal one, `ctx` None) keeps the
    version's label and items as they are. A write over no version, or over one that
    carries no item, is unchanged."""
    if served is None:
        return label
    revising, item_set = await _revised(org, served)
    if not revising.items:
        return label
    if ctx is None or label is None:
        entries, removed = rules.row_label(served)
        base = label or LabelSet(entries, removed, "person", "person", checked=False)
        return dataclasses.replace(base, items=revising.items, item_set_id=item_set)
    known = label.resolved
    items = {*(known.items if known is not None else ()), *revising.items}
    person = (known.person if known is not None else "") or _write_person(
        ctx, rules.ItemEvidence(), revising
    )
    resolved = await _resolve(ctx, items, person, ctx.requested, revising)
    return await _settled_label(ctx, label, resolved)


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
    withheld = Withheld(
        reason=resolved.reason,
        message=WITHHELD_MESSAGES[(resolved.outcome, resolved.reason)],
        kept_in=kept_in,
        ways_forward=[_way(r, resolved) for r in resolved.routes],
        items=[_item_ref(i) for i in resolved.items] if resolved.names_items else None,
    )
    return {"withheld": withheld, "withheld_from_readers": None}


def _way(route: str, resolved: Resolved) -> WayForward:
    if route == "publish_in_dashboard":
        home = resolved.kept_in[0] if resolved.kept_in is not None else ""
        return WayForward(
            route="publish_in_dashboard", link=f"/memories?{urlencode({'namespace': home})}"
        )
    return WayForward(route=route, change=_ROUTE_CHANGES[route])  # type: ignore[arg-type]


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


async def _labels_person_writes(ctx: WriteContext) -> bool:
    """Whether the write's target labels people's writes from their runs."""
    return (await namespace_labels.facts(ctx.org, [ctx.target]))[ctx.target].label_person_writes


async def person_user(org: str, label: LabelSet, requested: str) -> str:
    """The user a write of `label` stores: the person of its person entry (a login handle,
    as the audience named it), '' when it holds none. Raises 422 `person_entry_user` when
    the request named another concrete user; an address is read as the handle the
    directory ties it to."""
    person = label.person
    if not person or requested in ("", "-", "*") or requested.lower() == person:
        return person
    if "@" in requested and (await aliases.canonical_subject(org, requested)).lower() == person:
        return person
    raise ValidationError(PERSON_ENTRY_USER_TEXT, reason="person_entry_user")


def _refused(out: Refusal, limit: int) -> ValidationError:
    """The 422 a refusal of the label rules answers."""
    names = ", ".join(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=out.namespaces
        )
    if out.reason == "label_too_wide" and out.cause == "persons":
        return LabelTooWideError(
            LABEL_PERSONS_TEXT.format(names=names),
            namespaces=out.namespaces,
            limit=1,
            cause=out.cause,
        )
    if out.reason == "label_too_wide":
        return LabelTooWideError(
            LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
            namespaces=out.namespaces,
            limit=limit,
            cause=out.cause,
        )
    if out.setting:
        return DerivationRequiredError(PERSONAL_AGENT_TEXT, setting=out.setting)
    if out.namespaces:
        return DerivationRequiredError(
            DERIVATION_REQUIRED_READ_TEXT.format(names=names),
            namespaces=out.namespaces,
            mcp_message=DERIVATION_REQUIRED_READ_MCP_TEXT.format(names=names),
        )
    return DerivationRequiredError(
        DERIVATION_REQUIRED_TEXT, mcp_message=DERIVATION_REQUIRED_MCP_TEXT
    )


async def _run_reads(
    ctx: WriteContext, p: Principal, *, labels_run: bool, items: bool
) -> tuple[RunReads, bool]:
    """The record of the request's run and the runs it continues, under the rule the
    recorder writes it by, and whether the run is the writer's: it is when its begin row
    names the writer's family, or when it is the caller's own session run whose begin row
    was lost with its reads (its incomplete marker then says so). It is looked up for a
    run that labels the write (`labels_run`: a bot's, or a person's into a target that
    labels people's writes) and for a write whose item reads attribute it (`items`). With
    no run of the writer's, such a write reads the item reads of its MCP session and of its
    writer identity key alone."""
    if not (labels_run or items):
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
        reads = await run_reads.reads_of(ctx.org, rules.run_key(rid), chain=True, extra_keys=beside)
        return reads, True
    held = [k for k in beside if k]
    if not items or not held:
        return _NO_READS, False
    return await run_reads.reads_of(ctx.org, held[0], chain=False, extra_keys=held[1:]), False


async def _token_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """What a bot's token read for the write's delegator and audience, and the item reads
    under its writer identity key, which join the same statement whether or not the write
    names a run."""
    if not _reads_token_run(p):
        return _NO_READS
    key = rules.token_run_key(p, ctx.audience)
    writer = (run_reads.writer_key(p, ctx.auth),)
    return await run_reads.reads_of(ctx.org, key, chain=False, extra_keys=writer)


def _reads_token_run(p: Principal) -> bool:
    """Whether a write reads its writer's token run: a bot's, with a token."""
    return p.rule == "bot" and bool(p.token_id)


async def _cited_reads(ctx: WriteContext, p: Principal, run_id: str) -> RunReads:
    """The record of the run the write cites, once the writer may cite it."""
    if not run_id:
        return _NO_READS
    return await run_reads.cited(ctx.org, run_id, p)


async def _declared_entries(org: str, names: Sequence[str] | None) -> tuple[str, ...]:
    """The entries of the namespaces `labels` declares, with those their default labels
    name, as a read of them records."""
    if not names:
        return ()
    return tuple(entry_text(e) for e in await run_reads.entries_of(org, set(names)))


async def _item_entries(
    ctx: WriteContext, refs: Sequence[EvidenceRef]
) -> tuple[tuple[str, ...], tuple[ItemRef, ...]]:
    """The entries the `derived_from` items the writer reads contribute: each one's
    namespace and the namespaces its default label names, and the entries the item's own
    label carries and its removals name; and their items: a mirrored copy's own, and those
    a cited row's label carries. An item of a working namespace of the writer's bot
    contributes its default label and the item's label in place of the namespace. An item
    the writer may not read contributes what a missing one does: nothing."""
    if not refs:
        return (), ()
    gate = asyncio.Semaphore(_ITEM_READS)

    async def one(ref: EvidenceRef) -> _CitedItem | None:
        async with gate:
            return await _item(ctx, ref)

    found = [f for f in await asyncio.gather(*(one(r) for r in refs)) if f is not None]
    if not found:
        return (), ()
    carried = {e for _, passed, _ in found for e in passed}
    served = await run_reads.entries_of(
        ctx.org,
        {naming.target_of(ns) for ns, _, _ in found},
        bot=run_reads.working_bot(ctx.principal),
    )
    items = tuple(sorted({i for _, _, held in found for i in held}))
    return tuple(sorted(carried | {entry_text(e) for e in served})), items


def evidence_of(row: Any) -> tuple[str, ...]:
    """What a stored row (a mapping or an object with the label columns) passes on to a
    write built from it, beside its namespace's own entries: every entry of its label and
    the holder (`<namespace>#<incarnation>`) of every removal it carries, lapsed or not."""
    entries, removed = rules.row_label(row)
    return tuple(sorted({*entries, *(r.rpartition(":")[0] for r in removed)}))


# A `derived_from` item as the writer reads it: its namespace, what it passes on
# (`evidence_of`) and its per-item entries.
_CitedItem = tuple[str, tuple[str, ...], tuple[ItemRef, ...]]


async def _item(ctx: WriteContext, ref: EvidenceRef) -> _CitedItem | None:
    """One item as the writer reads it (its namespace, what it passes on: `evidence_of`,
    and its per-item entries: a mirrored copy's own, and those its label carries), or None
    when it may not read it or it is missing. Raises `LabelStateUnavailable` when the
    writer's reach on the item's namespace could not be verified: an item it may have read
    is never left out of the label."""
    from server.auth import authz

    allowed = await authz.row_reach(ctx.org, ref.namespace, Role.VIEWER)
    if allowed is None:
        raise LabelStateUnavailable("The reach of a derived_from item could not be verified.")
    if not allowed:
        return None
    if ref.kind == "memory":
        import server.memory.store as memory_repo
        from server.identity.app.request_scope import request_scope

        # The key under any agent, user and session the request's own scope reads.
        identity = memory_repo.Identity(
            org=ctx.org, namespace=ref.namespace, agent="*", user_id="*", session_id="*"
        )
        row: Any = await memory_repo.get_by_key(identity, ref.key, scope=request_scope())
    else:
        from server.knowledge.app import document_reads

        row = await document_reads.readable_head(ctx.org, ref.namespace, ref.key)
    if row is None:
        return None
    namespace = str(row.namespace)
    items = (await revised_row(ctx.org, row)).items
    if ref.kind != "memory" and naming.is_mirror_name(namespace):
        items = (*items, ItemRef(namespace, str(row.source_uri)))
    return namespace, evidence_of(row), items


async def target_facts(
    ctx: WriteContext, names: Collection[str], *, person_reads: bool = False
) -> TargetFacts:
    """What holds now for the write's target over the namespaces its evidence names: its
    default label, whether the public reaches it, those of `names` granted to the public
    and to everyone in the org (with the removal rule each takes), the access mirrors among
    them, a person writer's own personal collection, and whether the target labels
    people's writes (`person_reads`, as the caller read it)."""
    if not names:
        return TargetFacts(ctx.target, label_person_writes=person_reads)
    return dataclasses.replace(
        await _grant_target_facts(ctx.org, ctx.target, names),
        personal_collection=await _personal_collection(ctx, names),
        label_person_writes=person_reads,
    )


async def _grant_target_facts(org: str, target: str, names: Collection[str]) -> TargetFacts:
    """What the grants and label settings hold now for `target` over `names`: its default
    label, whether the public reaches it, those of `names` granted to the public and to
    everyone in the org (with the removal rule each takes), and the access mirrors among
    them."""
    gf = await namespace_labels.grant_facts(org, target, names)
    everyone: dict[str, RemovalRule] = {n: "everyone" for n in gf.granted_everyone}
    everyone.update(dict.fromkeys(gf.org_readable, "org_readable"))
    return TargetFacts(
        namespace=target,
        default_label=gf.default_label,
        public_reachable=gf.public_reachable,
        granted_public=gf.granted_public,
        granted_everyone=everyone,
        mirrors=frozenset(n for n in names if naming.is_mirror_name(n)),
    )


async def label_for_copy(
    org: str, src: Any, target: str, *, shared_by: WriteContext | None = None
) -> LabelSet:
    """The label of a copy of the stored row `src` into `target`, under the removal rules
    that hold for `target` now: a removal `src` carries, lapsed or not, stays in the
    copy's label or in its removals.

    A copy rule's copy (no `shared_by`) is labelled as a workload's write citing `src`:
    from the entries of `src`'s namespace with its default label's, and everything `src`
    carries (`evidence_of`). A copy a caller asked for (`memory.copy_to`,
    `memory.cross_promote`) is labelled as that caller's write into `target` citing `src`
    alone (`shared_by`), under its writer rules and the target's facts as its `memory.set`
    reads them. A person's own reach stands in for what it reads where the target does not
    label people's writes, so the source namespace itself stays out of a person's copy
    there; every other copy passes it on as a read of it does (`run_reads.entries_of`).
    What a reader of the row needs beside it always travels: the source's default label
    and everything `src` carries. Raises 422 `label_too_wide` or `derived_from_mirror` for a
    label that cannot be stored, `derived_from_mirror` too for a row whose label carries
    items, which a copy does not carry; 503 `derivation_pending` when the label state
    cannot be read, and 503 `rollout_incomplete` until every build stores what the label
    needs. The writer rule and kind go on the call's ledger row, as `label_for_write` puts
    them."""
    p = shared_by.principal if shared_by is not None else None
    by_person = shared_by if p is not None and p.rule == "person" else None
    source = naming.target_of(str(src.namespace))
    if (await revised_row(org, src)).items:
        raise DerivedFromMirrorError(UNCARRIED_ITEMS_TEXT, namespaces=())
    try:
        person_reads = by_person is not None and await _labels_person_writes(by_person)
        shares = by_person is not None and not person_reads
        served = await run_reads.entries_of(org, {source}, bot=run_reads.working_bot(p))
        passed = {entry_text(e) for e in served if not (shares and e.namespace == source)}
        items = tuple(sorted({*evidence_of(src), *passed}))
        names = {ns_of(e) for e in items if not rules.is_person_entry(e)}
        if shared_by is None:
            facts = await _grant_target_facts(org, target, names)
        else:
            facts = await target_facts(shared_by, names, person_reads=person_reads)
    except LabelStateUnavailable as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(
        Evidence(derived_from=items, derived_from_given=True),
        facts,
        "bot" if p is None else p.rule,
        "workload" if p is None else p.kind,
        max_namespaces=limit,
        family="" if p is None else p.family,
    )
    if isinstance(out, Refusal):
        raise _refused(out, limit)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise run_reads.rollout_incomplete()
    request_work.note_writer(out.writer_rule, out.writer_kind)
    return out


async def _personal_collection(ctx: WriteContext, names: Collection[str]) -> str:
    """The person writer's own personal collection among `names`; '' for any other."""
    from server.auth import sharing
    from server.auth.personal_namespace import namespace_owner
    from server.core.ch import get_client

    if ctx.principal is None or ctx.principal.rule != "person":
        return ""
    person = own_namespace.person_behind(ctx.auth).lower()
    for n in sorted(names) if person else ():
        if sharing.is_personal(n):
            owner = await namespace_owner(get_client(), ctx.org, n)
            if owner and owner.lower() == person:
                return n
    return ""


# --- One current version per key --------------------------------------------------------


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

    rows = await memory_repo.live_heads_of_key(identity, memory_key, scope=scope, strong=strong)
    current = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
    return rules.pair_of(rows, current, own_actor=own_actor, table="loom.memory")


async def key_pairs(
    identity: Identity, memory_keys: Sequence[str]
) -> dict[str, Pair[dict[str, Any]]]:
    """`key_pair` for many keys of one identity at once, as a bulk write reads them: each
    key's live head under the target and under its derived shadow, with its version and
    label columns alone, in one sequentially consistent read, split by the request's label
    scope of the target. A key with no live head under either name is absent."""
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
    return {k: rules.pair_of(r, current, table="loom.memory") for k, r in rows.items()}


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
    return rules.pair_of(rows, current)


# The source_trace of the tombstone a keyed write or a copy leaves on its key's version
# under the other name (`supersede`).
SUPERSEDED_TRACE: Final = "superseded:label"


async def supersede(rows: Sequence[MemoryRow], *, trace: str) -> int:
    """Tombstone each of `rows`, live versions of a key under the other name than the one
    a keyed write just stored, with their vectors and chunks, so no read or search leg
    serves the replaced text. Each tombstone is drawn over the version read and sends no
    webhook, writes no audit row and refuses no value: a reader the version was hidden
    from learns nothing of it. A version that moved since the read is left: a newer write
    stands, and reads resolve the pair by its served version. Returns how many were
    tombstoned."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks
    from server.memory.store.pg_memory import AdmissionContendedError, HeadMoved
    from server.memory.store.rows import version_over

    done = 0
    for row in rows:
        version = version_over(row)
        tombstone = memory_repo.build_memory_version_row(
            row,
            version=version,
            updated_at=memory_repo.written_now(),
            tombstoned_at=datetime.now(UTC),
            source_trace=trace,
            expires_at=None,
        )
        try:
            await memory_repo.insert_versions_over_heads([tombstone], [row], exact=True)
        except (AdmissionContendedError, HeadMoved):
            continue
        done += 1
        await memory_repo.tombstone_embeddings_for_key(
            row.org,
            row.namespace,
            row.agent,
            row.user_id,
            row.session_id,
            row.memory_key,
            ts=naive_utc_now(),
            version=version,
        )
        await set_chunks.tombstone_row_chunks_fail_open(row)
    if done:
        log.debug("label pair: %d hidden version(s) superseded", done)
    return done


# The label sets and removal entries this process stored, so a later write of the same
# label writes neither again. Put only once both inserts were acknowledged.
_known_sets: TtlCache[tuple[str, str, int], bool] = TtlCache(
    3600, name="memory.label_sets_written", maxsize=100_000
)
_known_removals: TtlCache[tuple[str, str, RemovalKey], bool] = TtlCache(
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


def _removal_key(entry: str) -> RemovalKey:
    """A removal entry the label rules computed, as its parts."""
    key = label_scope.removal_key(entry)
    if key is None:
        raise ValueError(f"not a removal entry: {entry!r}")
    return key


async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
    """Store what a row of `label` written into `target` needs before the row: its label
    set under the target's shadow and each removal entry in the target's summary, by
    waited inserts (Postgres under its authority). A row is never stored without its
    entries; an entry whose row is not stored only adds a predicate. A removal entry the
    summary holds and no count cleared is not written again, and an estimate is never
    lowered. A new removal entry moves the org's removal watermark, so every process reads
    the summary again. Raises `DerivationPendingError` when a write fails: nothing of the
    write is stored, and the caller retries. A label this write's per-item reads settled
    stores its item set before anything else (`record_items`)."""
    if label.attributed:
        await record_items(org, label)
    shadow = naming.shadow_of(target)
    set_key = (org, shadow, label.label_set_id)
    new_set = label.stored_apart and _known_sets.get(set_key) is None
    keys = [_removal_key(e) for e in label.reach_removed]
    new_keys = [k for k in keys if _known_removals.get((org, target, k)) is None]
    if not new_set and not new_keys:
        return
    try:
        _, moved = await asyncio.gather(
            _write_set(org, shadow, label, actor) if new_set else _nothing(),
            _write_removals(org, target, new_keys, actor),
        )
        if moved:
            await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
    except Exception as e:  # any failure: an entry not stored stores no row, the caller retries
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    if new_set:
        set_stored(org, target, label)
    for k in new_keys:
        _known_removals.put((org, target, k), True)


def set_stored(org: str, target: str, label: LabelSet) -> None:
    """Note that `label`'s set is stored under `target`'s shadow: a later write of it
    stores it no more, and this process reads the shadow's sets again. Called once the
    set's insert is acknowledged, by `record_write` or after the commit of a Postgres
    transaction that stored it with its row."""
    shadow = naming.shadow_of(target)
    _known_sets.put((org, shadow, label.label_set_id), True)
    namespace_labels.drop_shadow_sets(org, shadow)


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
    except (
        Exception
    ) as e:  # any failure: a set whose id is unknown names no row, the caller retries
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    return set_id


async def record_item_set(org: str, items: Collection[label_scope.ItemRef]) -> int:
    """Store the item set of `items` under its id (`item_set_for`) and answer that id (0
    for none), the one a label that carries them names, before that label set and before
    any row that carries it, by a waited insert (Postgres under its authority). No process
    remembers a set as stored, since a purge in any process can retire it. Raises
    `DerivationPendingError` when a read or the write fails: the caller stores neither,
    and retries."""
    set_id = await item_set_for(org, items)
    if set_id:
        await _insert_items(org, set_id, items)
    return set_id


async def record_items(org: str, label: LabelSet) -> None:
    """Store the item set of `label`, which this write's per-item reads settled
    (`LabelSet.attributed`), under the id it names, before its label set and any row that
    carries it, and count the write's outcome by writer kind: once, when the write is
    settled over the version it revises and stored. Raises `DerivationPendingError` when
    the insert fails: nothing of the write is stored, and the caller retries."""
    await _insert_items(org, label.item_set_id, label.items)
    if label.resolved is not None:
        metrics.count_write_derived_from_mirror(label.resolved.outcome, label.writer_kind)


async def _insert_items(org: str, set_id: int, items: Collection[label_scope.ItemRef]) -> None:
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    try:
        await store.insert_set(org, set_id, items)
    except Exception as e:  # any failure: a set not stored names no row, the caller retries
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


async def _nothing() -> None:
    return None


async def _write_set(org: str, shadow: str, label: LabelSet, actor: str) -> None:
    store = label_sets_pg if pg.enabled() else label_sets
    await store.insert_set(
        org,
        shadow,
        label.label_set_id,
        label.entries,
        actor=actor,
        item_set_id=label.item_set_id,
        item_count=len(label.items),
    )


async def _write_removals(org: str, target: str, keys: list[RemovalKey], actor: str) -> bool:
    """Store the entries of `keys` the summary lacks or holds cleared; whether one was."""
    if not keys:
        return False
    if pg.enabled():
        await label_sets_pg.insert_removals(org, target, keys, actor=actor)
        return True
    held = await label_sets.removal_entries(org, target, keys)
    stale = [(k, held.get(k, (0, True))[0]) for k in keys if held.get(k, (0, True))[1]]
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
        revised = await with_revised_items(ctx.org, label, served, ctx=ctx)
        assert revised is not None  # a computed label stays one
        return revised
    except ValidationError as e:
        return e


def past_alone_max() -> ValidationError:
    """The refusal of a bulk entry to write alone (a label that names or drops a namespace,
    over its own or the version it replaces) past the first `ALONE_MAX` of its call: each
    is a single write, with its own embedding, check and inserts. It refuses that entry
    alone, before any write; the call's other entries are stored."""
    return ValidationError(
        ALONE_MAX_TEXT.format(limit=ALONE_MAX),
        reason="labelled_entries_over_limit",
        limit=ALONE_MAX,
    )


def refusal_text(e: LoomServerError) -> str:
    """The message of the refusal `e` as the request's transport words it: over MCP its
    `mcp_message` when it has one, which names only the fields MCP lists."""
    said = getattr(e, "mcp_message", "")
    if said and call_transport() == "mcp":
        return str(said)
    return str(e.to_detail().get("message") or "")


def reply_fields(label: LabelSet) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed, and the
    namespaces the stored label names."""
    return {
        "label_checked": label.checked,
        "label_unchecked_reason": label.unchecked_reason,
        "input_namespaces": list(label.names),
    }


def row_fields(label: LabelSet) -> dict[str, Any]:
    """The answer fields of a row the write stored under `label`: `reply_fields` and its
    per-item outcome (`per_item_fields`)."""
    return {**reply_fields(label), **per_item_fields(label)}


def answer_fields(label: LabelSet) -> dict[str, Any]:
    """The answer fields of a write that stores one row under `label`: `row_fields`, and
    `applied` when its per-item outcome was served otherwise (`per_item_applied`)."""
    return {**row_fields(label), "applied": per_item_applied([label])}


def audit_fields(label: LabelSet | None, refs: Sequence[str]) -> dict[str, Any]:
    """The label fields of a write's audit row: the writer rule and kind, whether the
    label was computed, the declaration it rests on and the run it cites, when one was
    computed, with the namespaces only a bot's token run read (`token_run_excluded`), those
    a declared-complete label leaves out (`excluded_reads`) and a public client's bot
    (`act`) when there are any; and the references the write sent in `derived_from`, when
    it sent any."""
    out: dict[str, Any] = {}
    if label is not None:
        out.update(
            writer_rule=label.writer_rule,
            writer_kind=label.writer_kind,
            label_checked=label.checked,
            label_unchecked_reason=label.unchecked_reason,
            declaration=label.declaration,
            derived_from_run=label.derived_from_run,
        )
        if label.token_run_excluded:
            out["token_run_excluded"] = list(label.token_run_excluded)
        if label.excluded_reads:
            out["excluded_reads"] = list(label.excluded_reads)
        if label.act:
            out["act"] = label.act
    if refs:
        out["derived_from"] = list(refs[:DERIVED_FROM_REFS_MAX])
    return out


# Each target's lapsed removal entries as `view_of` read them, kept for the rows of one
# answer: an answer of many rows reads each of its targets' once.
Lapses = dict[str, Mapping[str, tuple[Removal, LapseReason]]]


async def view_of(org: str, row: Any, lapses: Lapses | None = None) -> LabelView | None:
    """The label a read serves with `row` (a mapping, or an object with the label columns
    as attributes), a row the reader is served: its label namespaces, whether its label
    holds a person's entry, and its removal entries that lapsed whose namespace the reader
    holds, each with why. None for a row with neither a label entry nor a lapsed entry: no
    reader learns of a label from a row it is not served. An answer of many rows passes
    one `lapses` for them all."""
    from server.auth import authz

    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    entries = [str(e) for e in get("input_namespaces", ()) or ()]
    removed = sorted({str(e) for e in get("reach_removed", ()) or ()})
    if not entries and not removed:
        return None
    lapsed: list[LapsedEntry] = []
    if removed:
        target = naming.target_of(str(get("namespace", "") or ""))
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
    names = sorted(
        {label_scope.entry_namespace(e) for e in entries if not label_scope.is_person_entry(e)}
    )
    person = any(label_scope.is_person_entry(e) for e in entries)
    if not names and not person and not lapsed:
        return None
    return LabelView(namespaces=names, person_only=person, lapsed=lapsed)


# What `audit_fields` says, past the writer rule and kind, of a label computed from the
# writer's reads alone.
_FROM_READS: Final[dict[str, Any]] = {
    "label_checked": True,
    "label_unchecked_reason": "",
    "declaration": "",
    "derived_from_run": "",
}


def bulk_audit_fields(entries: Sequence[tuple[str, LabelSet, Sequence[str]]]) -> dict[str, Any]:
    """The label fields of a bulk write's one audit row over its stored `entries` (key,
    label, the references the entry sent in `derived_from`): the writer rule and kind,
    which are the call's, and by key the other fields (`audit_fields`) of each entry whose
    label is not computed from the writer's reads alone: one it declared, one stored
    unchecked, one that cites a run or items."""
    out: dict[str, Any] = {}
    declared: dict[str, dict[str, Any]] = {}
    for key, label, refs in entries:
        fields = audit_fields(label, refs)
        out["writer_rule"] = fields.pop("writer_rule")
        out["writer_kind"] = fields.pop("writer_kind")
        if fields != _FROM_READS:
            declared[key] = fields
    if declared:
        out["labels"] = declared
    return out


# --- Derived rows ------------------------------------------------------------------------


async def derivation_gated() -> bool:
    """Whether every live build carries a derived row's removals
    (`label_scope.DERIVED_LABEL_MIGRATION`); an unread fleet answers False. Read once per
    pass: before it, a row that carries removals feeds no derivation."""
    return await machines.fleet_at_cached(label_scope.DERIVED_LABEL_MIGRATION)


def derive_from[R: Mapping[str, Any]](worker: str, rows: Sequence[R], *, gated: bool) -> list[R]:
    """The rows of `rows` `worker` may derive from (`rules.derivable`), the rest counted in
    `loom.labels.derivation_skipped`."""
    kept, skipped = rules.derivable(rows, gated=gated)
    if skipped:
        metrics.count_labels_derivation_skipped(worker, skipped)
        log.debug("%s: %d labelled row(s) left out of a derivation", worker, skipped)
    return kept  # type: ignore[return-value]


def skips_namespace(worker: str, namespace: str) -> bool:
    """Whether a derivation pass leaves `namespace` out: a shadow holds only labelled rows,
    which no derivation reads."""
    if naming.is_shadow(namespace):
        log.debug("%s: shadow namespace %s left out", worker, namespace)
        return True
    return False
