"""Who reads a source's copies, and the acknowledgement a person gives before a source
whose upstream could restrict its items per reader is read by every reader of its
collection.

A dry run of an add or an assignment answers the Who reads offers (`paths`), each an
`access` value the write takes, offered once every live process stores it
(`ready_paths`), and, when an offer needs the acknowledgement, what the source exposes,
the people its collection's grants admit and the `ack_hash` binding both
(`exposure.ack_hash`). A person's write over HTTP sends that hash back as
`collection_wide_ack`; a bot's, a service token's or an MCP call's stores the source due
(`ack_due_at`). A source card's Renew is an update's dry run and its confirm.

A grant that adds readers to an acknowledged source renews it in its own confirm
(`renew_for_grant`), since the new count exists only with the grant. Every write of a
grant that can add a reader stamps the source due (`stamp_widened`) before its write, and
again after it (`stamp_written`) when the first check found it adds someone, counting as
added only the people that check found, so a crash or a concurrent grant leaves no
widened source unstamped and a grant to someone who reads already stamps nothing.
Before every live process keeps acknowledgements (`COLLECTION_WIDE_ACK_MIGRATION`), adds
and assignments are stored due with no deadline and grants are neither checked nor
stamped; while which builds serve cannot be read, a call that would ask is refused
(`keeping`).

A due source serves until its stored deadline (`ack_due_at`) and is withheld from it
(`state`, `withheld`): it serves nothing, and syncs and mines nothing new, while
deletions still apply: its sync turns list it and retire what its upstream dropped, and
fetch and write nothing (`source_sync.sync_item`, `source_sync.write_document`); an
acknowledgement that ends it asks for the full sync that takes what changed meanwhile.
`fleet_at` keeps no time, so the grace deadline is stored once: each pass of the
always-on retirement worker, once every live process keeps acknowledgements, stamps
every source due with no deadline at now plus
`knowledge_collection_wide_ack_grace_days` (`stamp_due`), so a source stored before the
upgrade serves for the grace period from the first pass after the mark, on every replica
and across restarts. Every other stamp (`stored_due`) stores now once every live process
keeps acknowledgements, which withholds at once: a bot's, a service token's or an MCP
call's registration, a grant's, and an update that outgrows the acknowledgement. Before
that it stores the source due with no deadline, so no replica withholds a source an older
one serves.
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from server.auth import machines
from server.auth.aliases import canonical_subject
from server.auth.bot_flags import is_person_subject
from server.code.app.index.pass_budget import PassBudget
from server.core import instances, leases, org_registry
from server.core.ch import get_client, sequential_reads, set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import sha256_text
from server.core.listed_names import quoted_name
from server.core.principals import GROUP, ORG_WIDE
from server.core.read_envelope import Applied
from server.identity.api.models_grants import RENEWALS_MAX, AckRenewal, GrantRenewalPreview
from server.identity.app import collection_readers
from server.identity.domain import widening
from server.knowledge.api.models_exposure import (
    KnowledgeSourceExposure,
    KnowledgeSourceExposureRoot,
    KnowledgeSourcePathOffer,
)
from server.knowledge.app import (
    copy_freshness,
    document_rules,
    mail_access,
    mail_guard,
    mirror_readiness,
    source_gates,
    source_probes,
)
from server.knowledge.domain import exposure, kinds
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import runs_mapped_spec
from server.knowledge.domain.exposure import COLLECTION_WIDE_ACK_MIGRATION
from server.knowledge.domain.kinds import Exposure, PathOffer
from server.knowledge.domain.mail_guard import MailConfig, named_mailboxes
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store
from server.memory.domain.provenance import pipeline_actor
from server.settings import settings
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

# The migration each Who reads offer's write waits for: an offer is left out of a dry run
# until every live process runs it, so a Check answered by this build never offers a path
# an older replica would store as `namespace`.
ADD_PATH_GATES: Final[Mapping[str, int]] = MappingProxyType(
    {
        domain.MIRRORED_ACCESS: source_gates.access_gate(domain.MIRRORED_ACCESS),
        domain.OBSERVED_ACCESS: source_gates.access_gate(domain.OBSERVED_ACCESS),
    }
)
ASSIGN_PATH_GATES: Final[Mapping[str, int]] = MappingProxyType(
    {domain.MIRRORED_ACCESS: domain.ACCESS_LISTS_MIGRATION}
)

_GRANT_PATH = (
    "A person renews them with the grant: Renew and add, Renew and grant or Renew and "
    "approve in a collection's Share dialog or a repository branch's Access tab in the "
    "dashboard, or `loom call {op} ... dry_run=true`, then the same call with "
    "preview_sha256=<renewal.preview_sha256>."
)


@dataclass(frozen=True)
class Preview:
    """What a dry run answers of the acknowledgement: the exposure, the readers and the
    hash that confirms both."""

    exposure: Exposure
    readers: collection_readers.Readers
    ack_hash: str

    def answer(self) -> dict[str, Any]:
        """The dry run's `exposure`, `reader_count` and `ack_hash` fields."""
        return {
            "exposure": wire_exposure(self.exposure),
            "reader_count": self.readers.count,
            "ack_hash": self.ack_hash,
        }


@dataclass(frozen=True)
class Stale:
    """An acknowledged source a grant would widen: its stored count and the count with the
    grant."""

    src: KnowledgeSource
    reader_count: int
    reader_count_after: int


@dataclass(frozen=True)
class Widening:
    """What the check before a grant's write on `namespace` found, in the `state` each
    constructor names, which decides the check after the write (`stamp_written`):

    - `read`: the acknowledged sources at or under `namespace` the grant widens past their
      stored count (`stale`), and the people it adds to the readers of `namespace` and of
      each place under it holding one (`added`, by place, as `collection_readers.Widened`
      names them), no one where the subjects read it already. The check after counts as
      added only those people.
    - `unread`: no acknowledged source was read, or an approval's request appeared after
      the read. The check after counts every source acknowledged by then.
    - `inert`: no subject can add a person, or acknowledgements were not kept yet. The
      check after stamps nothing.
    """

    namespace: str
    state: Literal["read", "unread", "inert"]
    stale: list[Stale] = dataclasses.field(default_factory=list)
    added: Mapping[str, frozenset[str]] = MappingProxyType({})

    @classmethod
    def read(
        cls, namespace: str, stale: list[Stale], added: Mapping[str, frozenset[str]]
    ) -> Widening:
        return cls(namespace, "read", stale, MappingProxyType(dict(added)))

    @classmethod
    def unread(cls, namespace: str) -> Widening:
        return cls(namespace, "unread")

    @classmethod
    def inert(cls, namespace: str) -> Widening:
        return cls(namespace, "inert")

    @property
    def adds_no_one(self) -> bool:
        """Whether the grant adds no reader at or under its namespace: a place under it
        reads through the namespace's grants, so a grant that adds no one there adds no one
        under it."""
        return self.state == "inert" or (self.state == "read" and not any(self.added.values()))


@dataclass(frozen=True)
class AckDue:
    """A source a grant write stamped due: its stored count and the count it read."""

    namespace: str
    name: str
    reader_count: int
    readers_now: int


