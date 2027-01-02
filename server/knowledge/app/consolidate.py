"""Consolidating registrations of one upstream tenant into one (`knowledge.source.consolidate`,
docs/architecture/document-sources.md, "Consolidating duplicate registrations").

An org admin who administers every collection named picks the registration that stays
(the survivor) and those that retire, all active registrations of one tenant that
Duplicates lists (`source_covering.duplicable`). The dry run answers, under one
`preview_sha256`:

- the people who read a copy the confirm retires through grants on its collection and the
  collections above it and would not read the survivor (`collection_readers`), each named
  only where the caller may list a grant that admits them (on the retiring collection, or
  on a collection above it where the caller holds viewer, as `grants.list` needs), and how
  many lose reach, named or not; `everyone` while the org's people read such a copy and
  not the survivor, and `public` while a public grant opens one and not the survivor. A
  registration kept or extended stays, and so do its readers. For them the grants it
  offers: each subject granted read where the caller may list it that admits someone
  losing reach, offered on the survivor's own collection, never a child, with the other
  sources every reader of their namespace reads that the grant opens, in the collections
  the caller reads, their item counts, and the acknowledgement renewal grants.create takes
  with it (`collection_wide_ack.renew_for_grant`). The grants are confirmed apart, through
  grants.create; a dry run after them lists no one;
- for each retiring registration, the items it and the survivor hold, the items only it
  holds (each named only where its list admits the caller: a per-item copy through the
  item check, a collection-wide one to its collection's admin where a read serves it),
  the labelled and kept rows carrying a per-item copy of one of those, which a retirement
  leaves served to nobody, and the decisions mined from its copies.

The lineage grants are read once per plan, and the hash covers the registrations with
the outcome of each, the options and those grants, never a count: a registration whose
outcome changed since the dry run, as an extended one retires once the survivor holds its
items, asks for a new dry run, which lists its readers. Reads of a registration's copies
held in a mirror run on a request marked as reading one, as private work; the writes run
outside it. A confirm is a person's act over HTTP (`document_rules.require_person`), and
one without a hash is refused before any read. Under one cluster lease per tenant it
reads the registrations, the survivor's readiness and, where it is answered them, each
retiring registration's counts again, never who loses reach, checks the hash, and only
then reads the rest of what the dry run shows. It records each step before it runs it as
a `source_consolidation` evidence record, with a record id the same for every attempt. A
confirm sent again after a failure repeats no step, since each is idempotent: an edge or a
label already re-pointed is left as it is, an extension in place adds nothing, and a registration
already retired, by it or by another confirm it waited on, is skipped. It keeps each
retiring registration with `keep_reason` as its duplicate reason, or extends the
survivor's item list with the entries of its list the survivor's lacks and leaves it until
the survivor's next listing holds its items (`extend`), or retires it. Retiring maps each
item both hold to the survivor's copy, page by page: the decisions citing a
collection-wide retiring copy gain an edge at the survivor's copy whose pass names the
consolidation (`decision_lineage.repoint_edges`; a copy in a mirror is never mined, so no
decision cites one), and per-item label entries name the survivor's copy where both are
per item (`labels.repoint_items`), until no live row carries a retiring copy the re-point
moves (`labels.repoint_left`). Then the registration is removed with its copies
(`sources.handle_knowledge_source_remove`), which records its own removal and whose
cascade keeps each decision citing a live copy elsewhere and applies the derived-record
rule to the rest. A label entry naming an item only the retiring copy holds is then served
to nobody and listed `label_item_gone`; the dry run counts those rows.

The counts, and what they decide, go to a caller served every copy they count (`_served`):
those of the survivor, of each retiring registration and of the tenant's other
registrations kept without a reason. A copy read per item lives in a mirror, where each
item's list decides who reads it, so no label state vouches that a caller reads them all:
while one of those registrations is read per item, the counts go only to a request that
reads every copy, one with no principal and not narrowed to an audience
(`reads_every_copy`), as every count of a mirror's copies does. A collection-wide copy
lives in its home namespace, never in a derived shadow, so the rest is decided from the
caller's removal entries alone. Both are decided before any count is read. Any other
caller's dry run reads no copy: each count is null, no item is named, an outcome an option
leaves to the counts is null, the survivor's readiness counts no copy, and no hash is
answered but as the next paragraph says (`counts_withheld`, with `read_per_item` where a
registration is read per item); where the caller's labels may hide a copy, its confirm is
refused 422 `labels_leave_rows_out` before any count is read. Where the removals cannot be
judged, every signed-in caller's dry run is answered so, noted `label_scope_unread` where
they went unread and `label_removals_past_bound` past `label_removals_max`, and its
confirm is refused 503 `label_state_unavailable`, retryable. Both refusals need the
caller's label state, which is read only while no registration counted is read per item:
the per-item decision comes first, and the next paragraph alone decides that confirm. So
the labelled rows a per-item retirement leaves served to nobody are counted only for a
request that reads every copy, and an offered grant counts a source's items only where the
caller is served every copy of its namespace.

Where a registration is read per item, a request that sends neither `extend` nor
`keep_reason` retires every registration named whatever the counts hold, so its dry run
answers the hash, which covers no count, and its confirm runs without reading one
(`_uncounted_refusal`): the survivor's readiness counts no copy, as a removal by hand
checks none, and the re-point acts on every copy, as a retirement always did: it is the
registrations' admin's request, and the answer says nothing of them. The caller's label
state is not read, so a caller whose labels may hide a collection-wide copy, or whose
label state cannot be read, confirms it too, as it may remove the duplicate by hand; no
count is answered to it. The confirm refuses 422 `per_item_into_collection_wide` for a
registration read per item retiring into a collection-wide survivor, whose labelled rows
only a count finds (`_require_repointable`), whatever options it sends, and otherwise 422
`read_per_item` for a request that sends an option, whose outcome the counts decide; the
dry run of either answers no hash.

The op refuses 409 `consolidation_blocked`, before it reads any retiring registration's
copies, while the survivor is not ready to take the tenant's copies (`_blocked`): its
items are stored more than COPIES_PER_ITEM_MAX times per item across the tenant's other
registrations kept without a reason, or its permission clock is more than LAG_MISSED_S
past its bound or not known; 409 `copies_unresolved` while a registration read per item
has no single live mirror to find its copies in; 409 `labels_not_repointable` while a
labelled or kept row carries a per-item copy of an item a collection-wide survivor holds,
since a label entry names only a per-item copy; and 422 `not_extendable` for `extend`
where the survivor reads no item list or already lists every entry of the retiring one's.
In a confirm, a list that already names them all is the extension in place, as an earlier
attempt at the same confirm leaves it. Nothing new is stored about people.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, Literal

from server.auth import authz, sharing
from server.auth.context import current_auth, reads_every_copy
from server.auth.fail_closed import keeping_unverified, private_answer
from server.core import governance_journal, leases, request_work
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.listed_names import quoted_name
from server.core.principals import EVERYONE, ORG_WIDE, PUBLIC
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
    copy_freshness,
    document_rules,
    item_check,
    mirrors,
    overlap,
    served_counts,
    source_covering,
    sources,
)
from server.knowledge.domain import modes
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_passes import counts_shown
from server.knowledge.domain.sources import MIRROR_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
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
# What a confirm sent without its dry run's hash is told.
_PREVIEW_NEEDED: Final = (
    "a consolidation needs the preview_sha256 of its dry run "
    "(knowledge.source.consolidate with dry_run=true)"
)
# not a setting: the most times a survivor's items may be stored across the tenant's
# registrations kept without a reason, a rule the op's reference states
COPIES_PER_ITEM_MAX: Final = 1.05
# What a confirm that sends extend or keep_reason over copies read per item, by a request
# that may not read every copy, is told.
_READ_PER_ITEM: Final = (
    "a consolidation that counts copies read per item takes extend or keep_reason only from "
    "a request with no principal and not narrowed to an audience: each item's list decides "
    "who reads such a copy, so no caller is vouched to read every copy the outcome turns on, "
    "the survivor's, each retiring registration's and those of the tenant's other "
    "registrations kept without a reason. A confirm with neither extend nor keep_reason, "
    "sent with the hash of a dry run with neither, retires every registration named without "
    "counting them. Or finish it by hand: grant the readers who lose reach first; to a "
    "survivor that reads an item list, add the entries of the duplicate's item list it lacks "
    "(knowledge.source.update with add_items); once the survivor's next listing holds them, "
    "remove the duplicate with its documents (knowledge.source.remove). Or record why it "
    "stays (knowledge.source.update with duplicate_reason)"
)
# What a confirm that reads no count is told for a registration read per item retiring
# into a survivor read collection-wide.
_PER_ITEM_INTO_COLLECTION_WIDE: Final = (
    "a registration read per item retires into a survivor read collection-wide only for a "
    "request with no principal and not narrowed to an audience: a label entry names only a "
    "per-item copy, since one naming the survivor's copy would widen who reads the row to "
    "every reader of its namespace, so the consolidation refuses while a labelled row "
    "carries the duplicate's copy of an item the survivor holds, and whether one does turns "
    "on copies each item's list decides. Pick a survivor read per item, or finish it by "
    "hand: grant the readers who lose reach first, then remove the duplicate with its "
    "documents (knowledge.source.remove), or record why it stays (knowledge.source.update "
    "with duplicate_reason)"
)
# What a confirm by a caller whose labels may hide a copy it counts is told.
_LABELS_LEAVE_ROWS_OUT: Final = (
    "a consolidation is confirmed only by a caller whose labels leave out no copy of a "
    "namespace it counts: the survivor's, each retiring registration's and those of the "
    "tenant's other registrations kept without a reason. Yours may hide one; an org admin "
    "who holds every lapsed removal entry there confirms it"
)
# not a setting: how far past its bound a survivor's permission clock may run, a rule the
# op's reference states too
LAG_MISSED_S: Final = 7 * 86_400
# not a setting: the copies one page of the confirm's map reads
_PAGE: Final = 1000
# not a setting: the first page of a retiring registration's copies `_shown` reads, split
# by whether the survivor holds each item: it names those only it holds, counts their
# labelled rows, and checks the labelled rows of the shared ones (`_require_repointable`)
_DRY_RUN_PAGE: Final = 2000
# not a setting: the labelled rows one retiring copy's count reads
_LABELLED_ROWS_MAX: Final = 1000
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_AT_ONCE: Final = 8
# not a setting: the lease one tenant's consolidation holds is renewed while it runs, so
# its TTL bounds only how long a dead holder keeps it
_LEASE_TTL_S: Final = 60.0
# not a setting: how long a confirm waits for another's lease before a retryable refusal
_LEASE_WAIT_S: Final = 5.0

Outcome = Literal["retire", "extend", "keep"]


@dataclass(frozen=True)
class _Retiring:
    src: KnowledgeSource
    copies: documents.CopySet | None  # None once it is retired
    view: ConsolidateRetiring
    # The entries of its item list the survivor's lacks: what `extend` adds.
    added: list[dict[str, object]]
    # Retired with per-item copies of items a collection-wide survivor holds, which no
    # label entry can name there (`_require_repointable`).
    stranded: bool = False


@dataclass(frozen=True)
class _Served:
    """Whether the caller is answered the counts over the copies the consolidation counts
    and what they decide (`counts`), decided before any count is read (`_served`); whether
    they were withheld because a registration counted is read per item (`per_item`,
    answered as `read_per_item`); and the tenant's other registrations, whose copies the
    survivor's readiness counts (`others`)."""

    counts: bool
    per_item: bool
    others: list[KnowledgeSource]


