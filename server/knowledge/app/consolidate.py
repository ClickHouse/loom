"""Consolidating registrations of one upstream tenant into one (`knowledge.source.consolidate`,
docs/architecture/document-sources.md, "Consolidating duplicate registrations").

An org admin who administers every collection named picks the registration that stays
(the survivor) and those that retire, all active central registrations of one tenant
(`source_covering.central`). The dry run answers, under one `preview_sha256`:

- the people who read a retiring copy through grants on its collection and the collections
  above it and would not read the survivor (`collection_readers`), and for them the grants
  it offers: each subject granted on a retiring copy's lineage that holds someone losing
  reach, offered on the survivor's own collection, never a child, with the other sources
  and item counts that grant opens and the acknowledgement renewal grants.create takes
  with it (`collection_wide_ack.renew_for_grant`). The grants are confirmed apart, through
  grants.create; a dry run after them lists no one;
- for each retiring registration, the items it and the survivor hold, the items only it
  holds (each named only where its list admits the caller: a per-item copy through the
  item check, a collection-wide one to its collection's admin), the labelled and kept
  rows carrying such an item, and the decisions mined from its copies.

The hash covers the registrations, the options and the live grants on every lineage named,
never a count. A confirm is a person's act over HTTP (`document_rules.require_person`). It
runs under one cluster lease per tenant, and journals each step before it runs it with a
record id the same for every attempt, so a confirm sent again after a crash writes no
second record and redoes nothing a step finished: an edge or a label already re-pointed is
left as it is, and a retired registration is skipped. For each retiring registration it
keeps the registration with `keep_reason` as its duplicate reason, or extends the
survivor's items with its own and leaves it until the survivor's next listing holds them
(`extend`), or retires it. Retiring maps each item both hold to the survivor's copy, page
by page: the decisions citing the retiring copy gain an edge at the survivor's copy whose
pass names the consolidation (`decision_lineage.repoint_edges`), per-item label entries
name the survivor's copy where both are per item (`labels.repoint_items`), and then the
registration is removed with its copies (`sources.handle_knowledge_source_remove`), whose
cascade keeps each decision citing a live copy elsewhere and applies the derived-record
rule to the rest. A label entry naming a retiring item that a collection-wide survivor
holds, or that no survivor holds, is then served to nobody and listed `label_item_gone`.

The op refuses 409 `consolidation_blocked` while the survivor is not ready to take the
tenant's copies (`_blocked`): it stores more than COPIES_PER_ITEM_MAX copies per item
across the tenant's other registrations kept without a reason, or its permission clock is
more than LAG_MISSED_S past its bound. Nothing new is stored about people.
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, Literal

from server.auth import authz, sharing
from server.auth.context import current_auth
from server.core import governance_journal, leases
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.principals import EVERYONE
from server.identity.app import collection_readers
from server.identity.domain import widening
from server.knowledge.api.models_sources import (
    CONSOLIDATE_NAMED_MAX,
    CONSOLIDATE_OFFERS_MAX,
    CONSOLIDATE_OPENS_MAX,
    ConsolidateGrantOffer,
    ConsolidateOpened,
    ConsolidateRetiring,
    KnowledgeSourceConsolidateInput,
    KnowledgeSourceConsolidateOutput,
    KnowledgeSourceRegistration,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    collection_wide_ack,
    document_rules,
    item_check,
    mirrors,
    overlap,
    source_covering,
    sources,
)
from server.knowledge.domain import modes
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import MIRROR_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import documents
from server.knowledge.store import sources as store
from server.memory.app import decision_lineage, labels
from server.memory.app.provenance import writer_actor
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role, grant_rank

OP: Final = "knowledge.source.consolidate"
JOURNAL_KIND: Final = "source_consolidation"
# The readiness the survivor shows before it takes the tenant's copies: its copies per
# item across the tenant's registrations kept without a reason, and how far past its
# bound its permission clock may run. Not settings: the rule that opens the cutover.
COPIES_PER_ITEM_MAX: Final = 1.05
LAG_MISSED_S: Final = 7 * 86_400
# not a setting: the item addresses one page of the confirm's map reads
_PAGE: Final = 1000
# not a setting: the items only a retiring copy holds whose labelled rows a dry run counts
_LABELLED_ITEMS_MAX: Final = 2000
# not a setting: the labelled rows one retiring copy's count reads
_LABELLED_ROWS_MAX: Final = 1000
# not a setting: the other registrations the readiness check counts against the survivor
_OTHERS_MAX: Final = 20
# The lease one tenant's consolidation holds: renewed while it runs, so its TTL bounds
# only how long a dead holder keeps it.
_LEASE_TTL_S: Final = 60.0
_LEASE_WAIT_S: Final = 5.0

Outcome = Literal["retire", "extend", "keep"]


@dataclass(frozen=True)
class _Retiring:
    src: KnowledgeSource
    copies: documents.CopySet | None
    view: ConsolidateRetiring


@dataclass(frozen=True)
class _Plan:
    survivor: KnowledgeSource
    copies: documents.CopySet | None
    retiring: list[_Retiring]
    losing: list[str]
    losing_truncated: bool
    offers: list[ConsolidateGrantOffer]
    preview_sha256: str


async def handle_knowledge_source_consolidate(
    input: KnowledgeSourceConsolidateInput,
) -> KnowledgeSourceConsolidateOutput:
    """A dry run of the consolidation, or its confirm with the dry run's hash."""
    if input.extend and input.keep_reason:
        raise ValidationError("send extend or keep_reason, not both", field="keep_reason")
    if not input.dry_run:
        document_rules.require_person("consolidation")
    await _require_admin(input)
    survivor, retiring = await _parties(input, confirming=not input.dry_run)
    if input.dry_run:
        plan = await _plan(input, survivor, retiring)
        await _blocked(plan)
        return _answer(input, plan, dry_run=True)
    lease = f"consolidate:{_lease_key(input.org, survivor.tenant_key)}"
    try:
        async with leases.cluster_lease(lease, ttl_s=_LEASE_TTL_S, wait_s=_LEASE_WAIT_S):
            plan = await _plan(input, survivor, retiring)
            await _blocked(plan)
            widening.require_preview(
                input.preview_sha256,
                plan.preview_sha256,
                needs="a consolidation needs the preview_sha256 of its dry run "
                "(knowledge.source.consolidate with dry_run=true)",
            )
            done = [await _run(input, plan, r) for r in plan.retiring]
    except leases.LeaseBusy:
        raise OverloadedError(
            "another consolidation of this upstream is running; retry once it ends"
        ) from None
    note_budget_shape("confirm")  # after the removals, which note their own
    out = _answer(input, plan, dry_run=False)
    for view, finished in zip(out.retiring, done, strict=True):
        view.done = finished
    return out


