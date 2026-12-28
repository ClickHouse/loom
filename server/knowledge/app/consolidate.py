"""Consolidating registrations of one upstream tenant into one (`knowledge.source.consolidate`,
docs/architecture/document-sources.md, "Consolidating duplicate registrations").

An org admin who administers every collection named picks the registration that stays
(the survivor) and those that retire, all active registrations of one tenant that
Duplicates lists (`source_covering.duplicable`). The dry run answers, under one
`preview_sha256`:

- the people who read a retiring copy through grants on its collection and the collections
  above it and would not read the survivor (`collection_readers`), each named only where
  the caller may list a grant that admits them (on the retiring collection, or on a
  collection above it where the caller holds viewer, as `grants.list` needs), the rest
  counted; and for them the grants it offers: each subject granted read where the caller
  may list it that admits someone losing reach, offered on the survivor's own collection,
  never a child, with the other sources and item counts that grant opens and the
  acknowledgement renewal grants.create takes with it
  (`collection_wide_ack.renew_for_grant`). The grants are confirmed apart, through
  grants.create; a dry run after them lists no one;
- for each retiring registration, the items it and the survivor hold, the items only it
  holds (each named only where its list admits the caller: a per-item copy through the
  item check, a collection-wide one to its collection's admin), the labelled and kept
  rows carrying a per-item copy of it that the survivor's copy does not stand in for, and
  the decisions mined from its copies.

The lineage grants are read once per plan, and the hash covers the registrations, the
options and those grants, never a count. A registration's copies held in a mirror are
read on a request marked as reading one, as private work. A confirm is a person's act
over HTTP (`document_rules.require_person`). It runs under one cluster lease per tenant,
and records each step before it runs it as a `source_consolidation` evidence record, with
a record id the same for every attempt. A confirm sent again after a failure repeats no
step, since each is idempotent: an edge or a label already re-pointed is left as it is,
and a retired registration is skipped. For each retiring registration it keeps the
registration with `keep_reason` as its duplicate reason, or extends the survivor's items
with its own and leaves it until the survivor's next listing holds them (`extend`), or
retires it. Retiring maps each item both hold to the survivor's copy, page by page: the
decisions citing a collection-wide retiring copy gain an edge at the survivor's copy
whose pass names the consolidation (`decision_lineage.repoint_edges`; a copy in a mirror
is never mined, so no decision cites one), per-item label entries name the survivor's
copy where both are per item (`labels.repoint_items`), and then the registration is
removed with its copies (`sources.handle_knowledge_source_remove`), which records its own
removal and whose cascade keeps each decision citing a live copy elsewhere and applies
the derived-record rule to the rest. A label entry naming a retiring item that a
collection-wide survivor holds, or that no survivor holds, is then served to nobody and
listed `label_item_gone`: a label entry names a per-item copy, and a collection-wide copy
has none to name. The dry run counts those rows.

The op refuses 409 `consolidation_blocked` while the survivor is not ready to take the
tenant's copies (`_blocked`): its items are stored more than COPIES_PER_ITEM_MAX times per
item across the tenant's other registrations kept without a reason, or its permission
clock is more than LAG_MISSED_S past its bound; 409 `copies_unresolved` while a
registration read per item has no single live mirror to find its copies in; and 422
`not_extendable` for `extend` where a registration holding items the survivor does not,
or the survivor, reads no item list. Nothing new is stored about people.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, Literal

from server.auth import authz, sharing
from server.auth.context import current_auth
from server.core import governance_journal, leases, request_work
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.principals import EVERYONE, ORG_WIDE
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
# An evidence kind (`governance_journal.EVIDENCE_KINDS`): a restore never makes it again.
JOURNAL_KIND: Final = "source_consolidation"
# Not settings: the readiness a survivor shows before it takes the tenant's copies, how
# many times its items are stored across the tenant's registrations kept without a
# reason, and how far past its bound its permission clock runs.
COPIES_PER_ITEM_MAX: Final = 1.05
LAG_MISSED_S: Final = 7 * 86_400
# not a setting: the item addresses one page of the confirm's map reads
_PAGE: Final = 1000
# not a setting: the item addresses whose labelled rows a dry run counts per registration
_LABELLED_ITEMS_MAX: Final = 2000
# not a setting: the labelled rows one retiring copy's count reads
_LABELLED_ROWS_MAX: Final = 1000
# not a setting: the other registrations the readiness check counts against the survivor
_OTHERS_MAX: Final = 20
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_AT_ONCE: Final = 8
# The lease one tenant's consolidation holds: renewed while it runs, so its TTL bounds
# only how long a dead holder keeps it.
_LEASE_TTL_S: Final = 60.0
_LEASE_WAIT_S: Final = 5.0

Outcome = Literal["retire", "extend", "keep"]


@dataclass(frozen=True)
class _Retiring:
    src: KnowledgeSource
    copies: documents.CopySet | None  # None once it is retired
    view: ConsolidateRetiring


@dataclass(frozen=True)
class _Reach:
    """Who loses reach, named where the caller may list a grant that admits them, sorted,
    at most CONSOLIDATE_NAMED_MAX (`losing`); whether more do (`truncated`); and for each
    subject the caller may list granted read on a retiring copy's lineage that the
    survivor's namespace takes a grant of and that keeps someone reading, how many of the
    people named it keeps (`keeps`)."""

    losing: list[str]
    truncated: bool
    keeps: dict[str, int]


_NO_ONE: Final = _Reach([], False, {})


@dataclass(frozen=True)
class _Plan:
    survivor: KnowledgeSource
    copies: documents.CopySet
    retiring: list[_Retiring]
    reach: _Reach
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
    with _mirror_reads([survivor, *retiring]):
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


def _mirror_reads(held: Iterable[KnowledgeSource]) -> contextlib.AbstractContextManager[None]:
    """The scope a read of `held`'s copies runs in: for any whose copies live in a mirror,
    private work on a request marked as reading one (503 where it cannot be marked, which
    no op call meets)."""
    if not any(s.access in MIRROR_ACCESS for s in held):
        return contextlib.nullcontext()
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the registrations' copies cannot be read here")
    return private_work()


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
    """The survivor and the retiring registrations, each an active registration of one
    tenant that Duplicates lists (`source_covering.duplicable`). A confirm also takes a
    retiring registration it already retired, which its hash still names by id."""
    with sequential_reads():
        survivor = await _registration(input.org, input.survivor, active=True)
        retiring = [
            await _registration(input.org, ref, active=not confirming) for ref in input.retiring
        ]
    if not source_covering.duplicable(survivor):
        raise BadConfigError(
            f"source {survivor.name!r} is not a registration Duplicates lists: one holding "
            "its own credential of a known upstream tenant whose registrations read the "
            "same items",
            reason="not_central",
        )
    seen = {survivor.source_id}
    for src in retiring:
        if src.source_id in seen:
            raise ValidationError(f"source {src.name!r} is named twice", field="retiring")
        seen.add(src.source_id)
        if src.tenant_key != survivor.tenant_key or not source_covering.duplicable(src):
            raise BadConfigError(
                f"source {src.name!r} is not a registration of the survivor's upstream "
                "tenant that Duplicates lists",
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
    org = input.org
    homes = await mirrors.single_live_mirrors(
        org, (s.namespace for s in [survivor, *retiring] if s.access in MIRROR_ACCESS)
    )
    own = _copies(survivor, homes)
    held = [_copies(s, homes) if s.active else None for s in retiring]
    lines = {
        ns: await collection_readers.lineage(org, ns)
        for ns in sorted({survivor.namespace, *(s.namespace for s in retiring)})
    }
    granted = await collection_readers.grants_on(
        org, [place for line in lines.values() for place in line]
    )
    views = await bounded_gather(
        _AT_ONCE,
        [
            _retiring(input, survivor, own, src, copies)
            for src, copies in zip(retiring, held, strict=True)
        ],
    )
    reach = await _reach(org, survivor, [s for s in retiring if s.active], lines, granted)
    return _Plan(
        survivor=survivor,
        copies=own,
        retiring=views,
        reach=reach,
        offers=await _offers(org, survivor, reach.keeps),
        preview_sha256=_hash(input, survivor, retiring, granted),
    )


def _copies(src: KnowledgeSource, homes: Mapping[str, str]) -> documents.CopySet:
    """Where `src`'s live copies are; 409 copies_unresolved for a source read per item
    whose namespace has no single live mirror, where none of its copies can be found."""
    found = overlap.copy_set(src, homes.get(src.namespace, ""))
    if found is None:
        raise PreconditionFailedError(
            f"the copies of source {src.name!r} cannot be found: namespace "
            f"{src.namespace!r} has no single live mirror. Try again once it has one",
            reason="copies_unresolved",
        )
    return found


def _hash(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: Sequence[KnowledgeSource],
    granted: Sequence[collection_readers.Grant],
) -> str:
    """The registrations by id, the options, and the live grants on each lineage named:
    a grant confirmed after the dry run changes who loses reach, so it asks for a new one."""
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
    own: documents.CopySet,
    src: KnowledgeSource,
    copies: documents.CopySet | None,
) -> _Retiring:
    org = input.org
    view = ConsolidateRetiring.model_validate({"namespace": src.namespace, "name": src.name})
    view.extendable = bool(src.items) and bool(survivor.items)
    if copies is None:  # retired by an earlier attempt at the same confirm
        view.done = True
        return _Retiring(src, None, view)
    view.items = await documents.held_items(org, copies)
    view.shared = await documents.shared_items(org, copies, own)
    view.only_here = max(0, view.items - view.shared)
    first: list[str] = []
    if view.only_here:
        first = await documents.item_addresses(
            org, copies, own, shared=False, after="", limit=_LABELLED_ITEMS_MAX
        )
        await _name(org, src, copies, first, view)
    if src.access in MIRROR_ACCESS:
        every = survivor.access not in MIRROR_ACCESS
        await _labelled(org, own, copies, first, view, every=every)
    # Edges cite the source's documents in its namespace: a mirror's are never mined.
    tally = await decision_lineage.source_decisions(org, src.namespace, src.name)
    view.decisions, view.decisions_kept = tally.unfrozen + tally.frozen, tally.frozen
    view.outcome = _outcome(input, src, view)
    return _Retiring(src, copies, view)


def _outcome(
    input: KnowledgeSourceConsolidateInput, src: KnowledgeSource, view: ConsolidateRetiring
) -> Outcome:
    """What the confirm does with `src`; 422 not_extendable for `extend` where it holds
    items the survivor does not and either reads no item list to add them to."""
    if not view.only_here:
        return "retire"
    if input.keep_reason:
        return "keep"
    if not input.extend:
        return "retire"
    if not view.extendable:
        raise BadConfigError(
            f"source {src.name!r} holds items the survivor does not, and extend cannot add "
            "them: it or the survivor reads no item list. Retire it with them, or keep it "
            "with keep_reason",
            reason="not_extendable",
        )
    return "extend"


async def _name(
    org: str,
    src: KnowledgeSource,
    copies: documents.CopySet,
    only_here: list[str],
    view: ConsolidateRetiring,
) -> None:
    """The items only `src` holds of `only_here`, named where the caller may read each: a
    per-item copy only where its list admits the caller; a collection-wide copy to its
    collection's admin, which the caller is."""
    if src.access not in MIRROR_ACCESS:
        named = only_here[:CONSOLIDATE_NAMED_MAX]
    else:
        asked = [
            ItemRef(copies.namespace, a + copies.suffix)
            for a in only_here[: CONSOLIDATE_NAMED_MAX * 2]
        ]
        checked = await item_check.check(org, asked)
        admitted = checked.admitted if checked is not None else frozenset()
        named = [r.source_uri.removesuffix(copies.suffix) for r in asked if r in admitted]
    view.only_here_named = named[:CONSOLIDATE_NAMED_MAX]
    view.only_here_named_truncated = view.only_here > len(view.only_here_named)