@dataclass(frozen=True)
class _Reach:
    """Who loses reach, named where the caller may list a grant that admits them, sorted,
    at most CONSOLIDATE_NAMED_MAX (`losing`); whether more do (`truncated`); how many
    people do, named or not (`count`); and for each subject the caller may list granted
    read on a retiring copy's lineage that the survivor's namespace takes a grant of and
    that keeps someone reading, how many of the people named it keeps (`keeps`)."""

    losing: list[str]
    truncated: bool
    count: int
    keeps: dict[str, int]


_NO_ONE: Final = _Reach([], False, 0, {})


@dataclass(frozen=True)
class _Plan:
    """The parties and what the confirm reads again: the survivor's copies, each retiring
    registration's, the lineage of each namespace named and the live grants on them, and
    the hash over them."""

    survivor: KnowledgeSource
    copies: documents.CopySet
    retiring: list[_Retiring]
    lines: dict[str, list[str]]
    granted: list[collection_readers.Grant]
    preview_sha256: str
    served: _Served

    @property
    def leaving(self) -> list[KnowledgeSource]:
        """The retiring registrations the confirm removes, or may where their outcome is
        withheld: one it keeps or extends stays active, and its readers keep reading it."""
        return [r.src for r in self.retiring if r.view.outcome in ("retire", None)]