def _lease_key(org: str, tenant: str) -> str:
    return hashlib.sha256(f"{org}\x1f{tenant}".encode()).hexdigest()[:32]


async def _require_admin(input: KnowledgeSourceConsolidateInput) -> None:
    """An org admin's own authority in the org, who administers each namespace named; a
    namespace the caller does not administer answers as a missing source."""
    auth = current_auth()
    if auth is not None and not authz.org_wide_admin(auth, input.org):
        raise AuthInsufficientError(
            "an org admin consolidates registrations, in their own authority in the org"
        )
    for ref in [input.survivor, *input.retiring]:
        if not await authz.row_in_scope(input.org, ref.namespace, Role.ADMIN):
            raise domain.source_not_found(ref.namespace, ref.name)


async def _parties(
    input: KnowledgeSourceConsolidateInput, *, confirming: bool
) -> tuple[KnowledgeSource, list[KnowledgeSource]]:
    """The survivor and the retiring registrations, each an active central registration of
    one tenant. A confirm also takes a retiring registration it already retired, which
    its hash still names by id."""
    with sequential_reads():
        survivor = await _registration(input.org, input.survivor, active=True)
        retiring = [
            await _registration(input.org, ref, active=not confirming) for ref in input.retiring
        ]
    if not source_covering.central(survivor) or not survivor.tenant_key:
        raise BadConfigError(
            f"source {survivor.name!r} is not a central registration whose upstream tenant "
            "is known; pick one Duplicates lists",
            reason="not_central",
        )
    seen = {survivor.source_id}
    for src in retiring:
        if src.source_id in seen:
            raise ValidationError(f"source {src.name!r} is named twice", field="retiring")
        seen.add(src.source_id)
        if src.tenant_key != survivor.tenant_key or not source_covering.central(src):
            raise BadConfigError(
                f"source {src.name!r} is not a central registration of the survivor's "
                "upstream tenant",
                reason="not_same_tenant",
            )
    return survivor, retiring