@dataclass(frozen=True)
class GrantRenewal:
    """What `renew_for_grant` answers: a dry run's preview, or the sources a confirm
    renewed, and what its check found (`found`), which the stamp after the grant's write
    takes; None for a dry run, or where no renewal was asked."""

    renewal: GrantRenewalPreview | None = None
    renewed: list[AckRenewal] = dataclasses.field(default_factory=list)
    renewed_truncated: bool = False
    found: Widening | None = None

    def answer(self) -> dict[str, Any]:
        """The grant answer's `renewal`, `renewed` and `renewed_truncated` fields."""
        return {
            "renewal": self.renewal,
            "renewed": self.renewed,
            "renewed_truncated": self.renewed_truncated,
        }


# The `reason` of a call refused while which builds serve cannot be read (`keeping`).
FLEET_UNREAD: Final = "fleet_unread"


async def keeping() -> bool:
    """Whether every live process keeps acknowledgements, as this process last read it.
    A fleet that cannot be read refuses the call (503, retryable, reason `fleet_unread`):
    answering False would let a write pass the acknowledgement it may need. Every caller
    asks before its write."""
    kept = await instances.fleet_state_cached(COLLECTION_WIDE_ACK_MIGRATION)
    if kept is None:
        raise BackendUnavailableError(
            "the Loom servers' versions could not be read, so whether this call needs a "
            "source's acknowledgement is not known; nothing was written: resend it",
            reason=FLEET_UNREAD,
            retryable=True,
        )
    return kept


def _now() -> str:
    return utc_now().isoformat(timespec="microseconds")


# -- offers


async def ready_paths(
    offers: Iterable[PathOffer], gates: Mapping[str, int], *, ch: Any = None
) -> list[PathOffer]:
    """The `offers` whose write every live process takes: each whose `access` `gates`
    names a migration only once `machines.fleet_at` holds it, read once per gated
    migration offered. `ch` is the client the fleet is read through, the default one when
    None."""
    client = ch if ch is not None else get_client()
    held: dict[int, bool] = {}
    ready = []
    for offer in offers:
        gate = gates.get(offer.access, 0)
        if gate and gate not in held:
            held[gate] = await machines.fleet_at(client, gate)
        if not gate or held[gate]:
            ready.append(offer)
    return ready


async def add_paths(src: KnowledgeSource) -> list[PathOffer]:
    """The Who reads offers of the shared source `src` an add would store: its kind's own
    (`KindSpec.permission_paths`), else `namespace`, needing the acknowledgement when
    `exposure.needs_ack` says so; with per-item paths on, `mirrored` too for a kind that
    keeps each item's permission list. Each offered once its write's fleet mark holds."""
    mirrors_on = await mirror_readiness.serving()
    collection = replace(src, access=domain.NAMESPACE_ACCESS)
    spec = kinds.spec(src.kind)
    if spec is not None and spec.permission_paths is not None:
        offers = list(spec.permission_paths(collection, mirrors_on=mirrors_on))
    else:
        needs = exposure.needs_ack(collection, exposure.caps_of(src.kind))
        offers = [PathOffer("namespace", needs_ack=needs)]
    if (
        mirrors_on
        and domain.mirror_capable(src.kind)
        and all(o.access != domain.MIRRORED_ACCESS for o in offers)
    ):
        offers.append(PathOffer("mirrored", needs_ack=False, word="document_permissions"))
    return await ready_paths(offers, ADD_PATH_GATES)


async def assign_paths(row: KnowledgeSource, *, by_card: bool, mirrors_on: bool) -> list[PathOffer]:
    """The Who reads offers of the assignment `row`: `namespace`, needing the
    acknowledgement when its declaration or its card says so (`by_card`: it names mail or
    ignored access columns), and `mirrored` while mirrored sources are on (`mirrors_on`),
    once every live process stores access lists."""
    collection = replace(row, access=domain.NAMESPACE_ACCESS)
    offers = [PathOffer("namespace", exposure.needs_ack(collection, {}, by_card=by_card))]
    if mirrors_on:
        offers.append(PathOffer("mirrored", needs_ack=False))
    return await ready_paths(offers, ASSIGN_PATH_GATES)


def wire_paths(offers: Sequence[PathOffer]) -> list[KnowledgeSourcePathOffer]:
    return [
        KnowledgeSourcePathOffer(access=o.access, needs_ack=o.needs_ack, word=o.word)
        for o in offers
    ]


# -- exposure and readers


def wire_exposure(found: Exposure) -> KnowledgeSourceExposure:
    """`found` as a dry run answers it."""
    return KnowledgeSourceExposure(
        roots=[
            KnowledgeSourceExposureRoot(
                id=r.id, title=r.title, kind=r.kind, items=r.items, members=r.members
            )
            for r in found.roots
        ],
        more_roots=found.more_roots,
        other=found.other,
        counted=found.counted,
        complete=found.complete,
        narrower=found.narrower,
        flagged=list(found.flagged),
    )


def _count(value: Any) -> int:
    return value if isinstance(value, int) and value >= 0 else 0


# A kind's read of what its shared source exposes through the credential given, the flag
# set for a source being added, which holds no sync state yet.
_ExposureReader = Callable[[KnowledgeSource, str, bool], Awaitable[Exposure]]


async def _page_store_exposure(src: KnowledgeSource, credential: str, adding: bool) -> Exposure:
    """What a page store source exposes (`notion_paths`): a preview of the search for one
    being added, its sync state for a stored one, a failed request refused as the add's
    probe refuses it."""
    from server.knowledge.app import notion_paths  # it reads the source registry

    with source_probes.page_store_errors():
        if adding:
            return await notion_paths.preview(src.items, credential)
        return await notion_paths.exposure(src, credential)


# The kinds whose shared source reads what it exposes through its own credential, each
# with its reader. Any other source states its items as its roots.
_EXPOSURE_READERS: Final[Mapping[str, _ExposureReader]] = MappingProxyType(
    {"notion": _page_store_exposure}
)


async def exposure_of(
    src: KnowledgeSource, *, credential: str = "", adding: bool, mailboxes: Sequence[str] = ()
) -> Exposure:
    """What `src` exposes. A mail source's is the `mailboxes` its card names, with their
    members and threads (`mail_access.exposure`). A shared source of a kind in
    `_EXPOSURE_READERS` reads it through its credential, refused as the op refuses a
    probe. Any other is its items as roots (`exposure.source_roots`, a source assigned to
    a worker's from its history row), with the copies a stored assignment holds counted
    (`exposure.stored_exposure`): those the caller's labels let it read
    (`sources.served_copies`), since each carries its upload's label. The count is shown
    and kept in the summary, never hashed (`Exposure.hash_parts`), so a confirmation by
    a caller of another scope matches its preview."""
    if mailboxes:
        return await mail_access.exposure(src, mailboxes, adding=adding)
    read = _exposure_reader(src)
    if read is not None and credential:
        from server.knowledge.app import sources as source_ops  # it imports this module

        with source_ops.store_refusals():
            return await read(src, credential, adding)
    counted = 0
    if not adding and domain.is_assigned(src) and src.access == domain.NAMESPACE_ACCESS:
        from server.knowledge.app import sources as source_ops  # it imports this module

        with sequential_reads():
            counted = await source_ops.served_copies(src, src.namespace)
    return exposure.stored_exposure(exposure.source_roots(src), counted=counted)