async def _labelled(
    org: str,
    own: documents.CopySet,
    copies: documents.CopySet,
    only_here: list[str],
    view: ConsolidateRetiring,
    *,
    every: bool,
) -> None:
    """The labelled and kept rows carrying a per-item copy of `copies` that a retirement
    leaves served to nobody: one of the items only it holds (`only_here`, their first
    page) and, when the survivor's copies are read collection-wide (`every`), which no
    label entry names, one of those it shares too."""
    gone = view.items if every else view.only_here
    if not gone:
        return
    addresses = list(only_here)
    if every and len(addresses) < _LABELLED_ITEMS_MAX:
        addresses += await documents.item_addresses(
            org, copies, own, shared=True, after="", limit=_LABELLED_ITEMS_MAX - len(addresses)
        )
    refs = [ItemRef(copies.namespace, a + copies.suffix) for a in addresses]
    view.labelled_rows, more = await labels.rows_carrying_items(org, refs, _LABELLED_ROWS_MAX)
    view.labelled_rows_truncated = more or gone > len(addresses)


async def _reach(
    org: str,
    survivor: KnowledgeSource,
    retiring: Sequence[KnowledgeSource],
    lines: Mapping[str, list[str]],
    granted: Sequence[collection_readers.Grant],
) -> _Reach:
    """The people who read a retiring copy through grants and would not read the
    survivor, with `everyone` while it reads a retiring copy and not the survivor. A grant
    the caller may not list (on a collection above a retiring one where it holds no
    viewer) names no one: the people only such a grant admits are counted, and the
    subjects it names are not offered. A group's grant or everyone's is offered only on a
    collection, which alone takes them."""
    if not retiring:
        return _NO_ONE
    found = await collection_readers.readers_in(
        org, sorted({survivor.namespace, *(s.namespace for s in retiring)}), grants_read=granted
    )
    kept = found[survivor.namespace]
    if kept.org_wide:
        return _NO_ONE
    losing: set[str] = set()
    everyone = False
    for src in retiring:
        readers = found[src.namespace]
        losing |= readers.people - kept.people
        everyone = everyone or readers.org_wide
    if not losing and not everyone:
        return _NO_ONE
    above = {place for src in retiring for place in lines[src.namespace][1:]}
    listed = {s.namespace for s in retiring} | await collection_readers.listed_to_caller(org, above)
    viewer = grant_rank("viewer")
    subjects = {
        subject.strip().lower()
        for src in retiring
        for subject, rank in sharing.reach_map(
            src.namespace, [g for g in granted if g[0] in lines[src.namespace] and g[0] in listed]
        ).items()
        if rank >= viewer
    }
    members = await sharing.members_by_group(org, sorted(subjects))
    collection = sharing.is_collection(survivor.namespace)
    shown: set[str] = set()
    keeps: dict[str, int] = {}
    for subject in subjects:
        wide = subject in ORG_WIDE
        if wide:
            admitted = losing
        elif subject in members:
            admitted = {m.lower() for m in members[subject]} & losing
        else:
            admitted = {subject} & losing
        shown |= admitted
        if (admitted or wide) and (collection or not (wide or subject in members)):
            keeps[subject] = len(admitted)
    everyone_shown = everyone and not subjects.isdisjoint(ORG_WIDE)
    named = sorted(shown | ({EVERYONE} if everyone_shown else set()))
    hidden = bool(losing - shown) or (everyone and not everyone_shown)
    return _Reach(
        named[:CONSOLIDATE_NAMED_MAX], len(named) > CONSOLIDATE_NAMED_MAX or hidden, keeps
    )