async def _registration(
    org: str, ref: KnowledgeSourceRegistration, *, active: bool
) -> KnowledgeSource:
    src = await store.latest_source(org, ref.namespace, ref.name)
    if src is None or (active and not src.active):
        raise domain.source_not_found(ref.namespace, ref.name)
    return src


async def _plan(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: list[KnowledgeSource],
) -> _Plan:
    homes = await mirrors.single_live_mirrors(
        input.org, (s.namespace for s in [survivor, *retiring] if s.access in MIRROR_ACCESS)
    )
    own = overlap.copy_set(survivor, homes.get(survivor.namespace, ""))
    views = [
        await _retiring(
            input, survivor, own, src, overlap.copy_set(src, homes.get(src.namespace, ""))
        )
        for src in retiring
    ]
    losing, everyone = await _losing(input.org, survivor, [r for r in retiring if r.active])
    offers = await _offers(input.org, survivor, retiring, losing, everyone)
    shown = sorted(losing | ({EVERYONE} if everyone else set()))
    return _Plan(
        survivor=survivor,
        copies=own,
        retiring=views,
        losing=shown[:CONSOLIDATE_NAMED_MAX],
        losing_truncated=len(shown) > CONSOLIDATE_NAMED_MAX,
        offers=offers,
        preview_sha256=await _hash(input, survivor, retiring),
    )


async def _hash(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: Sequence[KnowledgeSource],
) -> str:
    """The registrations by id, the options, and the live grants on each lineage named:
    a grant confirmed after the dry run changes who loses reach, so it asks for a new one."""
    places: set[str] = set()
    for src in [survivor, *retiring]:
        places.update(await collection_readers.lineage(input.org, src.namespace))
    granted = await collection_readers.grants_on(input.org, sorted(places))
    return widening.decision_hash(
        {
            "op": OP,
            "org": input.org,
            "survivor": survivor.source_id,
            "retiring": sorted(s.source_id for s in retiring),
            "extend": input.extend,
            "keep_reason": input.keep_reason,
        },
        grants=[(f"{ns}\x1f{subject}", str(rank)) for ns, subject, rank in granted],
    )


async def _retiring(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    own: documents.CopySet | None,
    src: KnowledgeSource,
    copies: documents.CopySet | None,
) -> _Retiring:
    org = input.org
    view = ConsolidateRetiring.model_validate({"namespace": src.namespace, "name": src.name})
    view.extendable = bool(src.items) and bool(survivor.items)
    if not src.active:
        view.done = True
        return _Retiring(src, copies, view)
    if copies is not None:
        view.items = await documents.held_items(org, copies)
        view.shared = await documents.shared_items(org, copies, own) if own is not None else 0
        view.only_here = max(0, view.items - view.shared)
    if view.only_here and own is not None and copies is not None:
        await _only_here(org, src, own, copies, view)
    tally = await decision_lineage.source_decisions(org, src.namespace, src.name)
    view.decisions, view.decisions_kept = tally.unfrozen + tally.frozen, tally.frozen
    view.outcome = _outcome(input, view)
    return _Retiring(src, copies, view)


def _outcome(input: KnowledgeSourceConsolidateInput, view: ConsolidateRetiring) -> Outcome:
    if not view.only_here:
        return "retire"
    if input.keep_reason:
        return "keep"
    return "extend" if input.extend and view.extendable else "retire"