def _exposure_reader(src: KnowledgeSource) -> _ExposureReader | None:
    """The reader of what `src` exposes through its own credential, for a shared source of
    a kind that has one (`_EXPOSURE_READERS`); None for any other."""
    return _EXPOSURE_READERS.get(src.kind) if src.credential_mode == "shared" else None


async def preview(
    src: KnowledgeSource,
    *,
    credential: str = "",
    adding: bool,
    mailboxes: Sequence[str] = (),
    readers: collection_readers.Readers | None = None,
) -> Preview:
    """The acknowledgement `src` would take now: what it exposes (`exposure_of`, a mail
    source's `mailboxes`), its collection's readers, read here unless the caller read them
    (`readers`), and the hash over both."""
    found = await exposure_of(src, credential=credential, adding=adding, mailboxes=mailboxes)
    if readers is None:
        readers = await collection_readers.readers(src.org, src.namespace)
    return Preview(found, readers, exposure.ack_hash(found, readers.count))


# -- a registration: an add, an assignment


@dataclass(frozen=True)
class Registered:
    """A registration as `register` leaves it: the row to store and what `applied` says."""

    src: KnowledgeSource
    applied: list[Applied]
    acknowledged: bool = False


async def register(
    src: KnowledgeSource,
    *,
    sent: str | None,
    needs: bool,
    declaration_missing: bool = False,
    credential: str = "",
    mailboxes: Sequence[str] = (),
) -> Registered:
    """`src` as a registration that `needs` the acknowledgement stores it. A person's call
    over HTTP with the hash the source takes now (a mail source's over the `mailboxes` it
    names) stores the acknowledgement. Once every live process keeps acknowledgements, a
    person's call over HTTP is refused without a needed declaration (422
    upstream_rights_missing) or acknowledgement (422 acknowledgement_required), and with
    another hash (409 preview_changed), and any other call stores the source withheld at
    once. Before that, any call without that hash stores the source due with no deadline;
    the first stamp pass after the mark sets one (`stored_due`). `applied` names it due.
    Only a call refused or stored due reads which builds serve (`keeping`), so a person's
    call with the valid hash never waits on it."""
    if not needs and not declaration_missing:
        return Registered(src, [])
    person = document_rules.person_over_http()
    if declaration_missing:
        kept = await keeping()
        if person and kept:
            raise ValidationError(
                "upstream_rights: declare whether this source's upstream restricts items per "
                "reader (`per_item`) or not (`none`) before every reader of the namespace "
                "reads its copies",
                reason="upstream_rights_missing",
                field="upstream_rights",
            )
        return _due(src, "upstream_rights", None, "declaration_due", kept=kept)
    if sent is None or not person:
        kept = await keeping()
        if person and kept:
            raise _acknowledgement_required()
        return _due(src, "collection_wide_ack", sent, "acknowledgement_due", kept=kept)
    now = await preview(src, credential=credential, adding=True, mailboxes=mailboxes)
    try:
        widening.require_preview(sent, now.ack_hash, needs="")
    except PreconditionFailedError:
        if await keeping():
            raise
        return _due(src, "collection_wide_ack", sent, "acknowledgement_due", kept=False)
    record = exposure.ack_record(_now(), now.readers.count, sent, now.exposure)
    return Registered(exposure.with_ack(src, ack=record, due=""), [], acknowledged=True)


def _due(
    src: KnowledgeSource, field: str, sent: str | None, reason: str, *, kept: bool
) -> Registered:
    """`src` stored due (`stored_due`), `applied` naming `field` for `reason`."""
    applied = Applied(field=field, requested=sent, served=None, reason=reason)
    return Registered(stored_due(src, kept=kept), [applied])


def stored_due(src: KnowledgeSource, *, kept: bool) -> KnowledgeSource:
    """`src` stored due. Once every live process keeps acknowledgements (`kept`), withheld
    from now. Before that, due with no deadline, which the first stamp pass after the mark
    sets (`stamp_due`): the acknowledgement it holds is dropped, since one held with no
    deadline reads `ok`, and a deadline it holds already is kept."""
    if kept:
        return exposure.with_ack(src, due=_now())
    return exposure.with_ack(src, ack={}, due=None)


def _acknowledgement_required() -> ValidationError:
    return ValidationError(
        "collection_wide_ack: every reader of the collection would read this source's "
        "copies, which its upstream could restrict per item; run the call with "
        "dry_run=true, check its exposure and reader_count, and send its ack_hash as "
        "collection_wide_ack",
        reason="acknowledgement_required",
        field="collection_wide_ack",
    )


async def recheck(src: KnowledgeSource) -> None:
    """After an acknowledgement's write: read the readers again past every acknowledged
    write and stamp `src` due when a grant landed since widened it past the count stored.
    Readers that cannot be read stamp the source due, as a widening would. A stamp that
    fails raises, though the write has landed: a grant whose own check after its write
    ran before this write landed found nothing to stamp, so this stamp is the only one,
    and the call answers the store's error, not an acknowledgement its readers outgrew."""
    ack = src.collection_wide_ack
    if not ack:
        return
    stored = _count(ack.get("reader_count"))
    try:
        readers = await collection_readers.readers(src.org, src.namespace)
    except Exception as e:  # noqa: BLE001 — the acknowledged write landed; unread readers stamp it due
        log.warning("acknowledged source's readers unread, stamping it due: %s", type(e).__name__)
        readers = None
    if readers is not None and (readers.public or readers.count <= stored):
        return
    await _stamp([Stale(src, stored, readers.count if readers is not None else stored)])


# -- an update: the source card's Renew


async def update_answer(src: KnowledgeSource, *, rights: str | None) -> dict[str, Any] | None:
    """An update's dry run sent alone: the acknowledgement `src` would take now, with the
    declaration `rights` when sent; None when it needs none."""
    row = declared(src, rights)
    says = await stored_says(row)
    if not needs(row, by_card=says.needs):
        return None
    found = await preview(
        row, credential=_credential(row), adding=False, mailboxes=named_mailboxes(says.mail)
    )
    return found.answer()


def require_rights_target(src: KnowledgeSource, rights: str | None) -> None:
    """422 unless `rights`, when sent, declares a source assigned to a worker that runs no
    mapped spec: a native kind's rights come from its capability record, and a mapped
    spec's upstream keeps per-item rights, so its source needs the acknowledgement."""
    if rights is None:
        return
    if not domain.is_assigned(src):
        raise BadConfigError(
            "upstream_rights applies to a source assigned to a worker", reason="upstream_rights"
        )
    if runs_mapped_spec(src):
        raise BadConfigError(
            "upstream_rights: a source that runs a mapped spec takes no declaration; it needs "
            "the acknowledgement",
            reason="upstream_rights",
        )