async def handle_knowledge_source_consolidate(
    input: KnowledgeSourceConsolidateInput,
) -> KnowledgeSourceConsolidateOutput:
    """A dry run of the consolidation, or its confirm with the dry run's hash."""
    if input.extend and input.keep_reason:
        raise ValidationError("send extend or keep_reason, not both", field="keep_reason")
    if not input.dry_run:
        return await _confirm(input)
    await served_counts.held_back(input.org)
    await _require_admin(input)
    survivor, retiring = await _parties(input, confirming=False)
    served = await _served(input, survivor, retiring)
    with _mirror_reads([survivor, *retiring]):
        plan = await _plan(input, survivor, retiring, served)
        await _detail(input, plan)
        reach = await _reach(plan)
        offers = await _offers(plan, reach.keeps)
    return _answer(input, plan, reach, offers)


async def _confirm(input: KnowledgeSourceConsolidateInput) -> KnowledgeSourceConsolidateOutput:
    """The confirm, under the tenant's lease: the registrations are read inside it, so one
    that waited on another confirm finds what that one retired as retired."""
    document_rules.require_person("consolidation")
    await _require_admin(input)
    if not input.preview_sha256:  # refused before any read of the registrations
        raise PreconditionFailedError(_PREVIEW_NEEDED, reason="preview_required")
    await served_counts.held_back(input.org)
    tenant = (await _registration(input.org, input.survivor, active=True)).tenant_key
    async with contextlib.AsyncExitStack() as held:
        try:
            await held.enter_async_context(
                leases.cluster_lease(
                    f"consolidate:{_lease_key(input.org, tenant)}",
                    ttl_s=_LEASE_TTL_S,
                    wait_s=_LEASE_WAIT_S,
                )
            )
        except leases.LeaseBusy:
            raise OverloadedError(
                "another consolidation of this upstream is running; retry once it ends"
            ) from None
        survivor, retiring = await _parties(input, confirming=True)
        served = await _served(input, survivor, retiring)
        if (
            served.per_item
            and (refused := _uncounted_refusal(input, survivor, retiring)) is not None
        ):
            raise refused  # before any count is read
        if not served.counts and not served.per_item:
            raise ValidationError(_LABELS_LEAVE_ROWS_OUT, reason="labels_leave_rows_out")
        with _mirror_reads([survivor, *retiring]):
            plan = await _plan(input, survivor, retiring, served)
            widening.require_preview(
                input.preview_sha256, plan.preview_sha256, needs=_PREVIEW_NEEDED
            )
            await _detail(input, plan)
        done = [await _run(input, plan, r) for r in plan.retiring]
    note_budget_shape("confirm")  # after the removals, which note their own
    out = _answer(input, plan, _NO_ONE, [])
    for view, finished in zip(out.retiring, done, strict=True):
        view.done = finished
    return out