async def _only_here(
    org: str,
    src: KnowledgeSource,
    own: documents.CopySet,
    copies: documents.CopySet,
    view: ConsolidateRetiring,
) -> None:
    """The items only `src` holds, named where the caller may read each, and the labelled
    rows carrying them: a per-item copy is named only where its list admits the caller; a
    collection-wide copy is read by its collection's admin, which the caller is."""
    first = await documents.item_addresses(
        org, copies, own, shared=False, after="", limit=_LABELLED_ITEMS_MAX
    )
    if src.access not in MIRROR_ACCESS:
        view.only_here_named = first[:CONSOLIDATE_NAMED_MAX]
        view.only_here_named_truncated = view.only_here > len(view.only_here_named)
        return
    refs = [ItemRef(copies.namespace, address + copies.suffix) for address in first]
    shown = refs[: CONSOLIDATE_NAMED_MAX * 2]
    checked = await item_check.check(org, shown)
    admitted = checked.admitted if checked is not None else frozenset()
    named = [r.source_uri.removesuffix(copies.suffix) for r in shown if r in admitted]
    view.only_here_named = named[:CONSOLIDATE_NAMED_MAX]
    view.only_here_named_truncated = view.only_here > len(view.only_here_named)
    view.labelled_rows, view.labelled_rows_truncated = await labels.rows_carrying_items(
        org, refs, _LABELLED_ROWS_MAX
    )
    if view.only_here > len(first):
        view.labelled_rows_truncated = True


async def _losing(
    org: str, survivor: KnowledgeSource, retiring: Sequence[KnowledgeSource]
) -> tuple[set[str], bool]:
    """The people who read a retiring copy through grants and would not read the survivor,
    and whether `everyone` reads a retiring copy and not the survivor."""
    found = await collection_readers.readers_in(
        org, sorted({survivor.namespace, *(s.namespace for s in retiring)})
    )
    kept = found[survivor.namespace]
    if kept.org_wide:
        return set(), False
    losing: set[str] = set()
    everyone = False
    for src in retiring:
        readers = found[src.namespace]
        losing |= readers.people - kept.people
        everyone = everyone or readers.org_wide
    return losing, everyone


async def _offers(
    org: str,
    survivor: KnowledgeSource,
    retiring: Sequence[KnowledgeSource],
    losing: set[str],
    everyone: bool,
) -> list[ConsolidateGrantOffer]:
    """For each subject granted read on a retiring copy's lineage that admits someone in
    `losing` (or `everyone`, when it is the one losing), a viewer grant of it on the
    survivor's namespace: the namespace itself, never a child, and for a group, an agent
    or everyone only a collection, which alone takes their grants."""
    if not losing and not everyone:
        return []
    places: set[str] = set()
    for src in retiring:
        if src.active:
            places.update(await collection_readers.lineage(org, src.namespace))
    granted = await collection_readers.grants_on(org, sorted(places))
    viewer = grant_rank("viewer")
    subjects = sorted({s.strip().lower() for _ns, s, rank in granted if rank >= viewer})
    members = await sharing.members_by_group(org, subjects)
    collection = sharing.is_collection(survivor.namespace)
    keeps: dict[str, int] = {}
    for subject in subjects:
        if subject == EVERYONE:
            reached = len(losing) + 1 if everyone else 0
        elif subject in members:
            reached = len({m.lower() for m in members[subject]} & losing)
        else:
            reached = 1 if subject in losing else 0
        if reached and (collection or subject in losing):
            keeps[subject] = reached
    if not keeps:
        return []
    opens, truncated = await _opened(org, survivor)
    out: list[ConsolidateGrantOffer] = []
    for subject in sorted(keeps)[:CONSOLIDATE_OFFERS_MAX]:
        renewal = await collection_wide_ack.renew_for_grant(
            org,
            survivor.namespace,
            subject,
            "viewer",
            op="grants.create",
            dry_run=True,
            preview_sha256="",
        )
        offer = ConsolidateGrantOffer(
            namespace=survivor.namespace,
            subject=subject,
            keeps=keeps[subject],
            opens=opens,
            opens_truncated=truncated,
        )
        if renewal.renewal is not None:
            offer.renewal = renewal.renewal
        out.append(offer)
    return out


