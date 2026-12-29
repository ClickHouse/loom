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
and assignments are stored due and grants are neither checked nor stamped; while which
builds serve cannot be read, a call that would ask is refused (`keeping`).
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final, Literal

from server.auth import machines
from server.auth.aliases import canonical_subject
from server.auth.bot_flags import is_person_subject
from server.core import instances
from server.core.ch import get_client, sequential_reads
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
    document_rules,
    mail_access,
    mail_guard,
    mirror_readiness,
    source_gates,
    source_probes,
)
from server.knowledge.domain import exposure, kinds
from server.knowledge.domain import sources as domain
from server.knowledge.domain.exposure import COLLECTION_WIDE_ACK_MIGRATION
from server.knowledge.domain.kinds import Exposure, PathOffer, Support
from server.knowledge.domain.mail_guard import MailConfig, named_mailboxes
from server.knowledge.domain.source_contract import Word
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store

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


def caps_of(kind: str) -> Mapping[Word, Support]:
    """The capability cells of `kind`; none for a kind the registry does not declare."""
    spec = kinds.spec(kind)
    return spec.capabilities if spec is not None else {}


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
        needs = exposure.needs_ack(collection, caps_of(src.kind))
        offers = [PathOffer("namespace", needs_ack=needs)]
    if (
        mirrors_on
        and domain.mirror_capable(src.kind)
        and all(o.access != domain.MIRRORED_ACCESS for o in offers)
    ):
        offers.append(PathOffer("mirrored", needs_ack=False, word="document_permissions"))
    return await ready_paths(offers, ADD_PATH_GATES)


async def assign_paths(row: KnowledgeSource, *, mail: bool, mirrors_on: bool) -> list[PathOffer]:
    """The Who reads offers of the assignment `row`: `namespace`, needing the
    acknowledgement when its declaration or its mail says so, and `mirrored` while
    mirrored sources are on (`mirrors_on`), once every live process stores access lists."""
    collection = replace(row, access=domain.NAMESPACE_ACCESS)
    offers = [PathOffer("namespace", exposure.needs_ack(collection, {}, mail=mail))]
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
    (`exposure.stored_exposure`)."""
    if mailboxes:
        return await mail_access.exposure(src, mailboxes, adding=adding)
    read = _exposure_reader(src)
    if read is not None and credential:
        from server.knowledge.app import sources as source_ops  # it imports this module

        with source_ops.store_refusals():
            return await read(src, credential, adding)
    counted = 0
    if not adding and domain.is_assigned(src) and src.access == domain.NAMESPACE_ACCESS:
        with sequential_reads():
            counted = await store.count_assigned_copies(src.org, src.namespace, src.source_id)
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
    another hash (409 preview_changed). Any other call, and before that any call without
    that hash, stores the source due (`ack_due_at`), which `applied` names."""
    if not needs and not declaration_missing:
        return Registered(src, [])
    person = document_rules.person_over_http()
    if declaration_missing:
        if person and await keeping():
            raise ValidationError(
                "upstream_rights: declare whether this source's upstream restricts items per "
                "reader (`per_item`) or not (`none`) before every reader of the namespace "
                "reads its copies",
                reason="upstream_rights_missing",
                field="upstream_rights",
            )
        return _due(src, "upstream_rights", None, "declaration_due")
    if sent is None or not person:
        if person and await keeping():
            raise _acknowledgement_required()
        return _due(src, "collection_wide_ack", sent, "acknowledgement_due")
    now = await preview(src, credential=credential, adding=True, mailboxes=mailboxes)
    try:
        widening.require_preview(sent, now.ack_hash, needs="")
    except PreconditionFailedError:
        if await keeping():
            raise
        return _due(src, "collection_wide_ack", sent, "acknowledgement_due")
    record = exposure.ack_record(_now(), now.readers.count, sent, now.exposure)
    return Registered(exposure.with_ack(src, ack=record, due=""), [], acknowledged=True)


def _due(src: KnowledgeSource, field: str, sent: str | None, reason: str) -> Registered:
    """`src` stored with its acknowledgement due, `applied` naming `field` for `reason`."""
    applied = Applied(field=field, requested=sent, served=None, reason=reason)
    return Registered(exposure.with_ack(src, due=_now()), [applied])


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
    mail = await stored_mail(row)
    if not needs(row, mail=mail is not None):
        return None
    found = await preview(
        row, credential=_credential(row), adding=False, mailboxes=named_mailboxes(mail)
    )
    return found.answer()