def _lease_key(org: str, tenant: str) -> str:
    return hashlib.sha256(f"{org}\x1f{tenant}".encode()).hexdigest()[:32]


def _mirror_reads(held: Iterable[KnowledgeSource]) -> contextlib.AbstractContextManager[None]:
    """The scope a read of `held`'s copies runs in: for any whose copies live in a mirror,
    private work on a request marked as reading one (503 where it cannot be marked, which
    no op call meets), whose checks that could not verify still mark the answer the
    server's, such as the label condition that names a retiring copy's items
    (`fail_closed.private_answer`). Only reads run in it, so a write keeps its traces; the
    marked request keeps its logs and metrics private (`diagnostics.public_diagnostics`)."""
    if not any(s.access in MIRROR_ACCESS for s in held):
        return contextlib.nullcontext()
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the registrations' copies cannot be read here")
    return private_answer()


async def _require_admin(input: KnowledgeSourceConsolidateInput) -> None:
    """An org admin's own authority in the org, who administers each namespace named; a
    namespace the caller does not administer answers as a missing source."""
    auth = current_auth()
    if auth is not None and not authz.org_reach(auth, input.org):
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
    retiring registration already retired, by an earlier attempt or by another confirm it
    waited on, which its hash still names by id."""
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


async def _served(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: list[KnowledgeSource],
) -> _Served:
    """What the caller is answered, from the registrations and its label state alone, before
    any count is read. The counts and what they decide go to a caller served every copy of
    the survivor, of each retiring registration and of the tenant's other registrations kept
    without a reason, whose copies the survivor's readiness counts (`_blocked`). A copy read
    per item lives in a mirror, where each item's list decides its reader, which no label
    state vouches for: with one of those registrations read per item, only a request that
    reads every copy (`reads_every_copy`: no principal, not narrowed to an audience) is
    answered the counts, and another's label state is not read for them. Otherwise the
    counts go to a caller served every copy of each of their namespaces
    (`served_counts.copies_served`, which judges the namespace's removals alone). A
    confirm, which runs only for such a caller, refuses 503 a label state whose removals
    cannot be judged, unread or past `label_removals_max` (`refuse_unread`); a dry run
    withholds the counts and notes why. A request that reads every copy has no reader to
    hide one from and is answered them all, the labelled rows a per-item retirement leaves
    served to nobody among them, which sit in any namespace's shadow under labels each
    item's list decides."""
    named = {survivor.source_id, *(s.source_id for s in retiring)}
    others = [
        r
        for r in await source_covering.tenant_registrations(input.org, survivor.tenant_key)
        if r.source_id not in named and not r.duplicate_reason
    ]
    registrations = [survivor, *retiring, *others]
    if not reads_every_copy() and any(s.access in MIRROR_ACCESS for s in registrations):
        return _Served(counts=False, per_item=True, others=others)
    counted = {s.namespace for s in registrations}
    kept = await served_counts.copies_served(
        input.org, counted, op=OP, refuse_unread=not input.dry_run
    )
    return _Served(counts=kept >= counted, per_item=False, others=others)


def _uncounted_refusal(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: Sequence[KnowledgeSource],
) -> ValidationError | None:
    """Why a confirm whose counts are withheld because a registration is read per item may
    not run without them; None where it may. Decided from the registrations' access and the
    options alone, so it reads no copy and no count. A registration read per item retiring
    into a collection-wide survivor is refused first, whatever the options: a label entry
    names only a per-item copy, and only a count of the labelled rows carrying its copies
    finds whether the retirement would serve one to nobody (`_require_repointable`). With
    neither `extend` nor `keep_reason` every other registration named retires whatever the
    counts hold (`_outcome`), so the hash covers no count and the confirm needs none; an
    option leaves the outcome to the counts."""
    if survivor.access not in MIRROR_ACCESS and any(s.access in MIRROR_ACCESS for s in retiring):
        return ValidationError(
            _PER_ITEM_INTO_COLLECTION_WIDE, reason="per_item_into_collection_wide"
        )
    if input.extend or input.keep_reason:
        return ValidationError(_READ_PER_ITEM, reason="read_per_item")
    return None


async def _plan(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: list[KnowledgeSource],
    served: _Served,
) -> _Plan:
    org = input.org
    homes = await mirrors.single_live_mirrors(
        org, (s.namespace for s in [survivor, *retiring] if s.access in MIRROR_ACCESS)
    )
    own = _copies(survivor, homes)
    held = [_copies(s, homes) if s.active else None for s in retiring]
    await _blocked(survivor, own, served)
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
            _retiring(input, survivor, own, src, copies, counted=served.counts)
            for src, copies in zip(retiring, held, strict=True)
        ],
    )
    return _Plan(
        survivor=survivor,
        copies=own,
        retiring=views,
        lines=lines,
        granted=granted,
        preview_sha256=_hash(input, survivor, views, granted),
        served=served,
    )