async def _opened(org: str, survivor: KnowledgeSource) -> tuple[list[ConsolidateOpened], bool]:
    """The other active sources a grant on the survivor's namespace opens, at it and in
    the collections under it, each with the items it holds, at most CONSOLIDATE_OPENS_MAX."""
    under = await collection_readers.below(org, survivor.namespace)
    found = [
        s for s in await store.active_sources_in(org, under) if s.source_id != survivor.source_id
    ]
    found.sort(key=lambda s: (s.namespace, s.name))
    shown = found[:CONSOLIDATE_OPENS_MAX]
    homes = await mirrors.single_live_mirrors(
        org, (s.namespace for s in shown if s.access in MIRROR_ACCESS)
    )
    out = []
    for src in shown:
        copies = overlap.copy_set(src, homes.get(src.namespace, ""))
        items = await documents.held_items(org, copies) if copies is not None else 0
        out.append(ConsolidateOpened(namespace=src.namespace, name=src.name, items=items))
    return out, len(found) > CONSOLIDATE_OPENS_MAX


async def _blocked(plan: _Plan) -> None:
    """409 consolidation_blocked, naming the measure, while the survivor is not ready to
    take the tenant's copies: more than COPIES_PER_ITEM_MAX copies per item across the
    tenant's other registrations kept without a reason, or a permission clock more than
    LAG_MISSED_S past its bound."""
    survivor, own = plan.survivor, plan.copies
    leaving = {r.src.source_id for r in plan.retiring}
    if own is not None and (held := await documents.held_items(survivor.org, own)):
        others = [
            r
            for r in await source_covering.tenant_registrations(survivor.org, survivor.tenant_key)
            if r.source_id != survivor.source_id
            and r.source_id not in leaving
            and not r.duplicate_reason
        ][:_OTHERS_MAX]
        homes = await mirrors.single_live_mirrors(
            survivor.org, (r.namespace for r in others if r.access in MIRROR_ACCESS)
        )
        copies = held
        for other in others:
            theirs = overlap.copy_set(other, homes.get(other.namespace, ""))
            if theirs is not None:
                copies += await documents.shared_items(survivor.org, own, theirs)
        ratio = copies / held
        if ratio > COPIES_PER_ITEM_MAX:
            raise PreconditionFailedError(
                f"source {survivor.name!r} is stored {ratio:.2f} times per item across the "
                f"registrations of its upstream kept without a reason, above "
                f"{COPIES_PER_ITEM_MAX}: consolidate those or record their reason first, or "
                "pick another survivor",
                reason="consolidation_blocked",
                measure="copies_per_item",
            )
    lag = await _lag_missed_s(survivor)
    if lag is not None and lag > LAG_MISSED_S:
        raise PreconditionFailedError(
            f"source {survivor.name!r} has missed its permission lag bound for "
            f"{lag // 86_400} days: bring its listing within bound, or pick another survivor",
            reason="consolidation_blocked",
            measure="permission_lag",
        )


async def _lag_missed_s(src: KnowledgeSource) -> int | None:
    """How long the source's permission clock, as its newest catalogue clocks hold it, has
    been past its bound, in seconds; None where the clock does not apply or no clocks
    were computed."""
    try:
        home, _tag = domain.home(src)
    except ValueError:
        return None
    newest = (await catalog_store.newest_clocks_of(src.org, [home], [src.source_id])).get(
        (home, src.source_id)
    )
    clocks = modes.clocks_from_body(newest[1]) if newest else None
    if clocks is None or clocks.permissions.state == "not_applicable":
        return None
    at = clocks.permissions.at
    if at is None:
        return None
    due = at + timedelta(seconds=clocks.permissions.bound_s)
    return max(0, int((utc_now() - due).total_seconds()))


async def _run(input: KnowledgeSourceConsolidateInput, plan: _Plan, retiring: _Retiring) -> bool:
    """One retiring registration's outcome, each step journalled first; whether it is in
    place."""
    src, view = retiring.src, retiring.view
    if view.done:
        return True
    if view.outcome == "keep":
        await _journal(plan, src, "keep", {"reason_set": True})
        await _keep(src, input.keep_reason)
        return True
    if view.outcome == "extend":
        added = _extension(plan.survivor, src)
        await _journal(plan, src, "extend", {"items": len(added)})
        if added:
            await sources.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput.model_validate(
                    {
                        "org": input.org,
                        "namespace": plan.survivor.namespace,
                        "name": plan.survivor.name,
                        "add_items": added,
                    }
                )
            )
        return False
    await _journal(plan, src, "repoint", {"shared": view.shared})
    if plan.copies is not None and retiring.copies is not None:
        await _repoint(plan.survivor, plan.copies, src, retiring.copies)
    await _journal(plan, src, "retire", {})
    await sources.handle_knowledge_source_remove(
        KnowledgeSourceRemoveInput(
            org=input.org,
            namespace=src.namespace,
            name=src.name,
            confirm=src.name,
            delete_documents=True,
            reason="other",
        )
    )
    return True