async def acknowledge(src: KnowledgeSource, *, sent: str | None, rights: str | None) -> None:
    """Store the declaration `rights` and the acknowledgement `sent` of `src`, as it stands,
    at the reader count its collection has now: a namespace administrator's act over HTTP,
    under the namespace's sources lease, then read again (`recheck`). What the source
    exposes is read before the lease, since a page store's read reaches its upstream, and
    again under it only for a row changed since; the hash covers both what it exposes and
    the readers read under the lease. A declaration that leaves the source needing none
    clears its acknowledgement and due stamp; one sent without a hash that leaves it
    needing an acknowledgement it does not hold is refused once every live process keeps
    acknowledgements (422 acknowledgement_required), and before that leaves it due with
    the deadline it holds, none until the first stamp pass after the mark. A source it
    ends withholding is asked for a full sync first (`resume`). A mail source's card is
    read again under the lease too, since its mailboxes are what it exposes."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    document_rules.require_person("collection_wide_ack" if sent is not None else "upstream_rights")
    seen = declared(src, rights)
    seen_mail = (await stored_says(seen)).mail if sent is not None else None
    found = (
        await exposure_of(
            seen,
            credential=_credential(seen),
            adding=False,
            mailboxes=named_mailboxes(seen_mail),
        )
        if sent is not None
        else None
    )
    async with source_ops.sources_lease(src.org, src.namespace):
        fresh = await source_ops.fresh_under_lease(src, "knowledge.source.update")
        row = declared(fresh, rights)
        says = await stored_says(row)
        mail, need = says.mail, needs(row, by_card=says.needs)
        if sent is not None and found is not None:
            if not need:
                raise BadConfigError(
                    f"source {src.name!r} is not read collection-wide with content its "
                    "upstream could restrict, so it takes no acknowledgement",
                    reason="nothing_to_acknowledge",
                )
            if fresh != src or mail != seen_mail:
                found = await exposure_of(
                    row,
                    credential=_credential(row),
                    adding=False,
                    mailboxes=named_mailboxes(mail),
                )
            readers = await collection_readers.readers(row.org, row.namespace)
            widening.require_preview(sent, exposure.ack_hash(found, readers.count), needs="")
            record = exposure.ack_record(_now(), readers.count, sent, found)
            row = exposure.with_ack(row, ack=record, due="")
        elif not need:
            row = exposure.with_ack(row, ack={}, due="")
        elif not row.collection_wide_ack.get("at") and await keeping():
            raise _acknowledgement_required()
        if ack_fields(row) != ack_fields(fresh):
            await resume(fresh, row)
            await _write(row)
    await recheck(row)


async def resume(held: KnowledgeSource, row: KnowledgeSource) -> None:
    """Before `row`, a write of `held` under the sources lease its caller holds, is
    stored: when the write ends the withhold `held` is under, ask for the full sync that
    takes what changed upstream meanwhile, which only a turn started after it answers
    (`sources.request_turn_after`). The turns of a withheld source store nothing new
    while its cursor moves on: a native one fetches nothing (`source_sync.sync_item`), and
    a worker's uploads are answered as kept (`source_worker_turns.kept_by_controls`).
    Asked first, so a request that fails fails the write before it lands."""
    if not withheld(held) or withheld(row):
        return
    from server.knowledge.app import sources as source_ops  # it imports this module

    await source_ops.request_turn_after(row)


def outgrown(
    held: KnowledgeSource,
    row: KnowledgeSource,
    *,
    held_mailboxes: Sequence[str] = (),
    mailboxes: Sequence[str] = (),
) -> bool:
    """Whether `row`, a change of `held`, holds an acknowledgement given before it named a
    root `held` did not (`exposure.adds_root`, a mail source's mailboxes before and after
    the change): one that covers less than the source then exposes, as the hash it
    confirmed binds the roots. Removing roots keeps it."""
    return bool(row.collection_wide_ack.get("at")) and exposure.adds_root(
        held, row, held_mailboxes=held_mailboxes, mailboxes=mailboxes
    )


async def regrown(
    held: KnowledgeSource,
    row: KnowledgeSource,
    *,
    held_mailboxes: Sequence[str] = (),
    mailboxes: Sequence[str] = (),
) -> KnowledgeSource:
    """`row`, an update of `held`, stored due (`stored_due`) when it outgrew its
    acknowledgement (`outgrown`, a mail source's `held_mailboxes` before the update and
    `mailboxes` after) and holds no deadline: withheld until a person renews it once every
    live process keeps acknowledgements, due with no deadline before that. An update takes
    no acknowledgement beside another change, so the source card's Renew acknowledges what
    it exposes now. While which builds serve cannot be read, such an update is refused
    (`keeping`)."""
    if row.ack_due_at or not outgrown(
        held, row, held_mailboxes=held_mailboxes, mailboxes=mailboxes
    ):
        return row
    return stored_due(row, kept=await keeping())


async def stamp_mailboxes(
    src: KnowledgeSource, before: MailConfig | None, after: MailConfig
) -> list[Applied]:
    """Before a card write that changes the mail fields of `src` from `before` to `after`,
    under the sources lease its caller holds: store it due when the write names a mailbox
    its acknowledgement does not cover (`regrown`), which withholds it from every reader
    until a person renews the acknowledgement once every live process keeps
    acknowledgements. First, as an assignment stores its due row before its card: a card
    write that fails after the stamp leaves the source due, never one whose card names a
    mailbox no acknowledgement covers. Answers the update's `applied` entry for it,
    `collection_wide_ack` with reason `acknowledgement_due` as an add left due names it;
    [] when it writes nothing."""
    row = await regrown(src, src, held_mailboxes=named_mailboxes(before), mailboxes=after.mailboxes)
    if row is src:
        return []
    await _write(row)
    return [
        Applied(
            field="collection_wide_ack", requested=None, served=None, reason="acknowledgement_due"
        )
    ]


def declared(src: KnowledgeSource, rights: str | None) -> KnowledgeSource:
    """`src` with the upstream rights declaration `rights` made now; as it stands when none
    was sent, it holds that one already, or it runs a mapped spec, which takes none."""
    if rights is None or src.upstream_rights.get("value") == rights or runs_mapped_spec(src):
        return src
    return exposure.with_ack(src, rights={"value": rights, "at": _now()})


def needs(src: KnowledgeSource, *, by_card: bool = False) -> bool:
    """Whether `src` as it stands needs the acknowledgement (`exposure.needs_ack`); a
    source assigned to a worker with `by_card` when its card says it needs one
    (`CardSays.needs`: it names mail or ignored access columns)."""
    return exposure.needs_ack(src, exposure.caps_of(src.kind), by_card=by_card)


class CardSays(NamedTuple):
    """What the stored card of a source assigned to a worker read collection-wide says the
    acknowledgement counts: the mail fields it names (`mail_guard.stored_config`), whose
    mailboxes are the roots it exposes, and whether the table profile its worker last
    reported reads none of the table's access columns (`exposure.ignores_acl`)."""

    mail: MailConfig | None = None
    ignores_acl: bool = False

    @property
    def needs(self) -> bool:
        """Whether the card says the source needs the acknowledgement, whatever it
        declares (`exposure.needs_ack`'s `by_card`)."""
        return self.mail is not None or self.ignores_acl


def card_says(card: Mapping[str, Any] | None) -> CardSays:
    """What `card`, a stored card row, says (`CardSays`); nothing for no card. 503 for a
    `mail` column a later build wrote (`mail_guard.stored_config`)."""
    if card is None:
        return CardSays()
    return CardSays(
        mail_guard.stored_config(card["mail"]), exposure.ignores_acl(card.get("acl_columns"))
    )


async def stored_says(src: KnowledgeSource) -> CardSays:
    """What the stored card of `src`, a source assigned to a worker read collection-wide,
    says (`card_says`); nothing for any other source. A card that cannot be read raises,
    so no decision is made without it."""
    return card_says(await _assigned_card(src))


