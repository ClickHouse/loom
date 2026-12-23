"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

`memory.set`, `memory.pin` and `knowledge.upsert` compute it once in their wire handler,
before any lock or retry (`label_for_write`). The evidence is the request's run and the
runs it continues; for a bot, the run of its token for the write's delegator and audience,
used only when the run recorded nothing; the run the write cites (`derived_from_run`),
once the writer may cite it; the items `derived_from` names that the writer reads; and the
namespaces `labels` declares. The pure rules (`server.memory.domain.labels.compute`) drop
what every reader of the target reaches anyway, and refuse a label that names an access
mirror or more namespaces than `write_label_max_namespaces`, and a bot's write that
declares no derivation. A bot's write that declares nothing after reading nothing is stored
without a label on a stable op, and on every op until every live replica keeps the record
of runs' reads (`run_reads.gate`).

No labelled write is stored: a write whose label names a namespace is refused, 422
`label_too_wide` with cause `unstored`, after every other refusal.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import namespace_labels, own_namespace, reach
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import naming
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivedFromMirrorError,
    LabelTooWideError,
    ValidationError,
)
from server.core.label_scope import RemovalRule
from server.memory.app import run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Principal,
    Refusal,
    TargetFacts,
    is_person_entry,
    ns_of,
)
from server.memory.domain.run_reads import READS_MAX, RunReads, entry_text
from server.observability import metrics, run_context
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.memory.api.models_labels import LabelFields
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
LABEL_TOO_WIDE_TEXT: Final = (
    "This write's label names {n} namespaces after removals, past "
    "write_label_max_namespaces ({limit}): {names}."
)
TOO_MANY_READS_TEXT: Final = (
    "This run's record holds more namespaces than one label can be computed from; begin a "
    "new run for this write."
)
DERIVATION_PENDING_TEXT: Final = (
    "The record of this run's reads could not be read, so this write's label is unknown; "
    "nothing was stored. Retry."
)
LABEL_UNSTORED_TEXT: Final = (
    "This write's label would name {names}, and this build stores no labelled write; "
    "nothing was stored. Write from content every reader of the target may read."
)
LABEL_SHADOW_TEXT: Final = (
    "labels and derived_from name namespaces, not derived shadows: name the namespace "
    "without its ~derived suffix."
)
LABEL_PERSON_TEXT: Final = (
    "labels and derived_from name namespaces, and a name that starts with 'user:' is a "
    "person's label entry: name the namespace the content came from."
)
DERIVATION_COMPLETE_TEXT: Final = (
    "This build does not build a label from derived_from and labels alone: send the write "
    "without derived_from_complete."
)
# The derived_from items read at once.
_ITEM_READS: Final = 8
# A request with no run, or a person's, whose runs no label of this build reads.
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