def _extension(survivor: KnowledgeSource, src: KnowledgeSource) -> list[dict[str, object]]:
    held = {domain.item_key(i) for i in survivor.items}
    return [i for i in src.items if domain.item_key(i) not in held]


async def _keep(src: KnowledgeSource, reason: str) -> None:
    async with sources.sources_lease(src.org, src.namespace):
        fresh = await sources.fresh_under_lease(src, OP)
        if fresh.duplicate_reason != reason:
            await store.insert_source(dataclasses.replace(fresh, duplicate_reason=reason))


async def _repoint(
    survivor: KnowledgeSource,
    own: documents.CopySet,
    src: KnowledgeSource,
    copies: documents.CopySet,
) -> None:
    """Map each item both hold to the survivor's copy, a page at a time: decisions citing
    the retiring copy gain an edge at the survivor's, and per-item label entries name the
    survivor's copy where both copies are per item."""
    per_item = src.access in MIRROR_ACCESS and survivor.access in MIRROR_ACCESS
    after = ""
    while page := await documents.item_addresses(
        src.org, copies, own, shared=True, after=after, limit=_PAGE
    ):
        await decision_lineage.repoint_edges(
            src.org,
            {(copies.namespace, a + copies.suffix): (own.namespace, a + own.suffix) for a in page},
            source_name=survivor.name,
            pass_id=f"consolidation:{src.source_id}",
        )
        if per_item:
            await labels.repoint_items(
                src.org,
                {
                    ItemRef(copies.namespace, a + copies.suffix): ItemRef(
                        own.namespace, a + own.suffix
                    )
                    for a in page
                },
            )
        after = page[-1]


async def _journal(plan: _Plan, src: KnowledgeSource, step: str, extra: dict[str, object]) -> None:
    """The record of one step, written before it runs, with an id every attempt at the
    same confirm shares."""
    await governance_journal.record(
        governance_journal.Change(
            kind=JOURNAL_KIND,
            effect="restrictive",
            org=src.org,
            namespace=src.namespace,
            filed_on="namespace",
            body={
                "survivor": plan.survivor.source_id,
                "retiring": src.source_id,
                "step": step,
                **extra,
            },
            actor=writer_actor(),
            record_id=governance_journal.stable_record_id(
                JOURNAL_KIND, f"{plan.preview_sha256}:{src.source_id}:{step}"
            ),
        )
    )


def _answer(
    input: KnowledgeSourceConsolidateInput, plan: _Plan, *, dry_run: bool
) -> KnowledgeSourceConsolidateOutput:
    return KnowledgeSourceConsolidateOutput(
        org=input.org,
        survivor=KnowledgeSourceRegistration(
            namespace=plan.survivor.namespace, name=plan.survivor.name
        ),
        dry_run=dry_run,
        retiring=[r.view.model_copy() for r in plan.retiring],
        losing_reach=plan.losing,
        losing_reach_truncated=plan.losing_truncated,
        offers=plan.offers,
        preview_sha256=plan.preview_sha256 if dry_run else "",
    )


def consolidate_audit_subject(
    input: KnowledgeSourceConsolidateInput, output: Any
) -> dict[str, Any]:
    """What the audit row records: the registrations, the options and whether it was a dry
    run; the reason's text is a namespace admin's and stays in the registration row."""
    return {
        "survivor": input.survivor.model_dump(),
        "retiring": [r.model_dump() for r in input.retiring],
        "dry_run": input.dry_run,
        "extend": input.extend,
        "keep": bool(input.keep_reason),
    }


def consolidate_audit_namespace(input: KnowledgeSourceConsolidateInput, _output: Any) -> str:
    """The survivor's namespace, which the audit row is filed under."""
    return input.survivor.namespace


__all__ = [
    "COPIES_PER_ITEM_MAX",
    "LAG_MISSED_S",
    "consolidate_audit_namespace",
    "consolidate_audit_subject",
    "handle_knowledge_source_consolidate",
]
