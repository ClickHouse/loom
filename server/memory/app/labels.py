"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

`memory.set`, `memory.pin`, `knowledge.upsert` and the working-memory writes compute it
once in their wire handler, before any lock or retry (`label_for_write`). The evidence is
the request's run and the runs it continues; for a bot, the run of its token for the
write's delegator and audience, used only when the run recorded nothing; the run the write
cites (`derived_from_run`), once the writer may cite it; the items `derived_from` names
that the writer reads; and the namespaces `labels` declares, with `@me` read as the
writer's personal collection. The pure rules (`server.memory.domain.labels.compute`) drop
what every reader of the target reaches anyway, and refuse a label that names an access
mirror or more namespaces than `write_label_max_namespaces`, and a bot's write that
declares no derivation. A bot's write that declares nothing after reading nothing is
stored without a label on a stable op, and on every op until every live replica keeps the
record of runs' reads (`run_reads.gate`).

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
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import aliases, machines, namespace_labels, own_namespace, reach
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import grant_cache, label_scope, naming, pg, request_work
from server.core.background import bounded_gather, gather_or_cancel
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivedFromMirrorError,
    LabelTooWideError,
    ValidationError,
)
from server.core.label_scope import PERSON_ENTRY_PREFIX, RemovalRule, entry_namespace
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.memory.api.models_labels import LABELS_MAX
from server.memory.app import run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Pair,
    Principal,
    Refusal,
    RowLabel,
    TargetFacts,
    WriterRule,
    is_person_entry,
)
from server.memory.domain.run_reads import READS_MAX, RunReads, ServedEntry, entry_text
from server.memory.store import label_sets, label_sets_pg
from server.memory.store.label_sets import RemovalKey
from server.observability import metrics, run_context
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
RUN_INCOMPLETE_TEXT: Final = (
    "This run lost reads while their record could not be stored, so this write's label is "
    "unknown; nothing was stored. Begin a new run for this write."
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
# The namespaces of `derived_from` items read at once, each one's items in one read.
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
        """The reference as the write sends it and its audit row keeps it."""
        return f"{self.kind}:{self.namespace}/{self.key}"


def parse_ref(ref: str) -> EvidenceRef:
    """`memory:<namespace>/<key>` or `knowledge:<namespace>/<source_uri>`, as
    `models_labels.DerivedRef` admits it."""
    kind, _, rest = ref.partition(":")
    namespace, _, key = rest.partition("/")
    return EvidenceRef("memory" if kind == "memory" else "knowledge", namespace, key)


@dataclass(frozen=True, slots=True)
class Declared:
    """What a write declares it came from: the items it names, the run it cites, the
    namespaces it names (None when `labels` was not sent; `()` for `labels: []`), and
    `derived_from_complete`."""

    derived_from: tuple[EvidenceRef, ...] = ()
    derived_from_run: str = ""
    labels: tuple[str, ...] | None = None
    complete: bool = False

    @classmethod
    def of(cls, input: LabelFields, refs: Iterable[EvidenceRef]) -> Declared:
        """The declaration as sent, each item once."""
        labels = None if input.labels is None else tuple(input.labels)
        items = tuple(dict.fromkeys(refs))
        return cls(items, input.derived_from_run, labels, input.derived_from_complete)

    @property
    def sent(self) -> tuple[str, ...]:
        """The items as references, which the write's audit row keeps."""
        return tuple(r.text for r in self.derived_from)


@dataclass(frozen=True, slots=True)
class WriteContext:
    """The write a label is computed for: its org, target namespace and op, the request's
    authorization, its writer (None with auth off) and the audience it reads for ('' for
    the caller alone)."""

    org: str
    target: str
    op: Operation
    auth: AuthInfo | None
    principal: Principal | None
    audience: str

    @classmethod
    def current(cls, org: str, target: str, op: str) -> WriteContext:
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
        )