async def label_for_write(ctx: WriteContext, declared: Declared) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow` or `label_person` for a
    declaration that names a derived shadow or a person's entry, `derivation_unknown` for a
    run it may not cite, `derived_from_mirror`, `label_too_wide` and `derivation_required`;
    503 `derivation_pending` when a record or label state it needs could not be read. A
    bot's write that declares nothing after reading nothing is stored without a label
    (`checked` false) instead, when `_stores_unchecked` says so. A label that names a
    namespace is refused last (`unstored`)."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person")
    named = (*(declared.labels or ()), *(r.namespace for r in declared.derived_from))
    if any(naming.is_shadow(n) for n in named):
        # Before any reach check: the gate answers no on a shadow, and an item read as
        # missing would leave its namespaces out of the label.
        raise ValidationError(LABEL_SHADOW_TEXT, reason="label_shadow")
    if any(is_person_entry(n) for n in named):
        # Its label entry ('user:...#0') would read as a person's, not a namespace's.
        raise ValidationError(LABEL_PERSON_TEXT, reason="label_person")
    if declared.complete:
        raise ValidationError(DERIVATION_COMPLETE_TEXT, reason="declares_derivation_required")
    try:
        run, token, cited, items, decl = await asyncio.gather(
            _run_reads(ctx, p),
            _token_reads(ctx, p),
            _cited_reads(ctx, p, declared.derived_from_run),
            _item_entries(ctx, declared.derived_from),
            _declared_entries(ctx.org, declared.labels),
        )
        if run.truncated or token.truncated or cited.truncated:
            raise LabelTooWideError(
                TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads"
            )
        ev = Evidence(
            run=tuple(sorted(run.entries)),
            run_recorded=run.recorded,
            token_run=tuple(sorted(token.entries)),
            token_recorded=token.recorded,
            cited_run=tuple(sorted(cited.entries)),
            cited=bool(declared.derived_from_run),
            derived_from=items,
            derived_from_given=bool(declared.derived_from),
            declared=decl,
            labels_given=declared.labels is not None,
        )
        names = {ns_of(e) for e in (*ev.run, *ev.token_run, *ev.cited_run, *items, *decl)}
        facts = await target_facts(ctx, names) if names else TargetFacts(ctx.target)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(ev, facts, p.rule, p.kind, max_namespaces=limit)
    if isinstance(out, Refusal):
        if await _stores_unchecked(ctx.op, out):
            metrics.count_write_derivation_missing(ctx.op.name)
            return LabelSet(
                (),
                (),
                p.rule,
                p.kind,
                checked=False,
                unchecked_reason="derivation_required",
                derived_from_run=declared.derived_from_run,
            )
        raise _refused(out, limit)
    if out.declaration:
        metrics.count_write_label_declared_empty(ctx.op.name, out.declaration)
    if out.entries:
        listed = ", ".join(out.names)
        raise LabelTooWideError(
            LABEL_UNSTORED_TEXT.format(names=listed),
            namespaces=out.names,
            limit=0,
            cause="unstored",
        )
    return dataclasses.replace(out, derived_from_run=declared.derived_from_run)


async def _stores_unchecked(op: Operation, out: Refusal) -> bool:
    """Whether a refusal for want of a declaration stores the write without a label
    instead: only when the writer's runs read nothing, and then on a stable op, or on any
    op while the run-reads gate is not open (no read is recorded then, so an empty record
    proves nothing). `labels: []` after a recorded read stays refused."""
    if out.reason != "derivation_required" or out.namespaces:
        return False
    return op.maturity == "stable" or await run_reads.gate() != "open"


def _refused(out: Refusal, limit: int) -> ValidationError:
    """The 422 a refusal of the label rules answers."""
    names = ", ".join(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=out.namespaces
        )
    if out.reason == "label_too_wide":
        return LabelTooWideError(
            LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
            namespaces=out.namespaces,
            limit=limit,
            cause=out.cause,
        )
    if out.namespaces:
        return DerivationRequiredError(
            DERIVATION_REQUIRED_READ_TEXT.format(names=names),
            namespaces=out.namespaces,
            mcp_message=DERIVATION_REQUIRED_READ_MCP_TEXT.format(names=names),
        )
    return DerivationRequiredError(
        DERIVATION_REQUIRED_TEXT, mcp_message=DERIVATION_REQUIRED_MCP_TEXT
    )


async def _run_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """The record of the request's run and the runs it continues, for a bot, under the
    rule the recorder writes it by: the run counts when its begin row names the writer's
    family, or when it is the caller's own session run whose begin row was lost with its
    reads (its incomplete marker then says so). A person's run labels none of this
    build's writes."""
    rid = run_reads.request_run()
    if p.rule != "bot" or not rid:
        return _NO_READS
    b = await run_reads.family_of_run(ctx.org, rid)
    own = b.family == p.family if b is not None else rid == run_context.current_session_run()
    if not own:
        return _NO_READS
    return await run_reads.reads_of(ctx.org, rules.run_key(rid), chain=True)


async def _token_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """What a bot's token read for the write's delegator and audience."""
    if p.rule != "bot" or not p.token_id:
        return _NO_READS
    return await run_reads.reads_of(ctx.org, rules.token_run_key(p, ctx.audience), chain=False)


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


async def _item_entries(ctx: WriteContext, refs: Sequence[EvidenceRef]) -> tuple[str, ...]:
    """The entries the `derived_from` items the writer reads contribute: each one's
    namespace and the namespaces its default label names, and the entries the item's own
    label carries and its removals name. An item the writer may not read contributes what
    a missing one does: nothing."""
    if not refs:
        return ()
    gate = asyncio.Semaphore(_ITEM_READS)

    async def one(ref: EvidenceRef) -> tuple[str, Sequence[str], Sequence[str]] | None:
        async with gate:
            return await _item(ctx, ref)

    found = [f for f in await asyncio.gather(*(one(r) for r in refs)) if f is not None]
    if not found:
        return ()
    carried = {e for _, labelled, _ in found for e in labelled}
    carried |= {r.rpartition(":")[0] for _, _, removed in found for r in removed}
    served = await run_reads.entries_of(ctx.org, {naming.target_of(ns) for ns, _, _ in found})
    return tuple(sorted(carried | {entry_text(e) for e in served}))


async def _item(
    ctx: WriteContext, ref: EvidenceRef
) -> tuple[str, Sequence[str], Sequence[str]] | None:
    """One item as the writer reads it (its namespace, label entries and removals), or
    None when it may not read it or it is missing. Raises `LabelStateUnavailable` when the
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
    return str(row.namespace), list(row.input_namespaces), list(row.reach_removed)


async def target_facts(ctx: WriteContext, names: Collection[str]) -> TargetFacts:
    """What holds now for the write's target over the namespaces its evidence names: its
    default label, whether the public reaches it, those of `names` granted to the public
    and to everyone in the org (with the removal rule each takes), the access mirrors among
    them, and a person writer's own personal collection."""
    gf = await namespace_labels.grant_facts(ctx.org, ctx.target, names)
    everyone: dict[str, RemovalRule] = {n: "everyone" for n in gf.granted_everyone}
    everyone.update(dict.fromkeys(gf.org_readable, "org_readable"))
    return TargetFacts(
        namespace=ctx.target,
        default_label=gf.default_label,
        public_reachable=gf.public_reachable,
        granted_public=gf.granted_public,
        granted_everyone=everyone,
        mirrors=frozenset(n for n in names if naming.is_mirror_name(n)),
        personal_collection=await _personal_collection(ctx, names),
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
        if sharing.is_personal(n):
            owner = await namespace_owner(get_client(), ctx.org, n)
            if owner and owner.lower() == person:
                return n
    return ""


def reply_fields(label: LabelSet) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed."""
    return {"label_checked": label.checked, "label_unchecked_reason": label.unchecked_reason}


def audit_fields(label: LabelSet | None, refs: Sequence[str]) -> dict[str, Any]:
    """The label fields of a write's audit row: the writer rule and kind, whether the
    label was computed, the declaration it rests on and the run it cites, when one was
    computed; and the references the write sent in `derived_from`, when it sent any (the
    op's bound on that list holds before the label is computed)."""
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
    if refs:
        out["derived_from"] = list(refs)
    return out