def _copies(src: KnowledgeSource, homes: Mapping[str, str]) -> documents.CopySet:
    """Where `src`'s live copies are; 409 copies_unresolved for a source read per item
    whose namespace has no single live mirror, where none of its copies can be found."""
    found = overlap.copy_set(src, homes.get(src.namespace, ""))
    if found is None:
        raise PreconditionFailedError(
            f"the copies of source {src.name!r} cannot be found: namespace "
            f"{quoted_name(src.namespace)} has no single live mirror. Try again once it has one",
            reason="copies_unresolved",
        )
    return found


def _hash(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    retiring: Sequence[_Retiring],
    granted: Sequence[collection_readers.Grant],
) -> str:
    """The registrations by id with each one's outcome, the options, and the live grants on
    each lineage named: a grant confirmed after the dry run, or an outcome changed since,
    changes who loses reach, so either asks for a new one. A registration retired by an
    earlier attempt keeps the outcome `retire` its dry run showed."""
    return widening.decision_hash(
        {
            "op": OP,
            "org": input.org,
            "survivor": survivor.source_id,
            "retiring": {r.src.source_id: r.view.outcome for r in retiring},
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
    *,
    counted: bool,
) -> _Retiring:
    """What `src` holds against the survivor and what the confirm does with it. For a
    caller not answered the counts (`counted`), no copy is read: each count is withheld,
    and so is the outcome where an option sent leaves it to `only_here`."""
    org = input.org
    view = ConsolidateRetiring.model_validate({"namespace": src.namespace, "name": src.name})
    added = _extension(survivor, src)
    view.extendable = bool(added)
    if copies is None:  # retired by an earlier attempt, as `retire`
        view.done = True
        return _Retiring(src, None, view, added)
    if not counted:
        view.items = view.shared = view.only_here = view.labelled_rows = None
        view.only_here_named_truncated = view.labelled_rows_truncated = None
        view.outcome = None if input.extend or input.keep_reason else "retire"
        return _Retiring(src, copies, view, added)
    items = await documents.held_items(org, copies)
    shared = await documents.shared_items(org, copies, own)
    view.items, view.shared, view.only_here = items, shared, max(0, items - shared)
    view.outcome = _outcome(input, survivor, src, view)
    stranded = (
        view.outcome == "retire"
        and shared > 0
        and src.access in MIRROR_ACCESS
        and survivor.access not in MIRROR_ACCESS
    )
    return _Retiring(src, copies, view, added, stranded)


async def _detail(input: KnowledgeSourceConsolidateInput, plan: _Plan) -> None:
    """What each retiring registration still active shows beyond its counts, read side by
    side, in a confirm only once its hash matches: the items only it holds (`_name`) and
    their labelled rows (`_labelled`) among its first copies, and the decisions mined from
    its copies; and for one `stranded`, the labelled rows no label entry can carry over,
    which refuse (`_require_repointable`)."""
    await bounded_gather(_AT_ONCE, [_shown(input, plan, r) for r in plan.retiring])


async def _shown(input: KnowledgeSourceConsolidateInput, plan: _Plan, r: _Retiring) -> None:
    org, src, copies, view = input.org, r.src, r.copies, r.view
    if copies is None:  # retired by an earlier attempt: nothing of it is left to show
        return
    first = documents.AddressPage([], [], "")
    only_here = view.only_here or 0  # withheld from a caller not answered the counts
    if only_here or r.stranded:
        first = await documents.item_addresses(
            org, copies, plan.copies, after="", limit=_DRY_RUN_PAGE
        )
    if only_here:
        await _name(org, src, copies, first.only, view)
        if src.access in MIRROR_ACCESS:  # counted only for a request that reads every copy
            await _labelled(org, copies, first.only, view)
    # Edges cite the source's documents in its namespace: a mirror's are never mined.
    tally = await decision_lineage.source_decisions(org, src.namespace, src.name)
    view.decisions, view.decisions_kept = tally.unfrozen + tally.frozen, tally.frozen
    if r.stranded:
        await _require_repointable(org, src, plan.copies, copies, first, every=not input.dry_run)


def _outcome(
    input: KnowledgeSourceConsolidateInput,
    survivor: KnowledgeSource,
    src: KnowledgeSource,
    view: ConsolidateRetiring,
) -> Outcome:
    """What the confirm does with `src`; 422 not_extendable for `extend` where it holds
    items the survivor does not and its item list has no entry the survivor's lacks. In a
    confirm, a survivor's list that names every entry of `src`'s is the extension in place,
    as an earlier attempt at the same confirm leaves it: its step adds nothing (`_run`)."""
    if not view.only_here:
        return "retire"
    if input.keep_reason:
        return "keep"
    if not input.extend:
        return "retire"
    extended = not input.dry_run and bool(survivor.items) and bool(src.items)
    if not (view.extendable or extended):
        raise BadConfigError(
            f"source {src.name!r} holds items the survivor does not, and extend adds none of "
            "them: the survivor reads no item list, or its list already names every entry of "
            "this one's, which leaves those items to the survivor's selection and its next "
            "listing. Retire it with them, or keep it with keep_reason",
            reason="not_extendable",
        )
    return "extend"


def _extension(survivor: KnowledgeSource, src: KnowledgeSource) -> list[dict[str, object]]:
    """The entries of `src`'s item list the survivor's lacks; none where the survivor reads
    no item list, which has nothing to add them to."""
    if not survivor.items:
        return []
    held = {domain.item_key(i) for i in survivor.items}
    return [i for i in src.items if domain.item_key(i) not in held]


async def _name(
    org: str,
    src: KnowledgeSource,
    copies: documents.CopySet,
    only_here: list[str],
    view: ConsolidateRetiring,
) -> None:
    """The items only `src` holds of `only_here`, named where the caller may read each: a
    per-item copy only where its list admits the caller; a collection-wide copy to its
    collection's admin, which the caller is, less those a read leaves out, as
    knowledge.source.inspect names none: a source withheld past its deletion bound
    (`copy_freshness.served`) and a row the caller's label condition hides
    (`documents.label_hidden`). `only_here` still counts them."""
    if src.access not in MIRROR_ACCESS:
        stored = [a + copies.suffix for a in only_here[: CONSOLIDATE_NAMED_MAX * 2]]
        served = await copy_freshness.served(org, copies.namespace, stored)
        hidden = await documents.label_hidden(org, copies.namespace, served)
        named = [uri.removesuffix(copies.suffix) for uri in served if uri not in hidden]
    else:
        asked = [
            ItemRef(copies.namespace, a + copies.suffix)
            for a in only_here[: CONSOLIDATE_NAMED_MAX * 2]
        ]
        checked = await item_check.check(org, asked)
        admitted = checked.admitted if checked is not None else frozenset()
        named = [r.source_uri.removesuffix(copies.suffix) for r in asked if r in admitted]
    view.only_here_named = named[:CONSOLIDATE_NAMED_MAX]
    view.only_here_named_truncated = (view.only_here or 0) > len(view.only_here_named)


async def _labelled(
    org: str, copies: documents.CopySet, only_here: list[str], view: ConsolidateRetiring
) -> None:
    """The labelled and kept rows carrying a per-item copy of `copies` of an item only it
    holds, of `only_here` (those its first page read): a retirement leaves them served to
    nobody."""
    refs = [ItemRef(copies.namespace, a + copies.suffix) for a in only_here]
    view.labelled_rows, more = await labels.rows_carrying_items(org, refs, _LABELLED_ROWS_MAX)
    view.labelled_rows_truncated = more or (view.only_here or 0) > len(only_here)


async def _require_repointable(
    org: str,
    src: KnowledgeSource,
    own: documents.CopySet,
    copies: documents.CopySet,
    page: documents.AddressPage,
    *,
    every: bool,
) -> None:
    """409 labels_not_repointable while a labelled or kept row carries a per-item copy of
    `src` of an item the survivor, read collection-wide, holds too: a label entry names
    only a per-item copy, so a retirement would serve the row to nobody, where the readers
    of its namespace who read the survivor's should keep it. A dry run reads `page`, the
    first; a confirm reads every page."""
    while True:
        refs = [ItemRef(copies.namespace, a + copies.suffix) for a in page.shared]
        if (await labels.rows_carrying_items(org, refs, 1))[0]:  # whether any row does
            raise PreconditionFailedError(
                "labelled or kept rows carry per-item copies of source "
                f"{src.name!r} of items the survivor holds collection-wide, and a label "
                "entry names only a per-item copy: retiring it would serve them to nobody. "
                "Pick a survivor read per item, or consolidate once those rows are gone",
                reason="labels_not_repointable",
            )
        if not (every and page.after):
            return
        page = await documents.item_addresses(org, copies, own, after=page.after, limit=_PAGE)


async def _reach(plan: _Plan) -> _Reach:
    """The people who read a copy the confirm retires (`_Plan.leaving`) through grants and
    would not read the survivor, with `everyone` while the org's people read such a copy
    and not the survivor, and `public` while a public grant opens one and not the
    survivor. A grant the caller may not list (on a collection above a retiring one where
    it holds no viewer) names no one: the people only such a grant admits are counted, and
    the subjects it names are not offered. A group's grant or everyone's is offered only on
    a collection, which alone takes them."""
    survivor, org = plan.survivor, plan.survivor.org
    retiring = plan.leaving
    if not retiring:
        return _NO_ONE
    found = await collection_readers.readers_in(
        org,
        sorted({survivor.namespace, *(s.namespace for s in retiring)}),
        grants_read=plan.granted,
    )
    kept = found[survivor.namespace]
    losing: set[str] = set()
    everyone = public = False
    org_people = 0  # with everyone losing reach, the org's people as its readers count them
    for src in retiring:
        readers = found[src.namespace]
        public = public or (readers.public and not kept.public)
        if not kept.org_wide:
            losing |= readers.people - kept.people
            if readers.org_wide:
                everyone, org_people = True, max(org_people, readers.count)
    if not losing and not everyone:
        return _Reach([PUBLIC], False, 0, {}) if public else _NO_ONE
    count = max(len(losing), org_people - len(kept.people)) if everyone else len(losing)
    above = {place for src in retiring for place in plan.lines[src.namespace][1:]}
    listed = {s.namespace for s in retiring} | await collection_readers.listed_to_caller(org, above)
    viewer = grant_rank("viewer")
    subjects = {
        subject.strip().lower()
        for src in retiring
        for subject, rank in sharing.reach_map(
            src.namespace,
            [g for g in plan.granted if g[0] in plan.lines[src.namespace] and g[0] in listed],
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
    standing_for = {EVERYONE} if everyone_shown else set()  # the subjects for many people
    if public:
        standing_for.add(PUBLIC)
    named = sorted(shown | standing_for)
    hidden = bool(losing - shown) or (everyone and not everyone_shown)
    return _Reach(
        named[:CONSOLIDATE_NAMED_MAX],
        len(named) > CONSOLIDATE_NAMED_MAX or hidden,
        count,
        keeps,
    )


async def _offers(plan: _Plan, keeps: Mapping[str, int]) -> list[ConsolidateGrantOffer]:
    """For each subject of `keeps`, a viewer grant of it on the survivor's namespace, never
    a child, with the sources it opens and its renewal dry run, read side by side."""
    subjects = sorted(keeps)[:CONSOLIDATE_OFFERS_MAX]
    if not subjects:
        return []
    survivor = plan.survivor
    opens, truncated = await _opened(survivor, {s.source_id for s in plan.leaving})
    renewals = await bounded_gather(
        _AT_ONCE,
        [
            collection_wide_ack.renew_for_grant(
                survivor.org,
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


async def _opened(
    survivor: KnowledgeSource, leaving: set[str]
) -> tuple[list[ConsolidateOpened], bool]:
    """The other active sources a grant on the survivor's namespace opens to each reader it
    adds: those every reader of their namespace reads (`counts_shown`), at it and in the
    collections under it that the caller reads (`authz.readable_among`), each with the items
    it holds where the caller is served every copy of its namespace, each judged apart
    (`served_counts.copies_served_apart`), at most CONSOLIDATE_OPENS_MAX, counted side by
    side: never the survivor, nor a registration the consolidation retires or may retire
    (`leaving`). A source read per item or by its owner alone is none: a grant opens of its
    copies only those an item's list admits, and their count is a figure no caller is shown."""
    org = survivor.org
    under = await collection_readers.below(org, survivor.namespace)
    skipped = {survivor.source_id, *leaving}
    found = [
        s
        for s in await store.active_sources_in(org, under)
        if s.source_id not in skipped and counts_shown(s)
    ]
    with keeping_unverified():
        readable = set(
            await authz.readable_among(
                org, [s.namespace for s in found], unverified="source_opens_unverified"
            )
        )
    found = [s for s in found if s.namespace in readable]
    found.sort(key=lambda s: (s.namespace, s.name))
    shown = found[:CONSOLIDATE_OPENS_MAX]
    kept = await served_counts.copies_served_apart(org, (s.namespace for s in shown), op=OP)
    counts = await bounded_gather(_AT_ONCE, [_held_if(org, s, s.namespace in kept) for s in shown])
    out = [
        ConsolidateOpened(namespace=s.namespace, name=s.name, items=items)
        for s, items in zip(shown, counts, strict=True)
    ]
    return out, len(found) > CONSOLIDATE_OPENS_MAX


async def _held_if(org: str, src: KnowledgeSource, counted: bool) -> int | None:
    """The items `src` holds a live copy of, in its namespace: a source every reader reads
    names no mirror. None where not `counted`, which reads nothing."""
    return await documents.held_items(org, _copies(src, {})) if counted else None


async def _blocked(survivor: KnowledgeSource, own: documents.CopySet, served: _Served) -> None:
    """409 consolidation_blocked, naming the measure, while the survivor, whose copies are
    `own`, is not ready to take the tenant's copies: its items stored more than
    COPIES_PER_ITEM_MAX times per item across the tenant's other registrations kept without
    a reason (`served.others`), every one counted, _AT_ONCE side by side until the count
    passes the bound, and one whose copies cannot be found refusing as copies it cannot
    count; or a permission clock more than LAG_MISSED_S past its bound, or not known
    (`_permission_lag`). The copies are counted only for a caller answered the counts
    (`served.counts`); a confirm that runs without them (`_uncounted_refusal`) counts none, as a
    removal by hand checks none. A person's connected copy is not counted:
    a connected source stores no item a central copy already gives its owner
    (`source_covering`)."""
    if served.counts and (held := await documents.held_items(survivor.org, own)):
        others = served.others
        homes = await mirrors.single_live_mirrors(
            survivor.org, (r.namespace for r in others if r.access in MIRROR_ACCESS)
        )
        found = [overlap.copy_set(r, homes.get(r.namespace, "")) for r in others]
        theirs = [c for c in found if c is not None]
        if len(theirs) < len(found):
            raise PreconditionFailedError(
                f"the copies per item of source {survivor.name!r} cannot be counted: another "
                "registration of its upstream kept without a reason is read per item in a "
                "namespace with no single live mirror. Try again once it has one",
                reason="consolidation_blocked",
                measure="copies_per_item",
            )
        stored = held
        with _mirror_reads(others):
            for part in itertools.batched(theirs, _AT_ONCE):
                shared = await bounded_gather(
                    _AT_ONCE, [documents.shared_items(survivor.org, own, c) for c in part]
                )
                stored += sum(shared)
                if stored / held > COPIES_PER_ITEM_MAX:
                    raise PreconditionFailedError(
                        f"source {survivor.name!r} is stored more than {COPIES_PER_ITEM_MAX} "
                        "times per item across the registrations of its upstream kept "
                        "without a reason: consolidate those or record their reason first, "
                        "or pick another survivor",
                        reason="consolidation_blocked",
                        measure="copies_per_item",
                    )
    lag = await _permission_lag(survivor, own.namespace)
    if lag is not None and lag > LAG_MISSED_S:
        missed = (
            "is not known"
            if math.isinf(lag)
            else f"has missed its bound for {int(lag) // 86_400} days"
        )
        raise PreconditionFailedError(
            f"the permission clock of source {survivor.name!r} {missed}: bring its listing "
            "within bound, or pick another survivor",
            reason="consolidation_blocked",
            measure="permission_lag",
        )


async def _permission_lag(src: KnowledgeSource, home: str) -> float | None:
    """How long the source's permission clock, as its newest catalogue clocks row holds
    it, has been past its bound, in seconds. The row is read in `home`, where the source's
    copies live: its registry row names no mirror. None for a source read collection-wide, which
    keeps no such clock; infinite for a clock not known (no clocks row, a body this build
    cannot read, no listing yet), which fails closed as the clock's state does
    (`modes.clock_state`)."""
    if src.access == NAMESPACE_ACCESS:
        return None
    newest = (await catalog_store.newest_clocks_of(src.org, [home], [src.source_id])).get(
        (home, src.source_id)
    )
    clocks = modes.clocks_from_body(newest[1]) if newest else None
    if clocks is None:
        return math.inf
    if clocks.permissions.state == "not_applicable":
        return None
    if clocks.permissions.at is None:
        return math.inf
    due = clocks.permissions.at + timedelta(seconds=clocks.permissions.bound_s)
    return max(0.0, (utc_now() - due).total_seconds())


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
        await _journal(plan, src, "extend", {"items": len(retiring.added)})
        if retiring.added:  # none where an earlier attempt extended the survivor
            await _update(input, plan.survivor, {"add_items": retiring.added})
        return False
    await _journal(plan, src, "repoint", {"shared": view.shared})
    await _repoint(plan, src, copies)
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


async def _repoint(plan: _Plan, src: KnowledgeSource, copies: documents.CopySet) -> None:
    """Map each item both hold to the survivor's copy, a page at a time, each page read as
    private work where a copy is in a mirror: the decisions citing a collection-wide
    retiring copy gain an edge at the survivor's (a copy in a mirror is never mined, so no
    decision cites one), and per-item label entries name the survivor's copy where both
    copies are per item, until no live row carries one the re-point moves (503, retryable,
    while one does: a row it left since another write moved it). A per-item copy with a
    collection-wide survivor has nothing to map: the plan found no labelled row carrying
    one of its shared items (`_require_repointable`)."""
    survivor, own = plan.survivor, plan.copies
    edges = src.access not in MIRROR_ACCESS
    if not edges and survivor.access not in MIRROR_ACCESS:
        return
    after = ""
    while True:
        with _mirror_reads([src, survivor]):
            page = await documents.item_addresses(src.org, copies, own, after=after, limit=_PAGE)
        if page.shared and edges:
            await decision_lineage.repoint_edges(
                src.org,
                {
                    (copies.namespace, a + copies.suffix): (own.namespace, a + own.suffix)
                    for a in page.shared
                },
                source_name=survivor.name,
                pass_id=f"consolidation:{src.source_id}",
            )
        elif page.shared:
            moved = {
                ItemRef(copies.namespace, a + copies.suffix): ItemRef(own.namespace, a + own.suffix)
                for a in page.shared
            }
            await labels.repoint_items(src.org, moved)
            if await labels.repoint_left(src.org, moved):
                raise OverloadedError(
                    "a labelled row changed while its label was re-pointed, so the "
                    "registration is not retired yet: send the same confirm again",
                    reason="labels_moving",
                    retryable=True,
                )
        if not page.after:
            return
        after = page.after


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
    input: KnowledgeSourceConsolidateInput,
    plan: _Plan,
    reach: _Reach,
    offers: list[ConsolidateGrantOffer],
) -> KnowledgeSourceConsolidateOutput:
    """The answer; a dry run's hash only where its confirm may run: with the counts, or,
    withheld because a registration is read per item, without them (`_uncounted_refusal`)."""
    served = plan.served
    confirmable = served.counts or (
        served.per_item
        and _uncounted_refusal(input, plan.survivor, [r.src for r in plan.retiring]) is None
    )
    return KnowledgeSourceConsolidateOutput(
        org=input.org,
        survivor=KnowledgeSourceRegistration(
            namespace=plan.survivor.namespace, name=plan.survivor.name
        ),
        dry_run=input.dry_run,
        retiring=[r.view.model_copy() for r in plan.retiring],
        losing_reach=reach.losing,
        losing_reach_truncated=reach.truncated,
        losing_reach_count=reach.count,
        offers=offers,
        preview_sha256=plan.preview_sha256 if input.dry_run and confirmable else "",
        counts_withheld=not served.counts,
        read_per_item=served.per_item,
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
