"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

`memory.set`, `memory.pin` and `knowledge.upsert` compute it once in their wire handler,
before any lock or retry (`label_for_write`). The evidence is the request's run and the
runs it continues; for a bot, the run of its token for the write's delegator and audience,
used only when the run recorded nothing; the run the write cites (`derived_from_run`),
once the writer may cite it; the items `derived_from` names that the writer reads; and the
namespaces `labels` declares, with `@me` read as the writer's personal collection. The pure
rules (`server.memory.domain.labels.compute`) drop what every reader of the target reaches
anyway, and refuse a label that names an access mirror or more namespaces than
`write_label_max_namespaces`, and a bot's write that declares no derivation. A bot's write
that declares nothing after reading nothing is stored without a label on a stable op, and
on every op until every live replica keeps the record of runs' reads (`run_reads.gate`).

No labelled write is stored: a write whose label names a namespace is refused, 422
`label_too_wide` with cause `unstored`, after every other refusal.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import namespace_labels, own_namespace, reach
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import naming
from server.core.background import bounded_gather, gather_or_cancel
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivedFromMirrorError,
    LabelTooWideError,
    ValidationError,
)
from server.core.label_scope import RemovalRule
from server.memory.api.models_labels import LABELS_MAX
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
from server.memory.domain.run_reads import READS_MAX, RunReads, ServedEntry, entry_text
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
    "The run reads, grants or items this write's label is computed from could not be read, "
    "so its label is unknown; nothing was stored. Retry."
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
LABEL_ALIAS_TEXT: Final = (
    "@me in labels or derived_from names an end user's personal collection, and this "
    "writer has none: name the namespace the content came from."
)
DERIVATION_COMPLETE_TEXT: Final = (
    "This build does not build a label from derived_from and labels alone: send the write "
    "without derived_from_complete."
)
# The namespaces of `derived_from` items read at once, each one's items in one read.
_ITEM_READS: Final = 8
# A refusal names at most as many namespaces as one label may, and counts the rest.
_NAMES_LISTED: Final = LABELS_MAX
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