async def _assigned_card(src: KnowledgeSource) -> catalog_store.CardRow | None:
    """The stored card of `src` when it is a source assigned to a worker read
    collection-wide; None for any other source, or when it has no card. A card that
    cannot be read raises."""
    if not domain.is_assigned(src) or src.access != domain.NAMESPACE_ACCESS:
        return None
    from server.knowledge.app import catalog_admin  # it imports the sources module

    return await catalog_admin.stored_card(src)


async def table_reported(src: KnowledgeSource, acl_columns: str, *, done: bool) -> None:
    """Record what a commit of a turn of `src`, a source assigned to a worker, reports of
    its table profile's access columns (`acl_columns`), under the namespace's sources lease
    its caller holds, before the commit writes anything else. A report that ignores them
    (`exposure.ignores_acl`), of a source read collection-wide that holds no
    acknowledgement and no deadline that has come, first stores the source due
    (`stored_due`), as a bot's registration that needs one is stored: once every live
    process keeps acknowledgements, withheld from every reader from now until a person
    acknowledges it, with no grace period, since every reader would read every row
    whatever access its upstream gives it; before that, due with no deadline, so no
    process withholds a source an older one serves. Builds that cannot be read refuse the
    commit (`keeping`, 503 fleet_unread) with nothing written. Then the card records the
    value where its need differs from the one stored (`write_changes`), so every later
    decision counts it (`stored_says`): the turn's last commit (`done`) records it, and so
    does one that stamped. A progress commit of a source that needs no stamp reads
    nothing. A report of '' says nothing, so the card keeps what it records: an `ignore`
    there still makes the source need the acknowledgement. A card that cannot be read
    raises, refusing the commit with nothing written."""
    if src.access != domain.NAMESPACE_ACCESS or not acl_columns:
        return
    stamp = exposure.ignores_acl(acl_columns) and _unacknowledged(src)
    if not done and not stamp:
        return
    from server.knowledge.app import catalog_admin  # it imports the sources module

    card = await catalog_admin.stored_card(src)
    if stamp:
        row = stored_due(src, kept=await keeping())
        if ack_fields(row) != ack_fields(src):
            await _write(row)
            copy_freshness.forget_due(src.org, src.namespace)
            log.info("table source stamped due for its ignored access columns")
    held = None if card is None else card.get("acl_columns")
    if exposure.ignores_acl(held) != exposure.ignores_acl(acl_columns):
        await catalog_admin.write_changes(src, card, {"acl_columns": acl_columns})


def _unacknowledged(src: KnowledgeSource) -> bool:
    """Whether `src` holds no acknowledgement and no deadline that has come: what a report
    that makes it need one stamps due from now."""
    if src.collection_wide_ack.get("at"):
        return False
    return not (src.ack_due_at and exposure.past_due(src.ack_due_at, utc_now()))


def state(src: KnowledgeSource, *, by_card: bool = False) -> exposure.State | None:
    """The acknowledgement state of `src` now, as `access_rule` answers it, a source
    assigned to a worker counted with what its card says (`by_card`, `exposure.ack_state`):
    `ok`, `ack_due` or `declaration_due` before its deadline, `withheld` from it; None for
    a source that takes neither."""
    return exposure.ack_state(src, exposure.caps_of(src.kind), by_card=by_card, now=utc_now())


def withheld(src: KnowledgeSource) -> bool:
    """Whether `src` is withheld now for an acknowledgement or a declaration it lacks: it
    serves nothing, and syncs and mines nothing new. A withheld source holds a deadline,
    so what its card says decides nothing."""
    return bool(src.ack_due_at) and state(src) == "withheld"


def _credential(src: KnowledgeSource) -> str:
    from server.knowledge.app import sources as source_ops  # it imports this module

    return source_ops.credential_of(src) if _exposure_reader(src) is not None else ""


def ack_fields(src: KnowledgeSource) -> tuple[Any, ...]:
    """The acknowledgement, declaration and due stamp of `src`, which a write compares."""
    return (src.collection_wide_ack, src.upstream_rights, src.ack_due_at)


async def _write(row: KnowledgeSource) -> None:
    """The source-options write of `row`, under the sources lease its caller holds."""
    if domain.is_assigned(row):
        await store.insert_assigned_source(row)
    else:
        await store.insert_source(row)


# -- grants


def countable(subject: str) -> bool:
    """Whether a grant to `subject` can add a person who reads: a person, a group or the
    whole org; never an agent, a service account, a token's claims or `public`."""
    s = subject.strip().lower()
    return is_person_subject(s) or s.startswith(GROUP) or s in ORG_WIDE


async def widened_by(org: str, namespace: str, subjects: Sequence[str]) -> Widening:
    """Each acknowledged source at or under `namespace` to which `subjects` granted there
    add a reader and whose readers with them exceed the count it stores, by namespace and
    name, with the people they add to each place read (`Widening`). A subject is counted
    as the handle its grant is written under (`aliases.canonical_subject`), resolved only
    once an acknowledged source is held, so a person who reads already adds no one, and a
    grant that adds no one flags nothing, whatever the readers of an `everyone` grant or
    of a group have become since the count was stored. No source is listed for subjects
    that add no person, nor on a collection a `public` grant on it opens: its confirm was
    the org admin's acknowledgement of public reach. Every role reads, so a grant's role
    decides nothing."""
    countable = _countables(subjects)
    if not countable:
        return Widening.inert(namespace)
    acked = (await _acknowledged(org, [namespace]))[namespace]
    return await _widened(org, namespace, countable, acked)


def _countables(subjects: Iterable[str]) -> list[str]:
    """`subjects` whose grant can add a person who reads, each once and stripped."""
    return sorted({s.strip() for s in subjects if countable(s)})


async def _widened(
    org: str, namespace: str, countable: Sequence[str], acked: Sequence[KnowledgeSource]
) -> Widening:
    """`widened_by` of the `countable` subjects over `acked`, the acknowledged sources at
    or under `namespace` as read."""
    if not acked:
        return Widening.unread(namespace)
    adding = sorted({await canonical_subject(org, s) for s in countable})
    places = sorted({namespace, *(s.namespace for s in acked)})
    widened = await collection_readers.widened_in(org, places, adding)
    stale = []
    for src in acked:
        w = widened[src.namespace]
        stored = _count(src.collection_wide_ack.get("reader_count"))
        if not w.after.public and w.after.count > max(w.before.count, stored):
            stale.append(Stale(src, stored, w.after.count))
    return Widening.read(namespace, stale, {ns: w.added for ns, w in widened.items()})


async def _acknowledged(org: str, namespaces: Sequence[str]) -> dict[str, list[KnowledgeSource]]:
    """The sources at or under each of `namespaces` that hold an acknowledgement and still
    take one, in one read past every acknowledged write; none read for no namespace."""
    if not namespaces:
        return {}
    below = {ns: frozenset(await collection_readers.below(org, ns)) for ns in namespaces}
    with sequential_reads():
        held = await store.acknowledged_in(org, sorted({p for ps in below.values() for p in ps}))
    kept = [
        s
        for s in held
        if s.collection_wide_ack.get("at") and exposure.takes_ack(s, exposure.caps_of(s.kind))
    ]
    return {ns: [s for s in kept if s.namespace in places] for ns, places in below.items()}