async def _offers(
    org: str, survivor: KnowledgeSource, keeps: Mapping[str, int]
) -> list[ConsolidateGrantOffer]:
    """For each subject of `keeps`, a viewer grant of it on the survivor's namespace, never
    a child, with the sources it opens and its renewal dry run, read side by side."""
    subjects = sorted(keeps)[:CONSOLIDATE_OFFERS_MAX]
    if not subjects:
        return []
    opens, truncated = await _opened(org, survivor)
    renewals = await bounded_gather(
        _AT_ONCE,
        [
            collection_wide_ack.renew_for_grant(
                org,
                survivor.namespace,
                subject,
                "viewer",
                op="grants.create",
                dry_run=True,
                preview_sha256="",
            )
            for subject in subjects
        ],
    )
    out: list[ConsolidateGrantOffer] = []
    for subject, renewal in zip(subjects, renewals, strict=True):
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
    the collections under it, each with the items it holds, at most CONSOLIDATE_OPENS_MAX,
    counted side by side."""
    under = await collection_readers.below(org, survivor.namespace)
    found = [
        s for s in await store.active_sources_in(org, under) if s.source_id != survivor.source_id
    ]
    found.sort(key=lambda s: (s.namespace, s.name))
    shown = found[:CONSOLIDATE_OPENS_MAX]
    homes = await mirrors.single_live_mirrors(
        org, (s.namespace for s in shown if s.access in MIRROR_ACCESS)
    )
    copies = [overlap.copy_set(s, homes.get(s.namespace, "")) for s in shown]
    with _mirror_reads(shown):
        counts = iter(
            await bounded_gather(
                _AT_ONCE, [documents.held_items(org, c) for c in copies if c is not None]
            )
        )
    out = [
        ConsolidateOpened(
            namespace=s.namespace, name=s.name, items=next(counts) if c is not None else 0
        )
        for s, c in zip(shown, copies, strict=True)
    ]
    return out, len(found) > CONSOLIDATE_OPENS_MAX


async def _blocked(plan: _Plan) -> None:
    """409 consolidation_blocked, naming the measure, while the survivor is not ready to
    take the tenant's copies: its items stored more than COPIES_PER_ITEM_MAX times per
    item across the tenant's other registrations kept without a reason, counted side by
    side, or a permission clock more than LAG_MISSED_S past its bound."""
    survivor, own = plan.survivor, plan.copies
    leaving = {r.src.source_id for r in plan.retiring}
    if held := await documents.held_items(survivor.org, own):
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
        theirs = [overlap.copy_set(r, homes.get(r.namespace, "")) for r in others]
        with _mirror_reads(others):
            shared = await bounded_gather(
                _AT_ONCE,
                [documents.shared_items(survivor.org, own, c) for c in theirs if c is not None],
            )
        ratio = (held + sum(shared)) / held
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
    """One retiring registration's outcome, each step recorded first; whether it is in
    place."""
    src, view, copies = retiring.src, retiring.view, retiring.copies
    if view.done or copies is None:
        return True
    if view.outcome == "keep":
        await _journal(plan, src, "keep", {"reason_set": True})
        await _update(input, src, {"duplicate_reason": input.keep_reason})
        return True
    if view.outcome == "extend":
        added = _extension(plan.survivor, src)
        await _journal(plan, src, "extend", {"items": len(added)})
        if added:
            await _update(input, plan.survivor, {"add_items": added})
        return False
    await _journal(plan, src, "repoint", {"shared": view.shared})
    await _repoint(plan.survivor, plan.copies, src, copies)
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


async def _update(
    input: KnowledgeSourceConsolidateInput, src: KnowledgeSource, change: dict[str, Any]
) -> None:
    """`change` stored on `src` through knowledge.source.update, its one write path."""
    await sources.handle_knowledge_source_update(
        KnowledgeSourceUpdateInput.model_validate(
            {"org": input.org, "namespace": src.namespace, "name": src.name, **change}
        )
    )


def _extension(survivor: KnowledgeSource, src: KnowledgeSource) -> list[dict[str, object]]:
    held = {domain.item_key(i) for i in survivor.items}
    return [i for i in src.items if domain.item_key(i) not in held]


async def _repoint(
    survivor: KnowledgeSource,
    own: documents.CopySet,
    src: KnowledgeSource,
    copies: documents.CopySet,
) -> None:
    """Map each item both hold to the survivor's copy, a page at a time: the decisions
    citing a collection-wide retiring copy gain an edge at the survivor's (a copy in a
    mirror is never mined, so no decision cites one), and per-item label entries name the
    survivor's copy where both copies are per item (a label entry names only a per-item
    copy)."""
    edges = src.access not in MIRROR_ACCESS
    if not edges and survivor.access not in MIRROR_ACCESS:
        return
    after = ""
    while page := await documents.item_addresses(
        src.org, copies, own, shared=True, after=after, limit=_PAGE
    ):
        if edges:
            await decision_lineage.repoint_edges(
                src.org,
                {
                    (copies.namespace, a + copies.suffix): (own.namespace, a + own.suffix)
                    for a in page
                },
                source_name=survivor.name,
                pass_id=f"consolidation:{src.source_id}",
            )
        else:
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
    """The evidence record of one step, written before it runs, with an id every attempt
    at the same confirm shares."""
    await governance_journal.record(
        governance_journal.evidence_change(
            JOURNAL_KIND,
            f"{plan.preview_sha256}:{src.source_id}:{step}",
            body={
                "survivor": plan.survivor.source_id,
                "retiring": src.source_id,
                "step": step,
                **extra,
            },
            actor=writer_actor(),
            filed_on="namespace",
            org=src.org,
            namespace=src.namespace,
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
        losing_reach=plan.reach.losing,
        losing_reach_truncated=plan.reach.truncated,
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
    "JOURNAL_KIND",
    "LAG_MISSED_S",
    "consolidate_audit_namespace",
    "consolidate_audit_subject",
    "handle_knowledge_source_consolidate",
]