def require_rights_target(src: KnowledgeSource, rights: str | None) -> None:
    """422 unless `rights`, when sent, declares a source assigned to a worker: a native
    kind's rights come from its capability record."""
    if rights is not None and not domain.is_assigned(src):
        raise BadConfigError(
            "upstream_rights applies to a source assigned to a worker", reason="upstream_rights"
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
    acknowledgements (422 acknowledgement_required), and before that stores it due. A mail
    source's card is read again under the lease too, since its mailboxes are what it
    exposes."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    document_rules.require_person("collection_wide_ack")
    seen = declared(src, rights)
    seen_mail = await stored_mail(seen) if sent is not None else None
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
        mail = await stored_mail(row)
        need = needs(row, mail=mail is not None)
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
        elif not row.collection_wide_ack.get("at"):
            if await keeping():
                raise _acknowledgement_required()
            row = row if row.ack_due_at else exposure.with_ack(row, due=_now())
        if ack_fields(row) != ack_fields(fresh):
            await _write(row)
    await recheck(row)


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


def regrown(
    held: KnowledgeSource,
    row: KnowledgeSource,
    *,
    held_mailboxes: Sequence[str] = (),
    mailboxes: Sequence[str] = (),
) -> KnowledgeSource:
    """`row`, an update of `held`, stamped due when it outgrew its acknowledgement
    (`outgrown`) and is not due already: an update takes no acknowledgement beside another
    change, so the source card's Renew acknowledges what it exposes now."""
    if row.ack_due_at or not outgrown(
        held, row, held_mailboxes=held_mailboxes, mailboxes=mailboxes
    ):
        return row
    return exposure.with_ack(row, due=_now())


async def stamp_mailboxes(
    src: KnowledgeSource, before: MailConfig | None, after: MailConfig
) -> None:
    """Before a card write that changes the mail fields of `src` from `before` to `after`,
    under the sources lease its caller holds: stamp it due when the write names a mailbox
    its acknowledgement does not cover (`regrown`). First, as an assignment stores its due
    row before its card: a card write that fails after the stamp leaves the source due,
    never one whose card names a mailbox no acknowledgement covers."""
    row = regrown(src, src, held_mailboxes=named_mailboxes(before), mailboxes=after.mailboxes)
    if row is not src:
        await _write(row)


def declared(src: KnowledgeSource, rights: str | None) -> KnowledgeSource:
    """`src` with the upstream rights declaration `rights` made now; as it stands when none
    was sent or it holds that one already."""
    if rights is None or src.upstream_rights.get("value") == rights:
        return src
    return exposure.with_ack(src, rights={"value": rights, "at": _now()})


def needs(src: KnowledgeSource, *, mail: bool = False) -> bool:
    """Whether `src` as it stands needs the acknowledgement (`exposure.needs_ack`); a
    source assigned to a worker with `mail` when its card names mail."""
    return exposure.needs_ack(src, caps_of(src.kind), mail=mail)


async def stored_mail(src: KnowledgeSource) -> MailConfig | None:
    """The mail fields the stored card of `src`, a source assigned to a worker read
    collection-wide, names (`mail_guard.stored_config`, 503 for a card a later build
    wrote); None for a card that names none, and for any other source."""
    if not domain.is_assigned(src) or src.access != domain.NAMESPACE_ACCESS:
        return None
    from server.knowledge.app import catalog_admin  # it imports the sources module

    card = await catalog_admin.stored_card(src)
    return mail_guard.stored_config(card["mail"]) if card is not None else None


def takes_ack(src: KnowledgeSource, *, mail: bool = False) -> bool:
    """Whether `src`, as its stored row says, takes the acknowledgement: read
    collection-wide, a native source while its kind and options need one (`needs`), a
    source assigned to a worker while it declares per-item rights, its card names `mail`,
    or it holds an acknowledgement or a due stamp. A caller that did not read the card
    still finds a source a registration stored due for its mail, and an assignment or a
    declaration that ends its need clears what it holds."""
    if src.access != domain.NAMESPACE_ACCESS:
        return False
    if domain.is_assigned(src):
        return needs(src, mail=mail) or bool(src.collection_wide_ack) or bool(src.ack_due_at)
    return needs(src)


def card_state(src: KnowledgeSource, *, mail: bool = False) -> exposure.State | None:
    """The acknowledgement state `access_rule` answers for `src`, a source assigned to a
    worker counted with its card's `mail`: `declaration_due` while such a source lacks its
    declaration; `ok` while it holds the acknowledgement it takes and no grant stamped it
    due since; `ack_due` while it takes one it lacks or a grant stamped; None for a source
    that takes none."""
    if exposure.needs_declaration(src):
        return "declaration_due"
    if not takes_ack(src, mail=mail):
        return None
    return "ok" if src.collection_wide_ack.get("at") and not src.ack_due_at else "ack_due"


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
    kept = [s for s in held if s.collection_wide_ack.get("at") and takes_ack(s)]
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
    grant's own stamp finds it instead. The journal's record of the write names the
    person who confirmed the grant."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    at = _now()
    renewed, written = [], []
    for ns, org, listed in _by_namespace(stale):
        async with source_ops.sources_lease(org, ns):
            for s in listed:
                fresh = await _held_now(s.src)
                if fresh is None or ack_fields(fresh) != ack_fields(s.src) or not takes_ack(fresh):
                    continue
                record = {
                    **fresh.collection_wide_ack,
                    "at": at,
                    "reader_count": s.reader_count_after,
                    "preview_sha256": renewal_hash(s),
                }
                row = exposure.with_ack(fresh, ack=record, due="")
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
    """Stamp each of `stale` due under its namespace's sources lease, and answer them: a
    source removed or replaced since holds nothing to stamp."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    due = []
    for ns, org, listed in _by_namespace(stale):
        async with source_ops.sources_lease(org, ns):
            for s in listed:
                fresh = await _held_now(s.src)
                if fresh is None:
                    continue
                if not fresh.ack_due_at:
                    await _write(exposure.with_ack(fresh, due=_now()))
                due.append(AckDue(ns, s.src.name, s.reader_count, s.reader_count_after))
    if due:
        log.info("collection-wide sources stamped due: %d", len(due))
    return due


__all__ = [
    "ADD_PATH_GATES",
    "ASSIGN_PATH_GATES",
    "FLEET_UNREAD",
    "AckDue",
    "GrantRenewal",
    "Preview",
    "Registered",
    "Stale",
    "Widening",
    "ack_fields",
    "acknowledge",
    "add_paths",
    "assign_paths",
    "caps_of",
    "card_state",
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
    "stamp_mailboxes",
    "stamp_widened",
    "stamp_written",
    "stored_mail",
    "takes_ack",
    "update_answer",
    "widened_by",
    "wire_exposure",
    "wire_paths",
]