async def _widened_by_write(org: str, found: Sequence[Widening]) -> list[Stale]:
    """The acknowledged sources a grant's writes widened past their stored count, read
    after the writes, at or under the namespace of each check before them (`found`), in
    one read of the sources and one of the readers. Of a place's readers now, the people
    a check saw its grant add are the ones it added, so a grant to someone who read
    already adds no one however the readers grew since the count was stored, and of two
    grants that land after one renewal the check that runs last counts both. A place that
    check did not read, a source acknowledged since, counts as widened when its readers
    now exceed its count, as the acknowledgement's own check after its write reads it
    (`recheck`)."""
    checked = [one for one in found if not one.adds_no_one]
    if not checked:
        return []
    acked = await _acknowledged(org, sorted({one.namespace for one in checked}))
    places = sorted({s.namespace for one in checked for s in acked[one.namespace]})
    if not places:
        return []
    now = await collection_readers.readers_in(org, places)
    stale: dict[tuple[str, str], Stale] = {}
    for one in checked:
        for src in acked[one.namespace]:
            readers = now[src.namespace]
            stored = _count(src.collection_wide_ack.get("reader_count"))
            if readers.public or readers.count <= stored:
                continue
            people = one.added.get(src.namespace) if one.state == "read" else None
            if people is None or readers.reads_any(people):
                stale[(src.namespace, src.name)] = Stale(src, stored, readers.count)
    return list(stale.values())


def renewal_hash(stale: Stale) -> str:
    """What a renewed acknowledgement stores as its hash: the acknowledged hash and the
    count it is renewed at."""
    kept = str(stale.src.collection_wide_ack.get("preview_sha256") or "")
    return sha256_text(f"{kept}\nreaders:{stale.reader_count_after}")


def _source_path(stale: Stale) -> str:
    """`<namespace>/<name>` of the source `stale` names, as a refusal's `sources` lists it."""
    return f"{stale.src.namespace}/{stale.src.name}"


def _renewals(stale: Sequence[Stale]) -> list[AckRenewal]:
    return [
        AckRenewal(
            namespace=s.src.namespace,
            name=s.src.name,
            reader_count=s.reader_count,
            reader_count_after=s.reader_count_after,
        )
        for s in stale[:RENEWALS_MAX]
    ]


def grant_hash(
    op: str, org: str, namespace: str, subject: str, role: str, stale: Sequence[Stale]
) -> str:
    """The `preview_sha256` that renews `stale` with a grant: over the grant and each
    source with its stored and new counts."""
    renewals = sorted(
        (s.src.namespace, s.src.name, s.src.source_id, s.reader_count, s.reader_count_after)
        for s in stale
    )
    change = {
        "op": op,
        "org": org,
        "namespace": namespace,
        "subject": subject.strip().lower(),
        "role": role,
        "renewals": [list(r) for r in renewals],
    }
    return widening.decision_hash(change, grants=())


async def renew_for_grant(
    org: str,
    namespace: str,
    subject: str,
    role: str,
    *,
    op: str,
    dry_run: bool,
    preview_sha256: str,
) -> GrantRenewal:
    """The renewal a grant of `role` to `subject` on `namespace` takes before its write,
    outside every grant claim. A dry run answers the sources it would widen (`widened_by`)
    and the hash that renews them. With none, the grant goes on as it
    is. Otherwise only a person's call over HTTP renews, with that hash (409
    acknowledgement_stale without one or from anyone else, 409 preview_changed with
    another): each source stores the acknowledgement at its new count. Before every live
    process keeps acknowledgements, nothing is read, refused or stamped after the write, and
    a subject that adds no person reads nothing."""
    if not countable(subject) or not await keeping():
        if dry_run:
            return GrantRenewal(renewal=GrantRenewalPreview())
        return GrantRenewal(found=Widening.inert(namespace))
    found = await widened_by(org, namespace, [subject])
    stale = found.stale
    expected = grant_hash(op, org, namespace, subject, role, stale) if stale else ""
    if dry_run:
        return GrantRenewal(
            renewal=GrantRenewalPreview(
                renewals=_renewals(stale),
                renewals_truncated=len(stale) > RENEWALS_MAX,
                preview_sha256=expected,
            )
        )
    if not stale:
        return GrantRenewal(found=found)
    if not preview_sha256 or not document_rules.person_over_http():
        named = ", ".join(quoted_name(_source_path(s)) for s in stale[:10])
        more = f" and {len(stale) - 10} more" if len(stale) > 10 else ""
        raise PreconditionFailedError(
            f"this grant adds readers to sources read by every reader of their collection "
            f"({named}{more}), whose acknowledgement names fewer. " + _GRANT_PATH.format(op=op),
            reason="acknowledgement_stale",
            sources=[_source_path(s) for s in stale[:RENEWALS_MAX]],
        )
    widening.require_preview(preview_sha256, expected, needs="")
    renewed = await _renew(stale)
    return GrantRenewal(
        renewed=_renewals(renewed), renewed_truncated=len(renewed) > RENEWALS_MAX, found=found
    )