async def label_for_write(ctx: WriteContext, declared: Declared) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow`, `label_person` or
    `label_alias` for a declaration that names a derived shadow, a person's entry or `@me`
    without a personal collection, `derivation_unknown` for a run it may not cite,
    `derived_from_mirror`, `label_too_wide` and `derivation_required`; 503
    `derivation_pending` when a record, label state, grant or item it needs could not be
    read. A bot's write that declares nothing after reading nothing is stored without a
    label (`checked` false) instead, when `_stores_unchecked` says so. A label that names
    a namespace is refused last (`unstored`)."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person", derived_from=declared.sent)
    declared = _named(ctx, declared)
    try:
        ev, facts = await _evidence(ctx, p, declared)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(ev, facts, p.rule, p.kind, max_namespaces=limit)
    if isinstance(out, Refusal):
        if not await _stores_unchecked(ctx.op, out):
            raise _refused(out, limit)
        # The write declared nothing: no run or item to keep.
        return LabelSet(
            (), (), p.rule, p.kind, checked=False, unchecked_reason="derivation_required"
        )
    if out.entries:
        named, listed = _listed(out.names)
        raise LabelTooWideError(
            LABEL_UNSTORED_TEXT.format(names=listed), namespaces=named, limit=0, cause="unstored"
        )
    return dataclasses.replace(
        out, derived_from_run=declared.derived_from_run, derived_from=declared.sent
    )


def _named(ctx: WriteContext, declared: Declared) -> Declared:
    """The declaration with `@me` read as the writer's personal collection, as the write
    paths read it (`gateway.personal_namespace`), after the refusals that need no read: a
    derived shadow, a person's entry, `@me` from a writer with no personal collection, and
    `derived_from_complete`."""
    from server.auth.gateway import personal_namespace
    from server.auth.sharing import PERSONAL_ALIAS

    named = (*(declared.labels or ()), *(r.namespace for r in declared.derived_from))
    if any(naming.is_shadow(n) for n in named):
        # Before any reach check: the gate answers no on a shadow, and an item read as
        # missing would leave its namespaces out of the label.
        raise ValidationError(LABEL_SHADOW_TEXT, reason="label_shadow")
    if any(is_person_entry(n) for n in named):
        # Its label entry ('user:...#0') would read as a person's, not a namespace's.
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
    if declared.complete:
        raise ValidationError(DERIVATION_COMPLETE_TEXT, reason="declares_derivation_required")
    return declared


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
    named, names = _listed(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=named
        )
    if out.reason == "label_too_wide":
        return LabelTooWideError(
            LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
            namespaces=named,
            limit=limit,
            cause=out.cause,
        )
    if out.namespaces:
        return DerivationRequiredError(
            DERIVATION_REQUIRED_READ_TEXT.format(names=names),
            namespaces=named,
            mcp_message=DERIVATION_REQUIRED_READ_MCP_TEXT.format(names=names),
        )
    return DerivationRequiredError(
        DERIVATION_REQUIRED_TEXT, mcp_message=DERIVATION_REQUIRED_MCP_TEXT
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
    The run records, the items and the writer's reach on the declared namespaces are read
    at once, the first failure cancelling the rest; then the label state of the declared
    namespaces and of the items' targets in one read (`run_reads.label_state`), and the
    target's facts (`target_facts`)."""
    # Tasks awaited together, so each result keeps its own type.
    run = asyncio.ensure_future(_run_reads(ctx, p))
    token = asyncio.ensure_future(_token_reads(ctx, p))
    cited = asyncio.ensure_future(_cited_reads(ctx, p, declared.derived_from_run))
    items = asyncio.ensure_future(_item_rows(ctx, declared.derived_from))
    reached = asyncio.ensure_future(_declared_reach(ctx, declared.labels))
    await gather_or_cancel(run, token, cited, items, reached)
    if any(r.result().truncated for r in (run, token, cited)):
        raise LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")
    rows, (read, unread) = items.result(), reached.result()
    carried = {str(e) for row in rows for e in row["input_namespaces"]}
    carried |= {str(e).rpartition(":")[0] for row in rows for e in row["reach_removed"]}
    targets = sorted({naming.target_of(str(row["namespace"])) for row in rows})
    known = await run_reads.label_state(ctx.org, [*read, *targets], also=unread)
    # A declared namespace the writer does not read adds its own entry alone.
    kept = {entry_text(ServedEntry(n, int(known[n].incarnation))) for n in unread}
    declared_entries = {entry_text(e) for e in run_reads.served_entries(known, read)} | kept
    item_entries = carried | {entry_text(e) for e in run_reads.served_entries(known, targets)}
    ev = Evidence(
        run=tuple(sorted(run.result().entries)),
        run_recorded=run.result().recorded,
        token_run=tuple(sorted(token.result().entries)),
        token_recorded=token.result().recorded,
        cited_run=tuple(sorted(cited.result().entries)),
        cited=bool(declared.derived_from_run),
        derived_from=tuple(sorted(item_entries)),
        derived_from_given=bool(declared.derived_from),
        declared=tuple(sorted(declared_entries)),
        labels_given=declared.labels is not None,
        unread=tuple(sorted(kept)),
    )
    names = {
        ns_of(e) for e in (*ev.run, *ev.token_run, *ev.cited_run, *ev.derived_from, *ev.declared)
    }
    return ev, (await target_facts(ctx, names) if names else TargetFacts(ctx.target))


async def _run_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """The reads of the request's run and the runs it continues, for a bot, under the rule
    the recorder writes them by: the run counts when its begin row names the writer's
    family, or when it is the caller's own session run whose begin row was lost with its
    reads. A person's run labels none of this build's writes."""
    rid = run_reads.request_run()
    if p.rule != "bot" or not rid:
        return _NO_READS
    b = await run_reads.family_of_run(ctx.org, rid)
    own = b.family == p.family if b is not None else rid == run_context.current_session_run()
    if not own:
        return _NO_READS
    return await run_reads.label_reads(ctx.org, rules.run_key(rid), chain=True)


async def _token_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """What a bot's token read for the write's delegator and audience."""
    if p.rule != "bot" or not p.token_id:
        return _NO_READS
    key = rules.token_run_key(p, ctx.audience)
    return await run_reads.label_reads(ctx.org, key, chain=False)


async def _cited_reads(ctx: WriteContext, p: Principal, run_id: str) -> RunReads:
    """The reads of the run the write cites, once the writer may cite it."""
    if not run_id:
        return _NO_READS
    return await run_reads.cited(ctx.org, run_id, p)


async def _declared_reach(
    ctx: WriteContext, names: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """The namespaces `labels` declares that the writer reads, and those it does not. One
    it reads adds its own entry with those its default label names, as a read of it
    records; one it does not read adds its own entry alone, which the removal rules keep
    (`Evidence.unread`), so neither a refusal nor the label's width says what that
    namespace's settings or grants hold."""
    if not names:
        return [], []
    wanted = sorted(set(names))
    reached = await gather_or_cancel(*(_reaches(ctx.org, n) for n in wanted))
    read = [n for n, ok in zip(wanted, reached, strict=True) if ok]
    unread = [n for n, ok in zip(wanted, reached, strict=True) if not ok]
    return read, unread


async def _item_rows(ctx: WriteContext, refs: Sequence[EvidenceRef]) -> list[Mapping[str, Any]]:
    """The namespace and label columns of the `derived_from` items the writer reads. The
    items of one namespace are read together, `_ITEM_READS` namespaces at a time, and an
    item the writer may not read is left out, as a missing one is: it contributes nothing.
    A found item contributes its namespace and the namespaces its default label names, and
    the entries its own label carries and its removals name."""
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


async def target_facts(ctx: WriteContext, names: Collection[str]) -> TargetFacts:
    """What holds now for the write's target over the namespaces its evidence names: its
    default label, from the org's cached settings; those of `names` granted to everyone in
    the org, with the removal rule each takes; the access mirrors among them; and a person
    writer's own personal collection. The public reaches no target, and no name is granted
    to the public (`namespace_labels.everyone_granted`)."""
    everyone, org_readable = await namespace_labels.everyone_granted(ctx.org, names)
    granted: dict[str, RemovalRule] = {n: "everyone" for n in everyone}
    granted.update(dict.fromkeys(org_readable, "org_readable"))
    return TargetFacts(
        namespace=ctx.target,
        default_label=await namespace_labels.default_label(ctx.org, ctx.target),
        granted_everyone=granted,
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
        if not sharing.is_personal(n):
            continue
        try:
            owner = await namespace_owner(get_client(), ctx.org, n)
        except Exception as e:  # an unread owner refuses the write (503), never decides a removal
            raise LabelStateUnavailable("A personal collection's owner could not be read.") from e
        if owner and owner.lower() == person:
            return n
    return ""


def reply_fields(label: LabelSet) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed."""
    return {"label_checked": label.checked, "label_unchecked_reason": label.unchecked_reason}


def count_stored(op: str, label: LabelSet) -> None:
    """Count a stored write that rests on what it declared: one stored without a label
    for want of a declared derivation, or one declared as content from outside Loom."""
    if not label.checked:
        metrics.count_write_derivation_missing(op)
    elif label.declaration:
        metrics.count_write_label_declared_empty(op, label.declaration)


def audit_fields(label: LabelSet | None) -> dict[str, Any]:
    """The label fields of a write's audit row, when its wire handler computed a label:
    the writer rule and kind, whether the label was computed, the declaration it rests on,
    the run it cites, and the `derived_from` references it sent, when it sent any."""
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
    return out