async def label_for_write(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None
) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow`, `label_person` or
    `label_alias` for a declaration that names a derived shadow, a person's entry as an
    item's namespace or in a person's `labels`, or `@me` without a personal collection,
    `declares_derivation_required` for `derived_from_complete` from a writer not
    registered to declare, `derivation_unknown` for a run it may not cite,
    `derived_from_mirror`, `label_too_wide` and `derivation_required`, which a personal
    agent's undeclared write into a namespace that labels people's writes gets on every op;
    503 `derivation_pending` when a record, label state, grant or item it needs could not be
    read, or a person's run lost reads there. A bot's write that declares nothing after
    reading nothing is stored without a label (`checked` false) instead, when
    `_stores_unchecked` says so. Last, a label that names a namespace waits for every live
    build to store labelled rows, and one that drops a namespace for every reader of the
    target for every build to apply removals: 503 `rollout_incomplete` until then.
    `replaced`: the label of the version the write revises, when that version is served to
    the writer, which the answer keeps (`labels.union`), refused `label_too_wide` as a
    computed label is where the union widens past the limit (`held_to_width`). The writer
    rule and kind go on the call's ledger row."""
    label = await _computed(ctx, declared)
    if replaced is not None:
        label = held_to_width(rules.union(replaced, label), replaced)
    request_work.note_writer(label.writer_rule, label.writer_kind)
    return label


def held_to_width(label: LabelSet, *over: RowLabel) -> LabelSet:
    """`label`, built over the stored labels `over` (a union's replaced version, a
    summary's merged rows), or the 422 `label_too_wide` a computed label of its width
    answers when it widens past `write_label_max_namespaces` (`labels.widened`)."""
    limit = int(settings.write_label_max_namespaces)
    if (wide := rules.widened(label.entries, over, limit)) is not None:
        raise _refused(wide, limit)
    return label


async def _computed(ctx: WriteContext, declared: Declared) -> LabelSet:
    """`label_for_write`'s label from the write's own evidence and declarations."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person", derived_from=declared.sent)
    declared = _named(ctx, declared, p.rule)
    if declared.complete and not await declares_derivation(ctx, p):
        raise ValidationError(DECLARES_DERIVATION_TEXT, reason="declares_derivation_required")
    try:
        ev, facts = await _evidence(ctx, p, declared)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(ev, facts, p.rule, p.kind, max_namespaces=limit, family=p.family)
    if isinstance(out, Refusal):
        if out.reason == "derivation_pending":
            raise DerivationPendingError(RUN_INCOMPLETE_TEXT, run_incomplete=True)
        if not await _stores_unchecked(ctx.op, out):
            raise _refused(out, limit, _derivation_fields(ctx.op))
        # The write declared nothing: no run or item to keep.
        return LabelSet(
            (), (), p.rule, p.kind, checked=False, unchecked_reason="derivation_required"
        )
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    act = p.act if p.kind == "public_client" else ""
    return dataclasses.replace(
        out, derived_from_run=declared.derived_from_run, derived_from=declared.sent, act=act
    )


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


async def _stores_unchecked(op: Operation, out: Refusal) -> bool:
    """Whether a refusal for want of a declaration stores the write without a label
    instead: only when the writer's runs read nothing, and then on a stable op, or on any
    op while the run-reads gate is not open (no read is recorded then, so an empty record
    proves nothing). `labels: []` after a recorded read, and a refusal that names the
    setting it rests on, stay refused."""
    if out.reason != "derivation_required" or out.namespaces or out.setting:
        return False
    return op.maturity == "stable" or await run_reads.gate() != "open"


async def declares_derivation(ctx: WriteContext, p: Principal) -> bool:
    """Whether the writer is a bot registered to declare what each write derives from: by
    its own token's flags, or for a delegated or acting-for token by its bot's row, read
    past every write that landed."""
    if p.rule != "bot":
        return False
    if not (p.act or p.impersonated_by):
        return ctx.auth is not None and ctx.auth.bot_flags.declares_derivation
    if not p.bot_name:
        return False
    row = await machines.get(p.bot_name)
    return row is not None and row["org"] == ctx.org and bool(row.get("declares_derivation"))


async def person_user(ctx: WriteContext, label: LabelSet, requested: str) -> str:
    """The user a write of `label` stores: the person of its person entry, by their login
    handle as the directory spells it, so a user erasure under that handle reaches the row;
    '' when it holds none. Raises 422 `person_entry_user` when the request named another
    concrete user, compared in any case; an address is read as the handle the directory
    ties it to."""
    person = label.person
    if not person:
        return ""
    handle = await _handle(ctx, person)
    if requested in ("", "-", "*") or requested.lower() == handle.lower():
        return handle
    if "@" in requested and (await aliases.canonical_subject(ctx.org, requested)).lower() == (
        handle.lower()
    ):
        return handle
    raise ValidationError(PERSON_ENTRY_USER_TEXT, reason="person_entry_user")


async def _handle(ctx: WriteContext, person: str) -> str:
    """The login handle, as the directory stores it, of `person` (lower-cased, as a person
    entry names it): the write's audience's when it names the person, which the request's
    reach resolved already; else the account whose handle it is in any case, verified or
    not, or for an address no handle is, the person it is tied to. `person` as named when
    no account is it."""
    if rules.is_person_entry(ctx.audience) and rules.person_of(ctx.audience) == person:
        return ctx.audience.removeprefix(PERSON_ENTRY_PREFIX)
    handle = await aliases.account_handle(ctx.org, person)
    if handle is None and "@" in person:
        handle = await aliases.canonical_subject(ctx.org, person)
    return handle or person


def _derivation_fields(op: Operation) -> str:
    """The fields besides `labels` that declare a write's derivation on `op`, as a refusal
    names them: the working-memory writes take no `derived_from`."""
    if "derived_from" in op.input_model.model_fields:
        return "derived_from, derived_from_run"
    return "derived_from_run"


def _refused(out: Refusal, limit: int, fields: str = "") -> ValidationError:
    """The 422 a refusal of the label rules answers; `fields` as `_derivation_fields`, which
    only a refusal for want of a derivation names."""
    named, names = _listed(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=named
        )
    if out.reason == "label_too_wide" and out.cause == "persons":
        return LabelTooWideError(
            LABEL_PERSONS_TEXT.format(names=names),
            namespaces=named,
            limit=1,
            cause=out.cause,
        )
    if out.reason == "label_too_wide":
        return LabelTooWideError(
            LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
            namespaces=named,
            limit=limit,
            cause=out.cause,
        )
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
    ctx: WriteContext, p: Principal, declared: Declared
) -> tuple[Evidence, TargetFacts]:
    """The write's evidence, and what holds for its target over the namespaces it names.
    For a person's write, whether the target labels people's writes is read first, from
    the org's cached settings (`namespace_labels.label_person_writes`). The run records,
    the items, the writer's reach on the declared namespaces and the declared person
    entries are read at once, the first failure cancelling the rest; then the label state
    of the declared namespaces and of the items' targets in one read
    (`run_reads.label_state`), and the target's facts (`target_facts`)."""
    person_reads = p.rule == "person" and await namespace_labels.label_person_writes(
        ctx.org, ctx.target
    )
    # Tasks awaited together, so each result keeps its own type.
    run = asyncio.ensure_future(_run_reads(ctx, p, person_reads=person_reads))
    token = asyncio.ensure_future(_token_reads(ctx, p))
    cited = asyncio.ensure_future(
        _cited_reads(ctx, p, declared.derived_from_run, person_reads=person_reads)
    )
    items = asyncio.ensure_future(_item_rows(ctx, declared.derived_from))
    reached = asyncio.ensure_future(_declared_reach(ctx, declared.labels))
    persons = asyncio.ensure_future(_declared_persons(ctx, declared.labels))
    await gather_or_cancel(run, token, cited, items, reached, persons)
    (own, present), tok, cit = run.result(), token.result(), cited.result()
    if any(r.truncated for r in (own, tok, cit)):
        raise LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")
    rows, (read, unread) = items.result(), reached.result()
    carried = {str(e) for row in rows for e in row["input_namespaces"]}
    carried |= {label_scope.removal_holder(str(e)) for row in rows for e in row["reach_removed"]}
    targets = sorted({naming.target_of(str(row["namespace"])) for row in rows})
    known = await run_reads.label_state(ctx.org, [*read, *targets], also=unread)
    # A declared namespace the writer does not read adds its own entry alone.
    kept = {entry_text(ServedEntry(n, int(known[n].incarnation))) for n in unread}
    declared_entries = {entry_text(e) for e in run_reads.served_entries(known, read)} | kept
    served = run_reads.served_entries(known, targets, bot=run_reads.working_bot(p))
    item_entries = carried | {entry_text(e) for e in served}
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
        labels_given=declared.labels is not None,
        unread=tuple(sorted(kept)),
        request_audience=ctx.audience,
        complete=declared.complete,
    )
    evidence = (*ev.run, *ev.token_run, *ev.cited_run, *ev.derived_from, *ev.declared)
    names = {entry_namespace(e) for e in evidence if not is_person_entry(e)}
    return ev, await target_facts(ctx, names, person_reads=person_reads)


async def _run_reads(
    ctx: WriteContext, p: Principal, *, person_reads: bool
) -> tuple[RunReads, bool]:
    """The record of the request's run and the runs it continues, under the rule the
    recorder writes it by, and whether the run is the writer's: it is when its begin row
    names the writer's family, or when it is the caller's own session run whose begin row
    was lost with its reads (its incomplete marker then says so). A person's run is looked
    up only for a target that labels people's writes (`person_reads`), with its markers,
    since a run that lost reads refuses the write."""
    rid = run_reads.request_run()
    if not rid or (p.rule != "bot" and not person_reads):
        return _NO_READS, False
    b = await run_reads.family_of_run(ctx.org, rid)
    own = b.family == p.family if b is not None else rid == run_context.current_session_run()
    if not own:
        return _NO_READS, False
    read = run_reads.marked_reads if person_reads else run_reads.label_reads
    return await read(ctx.org, rules.run_key(rid), chain=True), True


async def _token_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """What a bot's token read for the write's delegator and audience."""
    if p.rule != "bot" or not p.token_id:
        return _NO_READS
    key = rules.token_run_key(p, ctx.audience)
    return await run_reads.label_reads(ctx.org, key, chain=False)


async def _cited_reads(
    ctx: WriteContext, p: Principal, run_id: str, *, person_reads: bool
) -> RunReads:
    """The reads of the run the write cites, once the writer may cite it; with its markers
    for a person's write that a run's lost reads refuse (`person_reads`)."""
    if not run_id:
        return _NO_READS
    return await run_reads.cited(ctx.org, run_id, p, marked=person_reads)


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
    (`_by_handle`)."""
    return await gather_or_cancel(*(_by_handle(ctx, n) for n in names or () if is_person_entry(n)))


async def _by_handle(ctx: WriteContext, entry: str) -> str:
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
    (`run_reads.served_entries`)."""
    keys: dict[tuple[str, str], list[str]] = {}
    for r in refs:
        keys.setdefault((r.kind, r.namespace), []).append(r.key)
    read = await bounded_gather(
        _ITEM_READS, (_items(ctx.org, kind, ns, wanted) for (kind, ns), wanted in keys.items())
    )
    return [row for rows in read for row in rows]


async def _items(
    org: str, kind: str, namespace: str, keys: list[str]
) -> Sequence[Mapping[str, Any]]:
    """The items at `keys` of one namespace as the writer reads them, by their namespace
    and label columns; none when it may not read the namespace. Raises
    `LabelStateUnavailable` when its reach on the namespace could not be verified or the
    items could not be read: an item it may have read is never left out of the label."""
    if not await _reaches(org, namespace):
        return ()
    try:
        if kind == "memory":
            import server.memory.store as memory_repo
            from server.identity.app.request_scope import request_scope

            # The keys under any agent, user and session the request's own scope reads.
            identity = memory_repo.Identity(
                org=org, namespace=namespace, agent="*", user_id="*", session_id="*"
            )
            return await memory_repo.label_heads_by_keys(identity, keys, scope=request_scope())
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
    """What holds now for the write's target over the namespaces its evidence names: its
    default label, from the org's cached settings; those of `names` granted to everyone in
    the org, with the removal rule each takes; the access mirrors among them; a person
    writer's own personal collection; and whether the target labels people's writes
    (`person_reads`, as the caller read it). The public reaches no target, and no name is
    granted to the public (`namespace_labels.everyone_granted`)."""
    if not names:
        return TargetFacts(ctx.target, label_person_writes=person_reads)
    everyone, org_readable = await namespace_labels.everyone_granted(ctx.org, names)
    granted: dict[str, RemovalRule] = {n: "everyone" for n in everyone}
    granted.update(dict.fromkeys(org_readable, "org_readable"))
    return TargetFacts(
        namespace=ctx.target,
        default_label=await namespace_labels.default_label(ctx.org, ctx.target),
        granted_everyone=granted,
        mirrors=frozenset(n for n in names if naming.is_mirror_name(n)),
        personal_collection=await _personal_collection(ctx, names),
        label_person_writes=person_reads,
    )


async def _personal_collection(ctx: WriteContext, names: Collection[str]) -> str:
    """The person writer's own personal collection among `names`; '' for any other."""
    from server.auth import sharing
    from server.auth.personal_namespace import namespace_owner
    from server.core.ch import get_client

    if ctx.principal is None or ctx.principal.rule != "person":
        return ""
    person = own_namespace.person_behind(ctx.auth).lower()
    if not person:
        return ""
    for n in sorted(names):
        if not sharing.is_personal(n):
            continue
        try:
            owner = await namespace_owner(get_client(), ctx.org, n)
        except Exception as e:  # an unread owner refuses the write (503), never decides a removal
            raise LabelStateUnavailable("A personal collection's owner could not be read.") from e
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

    rows = await memory_repo.live_heads_of_key(
        identity, memory_key, scope=scope, strong=strong, own_actor=own_actor
    )
    return await split_key(identity, rows, own_actor=own_actor)


async def split_key(
    identity: Identity, rows: Sequence[MemoryRow], *, own_actor: str = ""
) -> Pair[MemoryRow]:
    """`key_pair`'s split of a key's live versions `rows` (`memory_repo.live_heads_of_key`)
    by the request's label scope of the target."""
    current = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
    return rules.pair_of(rows, current, own_actor=own_actor, table="loom.memory")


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
    the label names a namespace, the target itself otherwise."""
    return naming.shadow_of(target) if label.entries else target


def label_columns(label: LabelSet) -> dict[str, Any]:
    """The label columns of a head row the write stores. A dependent row (chunks,
    embeddings) takes `label_set_id` and `reach_removed` from its head."""
    return {
        "input_namespaces": list(label.entries),
        "label_set_id": label.label_set_id,
        "reach_removed": list(label.reach_removed),
        "derived_from_run": label.derived_from_run,
    }


async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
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
    fails: nothing of the write is stored, and the caller retries."""
    if not label.entries and not label.reach_removed:
        return
    shadow = naming.shadow_of(target)
    keys = [label_scope.removal_parts(e) for e in label.reach_removed]
    try:
        incarnation = (await namespace_labels.facts(org, [target]))[target].incarnation
        live = await namespace_labels.live_removals(org, target) if keys else None
    except LabelStateUnavailable as e:
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    set_key = (org, shadow, incarnation, label.label_set_id)
    new_set = bool(label.entries) and _known_sets.get(set_key) is None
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


async def _write_set(org: str, shadow: str, label: LabelSet, actor: str) -> bool:
    """Store the set of `label` under `shadow` unless the shadow holds it live; whether it
    was stored or made live again, keeping what the shadow held of it but `removed`."""
    set_id, entries = label.label_set_id, label.entries
    if pg.enabled():
        return await label_sets_pg.insert_set(org, shadow, set_id, entries, actor=actor)
    held = await label_sets.stored_set(org, shadow, set_id)
    if held is not None and not held["removed"]:
        return False
    await label_sets.insert_set(org, shadow, set_id, entries, actor=actor, held=held)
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


def reply_fields(label: LabelSet, *, stored: bool) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed, and the
    namespaces the label of the row it `stored` names: none when it stored no row (a merge,
    a restatement or a dry run)."""
    return {
        "label_checked": label.checked,
        "label_unchecked_reason": label.unchecked_reason,
        "input_namespaces": list(label.names) if stored else [],
    }


def count_stored(op: str, label: LabelSet) -> None:
    """Count a stored write that rests on what it declared: one stored without a label
    for want of a declared derivation, one declared as content from outside Loom, or one
    declared complete; and a bot's write whose label left out what only its token run
    read."""
    if not label.checked:
        metrics.count_write_derivation_missing(op)
    elif label.declaration == "external":
        metrics.count_write_label_declared_empty(op, label.declaration)
    elif label.declaration == "complete":
        metrics.count_write_derivation_declared_complete(op)
    if label.token_run_excluded:
        metrics.count_write_token_run_excluded(op)


def audit_fields(label: LabelSet | None) -> dict[str, Any]:
    """The label fields of a write's audit row, when its wire handler computed a label:
    the writer rule and kind, whether the label was computed, the declaration it rests on,
    the run it cites, and, when there are any, the `derived_from` references it sent, the
    namespaces only a bot's token run read (`token_run_excluded`), those a declared-complete
    label leaves out (`excluded_reads`) and a public client's bot (`act`)."""
    if label is None:
        return {}
    out: dict[str, Any] = {
        "writer_rule": label.writer_rule,
        "writer_kind": label.writer_kind,
        "label_checked": label.checked,
        "label_unchecked_reason": label.unchecked_reason,
        "declaration": label.declaration,
        "derived_from_run": label.derived_from_run,
    }
    if label.derived_from:
        out["derived_from"] = list(label.derived_from)
    if label.token_run_excluded:
        out["token_run_excluded"] = list(label.token_run_excluded)
    if label.excluded_reads:
        out["excluded_reads"] = list(label.excluded_reads)
    if label.act:
        out["act"] = label.act
    return out