async def _renew(stale: Sequence[Stale]) -> list[Stale]:
    """Store each of `stale`'s acknowledgement at its new count, under each namespace's
    sources lease, and answer those renewed: a source removed or replaced since holds
    nothing to renew, and one whose acknowledgement, declaration or due stamp changed
    since, or that no longer takes one, is not the source the person confirmed, so the
    grant's own stamp finds it instead. A renewal that ends a source's withhold asks for
    its full sync (`resume`). The journal's record of the write names the person who
    confirmed the grant."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    at = _now()
    renewed, written = [], []
    for ns, org, listed in _by_namespace(stale):
        async with source_ops.sources_lease(org, ns):
            for s in listed:
                fresh = await _held_now(s.src)
                if (
                    fresh is None
                    or ack_fields(fresh) != ack_fields(s.src)
                    or not exposure.takes_ack(fresh, exposure.caps_of(fresh.kind))
                ):
                    continue
                record = {
                    **fresh.collection_wide_ack,
                    "at": at,
                    "reader_count": s.reader_count_after,
                    "preview_sha256": renewal_hash(s),
                }
                row = exposure.with_ack(fresh, ack=record, due="")
                await resume(fresh, row)
                await _write(row)
                renewed.append(s)
                written.append(row)
    for row in written:
        await recheck(row)
    return renewed


def _by_namespace(stale: Sequence[Stale]) -> list[tuple[str, str, list[Stale]]]:
    """`stale` by namespace, each with its org, in namespace order."""
    grouped: dict[str, list[Stale]] = {}
    for s in stale:
        grouped.setdefault(s.src.namespace, []).append(s)
    return [(ns, listed[0].src.org, listed) for ns, listed in sorted(grouped.items())]


async def _held_now(src: KnowledgeSource) -> KnowledgeSource | None:
    """`src` read again under the sources lease its caller holds; None when it was removed,
    or removed and added again, since it was read."""
    with sequential_reads():
        fresh = await store.get_source(src.org, src.namespace, src.name)
    return fresh if fresh is not None and fresh.source_id == src.source_id else None


async def stamp_widened(org: str, namespace: str, subjects: Sequence[str]) -> Widening:
    """Stamp due each acknowledged source at or under `namespace` that a grant to
    `subjects` there widens past its stored count (`widened_by`), through the source-options
    write, and answer what the check found. A grant write runs it before its write,
    outside every claim it holds, and passes the answer to `stamp_written` after it.
    Before every live process keeps acknowledgements, or for subjects that add no person,
    it reads nothing and answers that the grant adds no one, so a mark that lands before
    the write leaves it unstamped too."""
    if not _countables(subjects) or not await keeping():
        return Widening.inert(namespace)
    found = await widened_by(org, namespace, subjects)
    await _stamp(found.stale)
    return found


async def stamp_written(org: str, *found: Widening) -> list[AckDue]:
    """After a grant's write, outside every claim it holds: stamp due each acknowledged
    source the write widened past its stored count (`_widened_by_write`), from what each
    check before it found (`found`, one per namespace written), and answer them. A check
    made before every live process kept acknowledgements found the grant `inert`, so it
    stamps nothing, and the fleet is not read again after the write."""
    if not found:
        return []
    return await _stamp(await _widened_by_write(org, found))


async def stamp_by_namespace(org: str, rows: Iterable[Mapping[str, Any]]) -> list[Widening]:
    """`stamp_widened` over the live grant rows `rows` of `org`, by namespace, before their
    write, with one read of the acknowledged sources at or under every namespace written:
    a namespace holding none reads no readers. `stamp_written` takes the answers after
    it."""
    by_ns: dict[str, list[str]] = {}
    for row in rows:
        if row.get("revoked_at") is None and str(row.get("status") or "active") == "active":
            by_ns.setdefault(str(row["namespace"]), []).append(str(row["subject"]))
    countable = {ns: _countables(subjects) for ns, subjects in sorted(by_ns.items())}
    if not any(countable.values()) or not await keeping():
        return [Widening.inert(ns) for ns in countable]
    acked = await _acknowledged(org, [ns for ns, subjects in countable.items() if subjects])
    found = []
    for ns, subjects in countable.items():
        one = await _widened(org, ns, subjects, acked[ns]) if subjects else Widening.inert(ns)
        await _stamp(one.stale)
        found.append(one)
    return found


async def _stamp(stale: Sequence[Stale]) -> list[AckDue]:
    """Stamp each of `stale` due (`stored_due`) under its namespace's sources lease, and
    answer them: a source removed or replaced since holds nothing to stamp, and one that
    holds a deadline keeps it. The write that widened the source has landed and can no
    longer be refused, so builds that cannot be read stamp as after the mark: withheld,
    the narrower answer. This process reads each stamp it writes at once
    (`copy_freshness.forget_due`), every other within `copy_freshness.WITHHOLD_FRESH_S`,
    or, while its withhold read of the namespace fails, once the last good answer that
    judges a native source expires (`copy_freshness.WITHHOLD_CARDS_STALE_S`)."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    if not stale:
        return []
    try:
        kept = await keeping()
    except BackendUnavailableError:
        kept = True
    due = []
    for ns, org, listed in _by_namespace(stale):
        async with source_ops.sources_lease(org, ns):
            for s in listed:
                fresh = await _held_now(s.src)
                if fresh is None:
                    continue
                row = fresh if fresh.ack_due_at else stored_due(fresh, kept=kept)
                if ack_fields(row) != ack_fields(fresh):
                    await _write(row)
                    copy_freshness.forget_due(org, ns)
                due.append(AckDue(ns, s.src.name, s.reader_count, s.reader_count_after))
    if due:
        log.info("collection-wide sources stamped due: %d", len(due))
    return due


# -- the grace deadline

# The lease one stamp pass holds, so two replicas' passes never stamp one source twice.
STAMP_LEASE: Final = "collection-wide-ack-stamp"
STAMP_LEASE_TTL_S: Final = 300.0  # not a setting: renewed while the pass holds it
STAMP_PAGE: Final = 500  # not a setting: the sources one read of the stamp pass returns
# not a setting: the count of the sources holding a deadline, a share of each pass of its
# own, so every pass counts however long its stamps ran
COUNT_SECONDS: Final = 2.0
# The query tag of a stamp pass's statements.
STAMP_TAG: Final = "knowledge.collection_wide_ack.stamp"


@dataclass
class StampPass:
    """What one stamp pass did: the sources it stamped, the stamps and reads that failed
    (one source's stamp, a namespace's cards, the page read that stops the stamps, or the
    count), whether it stopped short of the registry's end (`cut`: its budget, or a read
    that failed), of the sources holding a deadline those due within
    `knowledge_collection_wide_ack_alert_days` of it (`due_soon`) and those past it
    (`withheld`), in the orgs it takes, and where the next pass reads on among the sources
    holding no deadline (`after`), the start once a page ended them."""

    stamped: int = 0
    failed: int = 0
    cut: bool = False
    due_soon: int = 0
    withheld: int = 0
    after: tuple[str, str, str] = store.PAGE_START


@dataclass
class DueCount:
    """Of the sources holding a deadline, those due within the alert days of it and those
    past it (`count_due`), and whether a bound stopped the count before the registry's
    end (`more`)."""

    due_soon: int = 0
    withheld: int = 0
    more: bool = False


async def stamp_due(
    budget: PassBudget,
    *,
    after: tuple[str, str, str] = store.PAGE_START,
    worker: str,
    actor: str,
) -> StampPass:
    """Stamp the grace deadline, now plus `knowledge_collection_wide_ack_grace_days`, on
    every active source read collection-wide that is due an acknowledgement or a
    declaration with no deadline yet, through the source-options write, under its
    sources lease and journalled as a restrictive record whose actor is `actor`; then
    count the sources holding a deadline (`count_due`) within `COUNT_SECONDS` of its own.
    A failure of either leaves the other's outcome: a read that fails stops the stamps
    where they got to (`StampPass.cut`) and the count runs all the same, so a read that
    fails every pass does not silence the alert. The caller runs it once every live
    process keeps acknowledgements. One replica's pass at a time (`STAMP_LEASE`; a busy
    lease stamps and counts nothing). It writes source rows, so it takes only the orgs the
    registry admits: `org_registry.work_refused()` once, nothing at all while that is
    None, and `org_registry.takes_work` for each namespace's sources. The stamps read on
    from `after`, where the last pass stopped, and `budget` cuts them where the next pass
    goes on (`StampPass.after`), which the caller keeps in the worker's cursor, so a
    registry one pass cannot read whole is read over several."""
    result = StampPass(after=after)
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    try:
        async with leases.cluster_lease(STAMP_LEASE, ttl_s=STAMP_LEASE_TTL_S):
            try:
                with pipeline_actor(actor):
                    await _stamp_unstamped(budget, refused, result, worker=worker)
            except Exception as e:  # noqa: BLE001 — a failed read stops the stamps; the count runs
                log.warning("collection-wide sources' stamps stopped: %s", type(e).__name__)
                result.cut = True
                result.failed += 1
            started = time.monotonic()
            try:
                counted = await count_due(
                    refused,
                    alert_days=int(settings.knowledge_collection_wide_ack_alert_days),
                    budget=PassBudget(started, started + COUNT_SECONDS),
                )
            except Exception as e:  # noqa: BLE001 — a failed count keeps the stamps' outcome
                log.warning("collection-wide sources due not counted: %s", type(e).__name__)
                result.failed += 1
            else:
                result.due_soon, result.withheld = counted.due_soon, counted.withheld
    except leases.LeaseBusy:
        pass  # another replica's pass stamps
    if result.stamped:
        log.info("collection-wide sources given their grace deadline: %d", result.stamped)
    return result


async def _stamp_unstamped(
    budget: PassBudget, refused: Sequence[str], result: StampPass, *, worker: str
) -> None:
    """`stamp_due`'s stamps, page by page of the sources holding no deadline from
    `result.after`, one namespace at a time. Every source read moves `result.after` past
    it, whether it was stamped, failed, not due, of an org the registry refuses or of a
    namespace whose cards could not be read (counted as one failure), so a failed stamp is
    read again on the next round of the registry. `budget` is checked before each page
    read, each namespace's card read and each stamp once the pass has moved past one
    source, so every pass moves on, however slow its reads; where it stops the pass,
    `result.cut` is set. A page read that fails raises, `result.after` as far as it got."""
    grace = timedelta(days=int(settings.knowledge_collection_wide_ack_grace_days))
    start = result.after

    def spent() -> bool:
        """Whether `budget` stops the stamps here, once they moved past one source."""
        return result.after != start and budget.exhausted()

    while not spent():
        rows = await store.collection_wide_page(stamped=False, after=result.after, limit=STAMP_PAGE)
        for (org, namespace), group in itertools.groupby(rows, key=lambda s: (s.org, s.namespace)):
            if spent():
                result.cut = True
                return
            listed = list(group)
            taken = org_registry.takes_work(org, refused)
            carded = await _carded(org, namespace, listed, result) if taken else set()
            for src in listed:
                if taken and carded is not None and _due_unstamped(src, by_card=src.name in carded):
                    if spent():
                        result.cut = True
                        return
                    await _stamp_grace(src, grace, result, worker=worker)
                result.after = (src.org, src.namespace, src.name)
        if len(rows) < STAMP_PAGE:
            result.after = store.PAGE_START
            return
    result.cut = True


async def _carded(
    org: str, namespace: str, rows: Sequence[KnowledgeSource], result: StampPass
) -> set[str] | None:
    """The names of the sources assigned to a worker of `rows`, all of `namespace`, that
    hold no deadline and take no acknowledgement but for what their card may say, and
    whose card says they need one, naming mail or ignored access columns
    (`exposure.card_needs_ack`): one card read, none when no such source is there. None,
    counted as a failure into `result`, when the cards cannot be read: the namespace's
    sources are left for the next round of the registry."""
    asked = [
        src for src in rows if domain.is_assigned(src) and not src.ack_due_at and not state(src)
    ]
    if not asked:
        return set()
    try:
        cards = await catalog_store.read_ack_fields(
            org, namespace, [(s.name, s.source_id) for s in asked]
        )
    except Exception as e:  # noqa: BLE001 — one namespace's cards must not stop the others
        log.warning("collection-wide sources' cards not read: %s", type(e).__name__)
        result.failed += 1
        return None
    return {s.name for s in asked if exposure.card_needs_ack(cards.get((s.name, s.source_id)))}


async def _card_needs(src: KnowledgeSource) -> bool:
    """Whether the stored card of `src`, a source assigned to a worker read
    collection-wide, says it needs the acknowledgement, decided as `_carded` decides it
    (`exposure.card_needs_ack`: it names mail or ignored access columns). A card a later
    build wrote names mail here, where `stored_says` refuses it 503, so the stamp pass
    stamps that source rather than count it failed on every pass."""
    return exposure.card_needs_ack(await _assigned_card(src))


def _due_unstamped(src: KnowledgeSource, *, by_card: bool) -> bool:
    """Whether `src` is due an acknowledgement or a declaration with no deadline: a source
    assigned to a worker counted with what its card says (`by_card`,
    `exposure.card_needs_ack`)."""
    return not src.ack_due_at and state(src, by_card=by_card) in exposure.DUE_STATES


async def _stamp_grace(
    src: KnowledgeSource, grace: timedelta, result: StampPass, *, worker: str
) -> None:
    """Stamp `src` with its grace deadline under its namespace's sources lease, once read
    again there and found still due with no deadline, counted into `result` as stamped,
    or as failed when the stamp fails; one removed, replaced, stamped or acknowledged
    since is left as it is."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    set_worker_identity(worker, org=src.org, namespace=src.namespace)
    # The worker's identity retags what follows; the stamps keep their own tag.
    set_query_tag(STAMP_TAG)
    try:
        async with source_ops.sources_lease(src.org, src.namespace):
            fresh = await _held_now(src)
            if fresh is None:
                return
            if not _due_unstamped(fresh, by_card=await _card_needs(fresh)):
                return
            due = (utc_now() + grace).isoformat(timespec="microseconds")
            await _write(exposure.with_ack(fresh, due=due))
    except Exception as e:  # noqa: BLE001 — one source's stamp must not stop the others
        log.warning("collection-wide source not stamped: %s", type(e).__name__)
        result.failed += 1
        return
    result.stamped += 1


async def count_due(
    refused: Collection[str],
    *,
    alert_days: int,
    budget: PassBudget | None = None,
    pages: int | None = None,
    ch: Any = None,
) -> DueCount:
    """Of the sources holding a deadline, in the orgs `refused` leaves in
    (`org_registry.takes_work`), those due within `alert_days` of it and those past it
    (`exposure.due_counts`), read a page at a time until the registry ends, `budget` is
    spent or `pages` were read (`DueCount.more` when a bound stopped it). The stamp pass's
    metric and `loom doctor`, on its own client `ch`, count the same way."""
    now = utc_now()
    soon = now + timedelta(days=alert_days)
    found = DueCount()
    after, read = store.PAGE_START, 0
    while True:
        rows = await store.collection_wide_page(stamped=True, after=after, limit=STAMP_PAGE, ch=ch)
        read += 1
        taken = (src for src in rows if org_registry.takes_work(src.org, refused))
        due_soon, withheld = exposure.due_counts(taken, now=now, soon=soon)
        found.due_soon += due_soon
        found.withheld += withheld
        if len(rows) < STAMP_PAGE:
            return found
        if read == pages or (budget is not None and budget.exhausted()):
            found.more = True
            return found
        after = (rows[-1].org, rows[-1].namespace, rows[-1].name)


__all__ = [
    "ADD_PATH_GATES",
    "ASSIGN_PATH_GATES",
    "COUNT_SECONDS",
    "FLEET_UNREAD",
    "STAMP_LEASE",
    "STAMP_TAG",
    "AckDue",
    "CardSays",
    "DueCount",
    "GrantRenewal",
    "Preview",
    "Registered",
    "Stale",
    "StampPass",
    "Widening",
    "ack_fields",
    "acknowledge",
    "add_paths",
    "assign_paths",
    "card_says",
    "count_due",
    "countable",
    "declared",
    "exposure_of",
    "grant_hash",
    "keeping",
    "needs",
    "outgrown",
    "preview",
    "ready_paths",
    "recheck",
    "regrown",
    "register",
    "renew_for_grant",
    "renewal_hash",
    "require_rights_target",
    "stamp_by_namespace",
    "stamp_due",
    "stamp_mailboxes",
    "stamp_widened",
    "stamp_written",
    "state",
    "stored_due",
    "stored_says",
    "table_reported",
    "update_answer",
    "widened_by",
    "wire_exposure",
    "wire_paths",
    "withheld",
]
