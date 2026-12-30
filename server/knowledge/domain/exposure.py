"""What a source exposes to every reader of its collection, and when a person must
acknowledge it before the source's copies are read collection-wide. Pure: no I/O.

A source whose upstream could restrict its items per reader, read collection-wide, shows
every copy to every reader of its collection. A person acknowledges that once: the dry run
answers what the source exposes (`Exposure`, from the kind's own read or `stored_exposure`)
and the readers who would read it, and `ack_hash` binds both, so a confirmation after the
roots or the readers changed is refused, while a page added under a known root is not. A
worker, push or table source declares instead whether its upstream restricts items at all
(`upstream_rights`), and acknowledges only when it says `per_item` or its card says it
reads past per-item rights (`card_needs_ack`): it carries mail, whose mailboxes are its
roots (`mailbox_exposure`), or its table profile ignores the access columns. A source
running a mapped spec declares nothing and always acknowledges.

A source that takes an acknowledgement or a declaration it lacks is due (`ack_state`). Its
deadline is its stored `ack_due_at`: before it the source serves, from it the source is
withheld, and a deadline that does not parse withholds at once. A due source with no
deadline yet serves until one is stamped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, Literal

from server.core.datetimes import as_aware_utc
from server.core.hashing import sha256_text
from server.knowledge.domain import kinds
from server.knowledge.domain.assigned_source import runs_mapped_spec, with_ack_options
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.base import Exposure, ExposureRoot, Support, exposure_of
from server.knowledge.domain.mail_guard import member_report
from server.knowledge.domain.source_contract import Word
from server.knowledge.domain.sources import (
    MIRROR_ACCESS,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    has_private_containers,
    is_assigned,
    json_object,
    private_access,
    served,
    stored_items,
)

# The migration whose build first keeps a source's acknowledgement, declaration and due
# stamp (`sources.COLLECTION_WIDE_ACK`), refuses a person's registration that lacks a
# needed one, and renews or stamps an acknowledged source on a grant that widens it.
COLLECTION_WIDE_ACK_MIGRATION: Final = 514

# `upstream_rights`: whether a worker, push or table source's upstream restricts items per
# reader (`per_item`, so its copies read collection-wide need an acknowledgement) or not
# (`none`).
PER_ITEM_RIGHTS: Final = "per_item"
NO_RIGHTS: Final = "none"
RIGHTS: Final = (PER_ITEM_RIGHTS, NO_RIGHTS)
# A source card's `acl_columns`: what the table profile its worker last reported does with
# the access columns its table holds. `use` reads them, '' is none reported yet; any other
# value (`ignore`, or one a later build writes) reads none of them, so every reader of the
# collection reads every row whatever access its upstream gives it.
HONOURED_ACL: Final = frozenset({"", "use"})

# The roots an acknowledgement keeps of the exposure it was given for, the largest first;
# the rest are counted.
SUMMARY_ROOTS: Final = 20  # not a setting: what the source card shows of a stored one

# A source's acknowledgement state (`ack_state`): `ok`; due an acknowledgement or a
# declaration it lacks, serving until its deadline; or `withheld` from it on.
State = Literal["ok", "ack_due", "declaration_due", "withheld"]
DUE_STATES: Final = frozenset({"ack_due", "declaration_due"})
# The capability cell of a kind whose content is meant for the whole namespace.
_WHOLE_NAMESPACE: Final = "-"


def ack_hash(exposure: Exposure, reader_count: int) -> str:
    """What a confirmation of an acknowledgement must send: the SHA-256 over what the
    exposure hashes (`Exposure.hash_parts`) and the reader count. Neither depends on the
    permission path, so one dry run serves a pick of any path it offered."""
    return sha256_text("\n".join((*exposure.hash_parts(), f"readers:{reader_count}")))


def caps_of(kind: str) -> Mapping[Word, Support]:
    """The capability cells of `kind`; none for a kind the registry does not declare."""
    spec = kinds.spec(kind)
    return spec.capabilities if spec is not None else {}


def needs_declaration(src: KnowledgeSource) -> bool:
    """Whether `src` must declare `upstream_rights`: a source assigned to a worker whose
    copies every reader of the namespace reads, with no declaration stored, unless it runs
    a mapped spec, which needs the acknowledgement whatever it would declare."""
    return (
        is_assigned(src)
        and src.access == NAMESPACE_ACCESS
        and not src.upstream_rights
        and not runs_mapped_spec(src)
    )


def needs_ack(src: KnowledgeSource, caps: Mapping[Word, Support], *, by_card: bool = False) -> bool:
    """Whether `src`, as it stands, needs a person's acknowledgement before its copies are
    read collection-wide. A source read per item or observed never does, nor one read
    under its owner's account or a crawl. A source assigned to a worker does when it runs
    a mapped spec, declared `per_item` rights, or its card says it reads past per-item
    rights (`by_card`: it names mail or ignored access columns, `card_needs_ack`). A
    native source holding its own credential does when its kind's `document_permissions`
    cell (`caps`) says its upstream can restrict items, unless it reads only what the
    upstream shows the whole workspace: a chat or tracker source with no private
    container, or a code-host source no person attested private repositories for, which
    reads public ones alone."""
    if src.access in MIRROR_ACCESS:
        return False
    if is_assigned(src):
        return (
            src.upstream_rights.get("value") == PER_ITEM_RIGHTS or by_card or runs_mapped_spec(src)
        )
    if not served(src) or caps.get("document_permissions", _WHOLE_NAMESPACE) == _WHOLE_NAMESPACE:
        return False
    if has_private_containers(src.kind):
        return private_access(src.kind, src.kind_options) == NAMESPACE_ACCESS
    if src.kind == github.SPEC.kind:
        return github.attested(src.kind_options)
    return True


def takes_ack(src: KnowledgeSource, caps: Mapping[Word, Support], *, by_card: bool = False) -> bool:
    """Whether `src`, as its stored row says, takes the acknowledgement: read
    collection-wide, a native source while its kind (`caps`) and options need one
    (`needs_ack`), a source assigned to a worker while it needs one (`needs_ack`, its
    card's say in `by_card`), or it holds an acknowledgement or a due stamp: a caller that
    did not read the card still finds a source a registration or a turn stored due for
    what its card says, and an assignment or a declaration that ends its need clears what
    it holds."""
    if src.access != NAMESPACE_ACCESS:
        return False
    if is_assigned(src):
        return needs_ack(src, caps, by_card=by_card) or bool(
            src.collection_wide_ack or src.ack_due_at
        )
    return needs_ack(src, caps)


def due_at(stored: str) -> datetime | None:
    """A stored `ack_due_at` as an aware UTC time, a time with no offset read as UTC; None
    for one that does not parse."""
    try:
        return as_aware_utc(datetime.fromisoformat(stored))
    except ValueError:
        return None


def past_due(stored: str, now: datetime) -> bool:
    """Whether the deadline `stored` has come at `now`: a deadline that does not parse
    has."""
    at = due_at(stored)
    return at is None or at <= now


def ack_state(
    src: KnowledgeSource, caps: Mapping[Word, Support], *, by_card: bool = False, now: datetime
) -> State | None:
    """The acknowledgement state of `src` at `now`, from its stored options alone:
    `declaration_due` while a source assigned to a worker lacks its declaration, `ok`
    while it holds the acknowledgement it takes (`takes_ack`) and no stamp since, and
    `ack_due` while it lacks one or was stamped; a due source past its `ack_due_at` is
    `withheld`. None for a source that takes neither."""
    if needs_declaration(src):
        state: State = "declaration_due"
    elif not takes_ack(src, caps, by_card=by_card):
        return None
    elif src.collection_wide_ack.get("at") and not src.ack_due_at:
        return "ok"
    else:
        state = "ack_due"
    if src.ack_due_at and past_due(src.ack_due_at, now):
        return "withheld"
    return state


def due_counts(
    sources: Iterable[KnowledgeSource], *, now: datetime, soon: datetime
) -> tuple[int, int]:
    """Of `sources`, those due an acknowledgement or a declaration whose deadline comes
    before `soon`, and those withheld past it at `now` (`ack_state`): what the stamp pass's
    metric and `loom doctor` count. A due source with no deadline is neither."""
    due_soon = withheld = 0
    for src in sources:
        state = ack_state(src, caps_of(src.kind), now=now)
        if state == "withheld":
            withheld += 1
        elif state in DUE_STATES and (due_at(src.ack_due_at) or soon) < soon:
            due_soon += 1
    return due_soon, withheld


def names_mail(mail: Any) -> bool:
    """Whether a source card's `mail` column, as stored or as an assignment writes it,
    names mail."""
    return bool(json_object(mail) if isinstance(mail, str) else mail)


def ignores_acl(acl_columns: Any) -> bool:
    """Whether a source card's `acl_columns` records a table profile that reads none of
    its table's access columns: any value but `use` or none (`HONOURED_ACL`), a value this
    build does not know included."""
    return str(acl_columns or "") not in HONOURED_ACL


def card_needs_ack(card: Mapping[str, Any] | None) -> bool:
    """Whether a source card says its source, assigned to a worker and read
    collection-wide, needs the acknowledgement: it names mail, or the table profile its
    worker last reported ignores the table's access columns (`ignores_acl`). No card says
    nothing."""
    if card is None:
        return False
    return names_mail(card.get("mail")) or ignores_acl(card.get("acl_columns"))


def item_roots(items: Sequence[Mapping[str, Any]]) -> list[ExposureRoot]:
    """The roots a source's items name, each a container titled as the item names it, its
    pages not counted: a kind with no exposure read of its own."""
    roots: dict[str, ExposureRoot] = {}
    for item in items:
        root_id = str(item.get("id") or item.get("url") or item.get("type") or "")
        if root_id and root_id not in roots:
            title = str(item.get("name") or item.get("title") or "")
            roots[root_id] = ExposureRoot(root_id, title, "container", None)
    return list(roots.values())


def source_roots(src: KnowledgeSource) -> list[ExposureRoot]:
    """The roots `src`'s items name (`item_roots`): a source assigned to a worker keeps its
    items in its history row, any other in its items."""
    history = src.worker_history
    if is_assigned(src) and history is not None:
        return item_roots(stored_items(history.items_json))
    return item_roots(src.items)


def root_ids(src: KnowledgeSource, mailboxes: Sequence[str] = ()) -> set[str]:
    """The ids of the roots `src` exposes: a mail source's `mailboxes`, as its card names
    them (`mailbox_exposure`), any other's its items' (`source_roots`)."""
    return set(mailboxes) if mailboxes else {r.id for r in source_roots(src)}


def adds_root(
    held: KnowledgeSource,
    row: KnowledgeSource,
    *,
    held_mailboxes: Sequence[str] = (),
    mailboxes: Sequence[str] = (),
) -> bool:
    """Whether `row`, a change of `held`, names a root `held` does not (`root_ids`, a mail
    source's mailboxes before and after the change): what it exposes grew past what an
    acknowledgement of `held` covered. A removed root only narrows it."""
    return bool(root_ids(row, mailboxes) - root_ids(held, held_mailboxes))


def mailbox_exposure(
    mailboxes: Sequence[str],
    entries: Mapping[str, Mapping[str, Any]],
    threads: Mapping[str, int] | None,
) -> Exposure:
    """What a mail source exposes: each of its `mailboxes` a root, with the members its
    worker last reported in a complete listing of it (`entries`, the sync state's mailbox
    entries; None before one) and the threads the source holds that name it (`threads`,
    by the mailbox a thread's copy names; None when not counted). A thread that names none
    of them, received only by Bcc or through an alias (key ''), or from a mailbox the
    card no longer names, is counted under no root (`other`). Complete, since the
    mailboxes are the source's own; no mailbox is reported narrower, since a provider
    tells no one else who opens it."""
    held = threads or {}
    roots = [
        ExposureRoot(
            address,
            "",
            "mailbox",
            None if threads is None else held.get(address, 0),
            members=_members(entries.get(address)),
        )
        for address in mailboxes
    ]
    named = set(mailboxes)
    other = sum(n for address, n in held.items() if address not in named)
    counted = sum(r.items or 0 for r in roots) + other
    return exposure_of(roots, other=other, counted=counted, complete=True, every_root=True)


def _members(entry: Mapping[str, Any] | None) -> int | None:
    """A mailbox's member count from its latest report, when that listing was complete;
    None otherwise."""
    report = member_report(entry)
    return report.count if report is not None else None


def stored_exposure(roots: Iterable[ExposureRoot], *, counted: int) -> Exposure:
    """What a source exposes from its scope `roots` and the `counted` copies it stores:
    every root named, none of the pages placed under one, and complete, since the roots
    are the source's own."""
    listed = list(roots)
    return exposure_of(listed, other=counted, counted=counted, complete=True, every_root=True)


def summary(exposure: Exposure) -> dict[str, Any]:
    """What an acknowledgement keeps of the exposure it was given for: the first
    SUMMARY_ROOTS roots with their titles and counts (a mailbox's members included), and
    the counts of the rest. No title of an item under a root, nor any member's address."""
    shown = exposure.roots[:SUMMARY_ROOTS]
    return {
        "roots": [
            {"id": r.id, "title": r.title, "kind": r.kind, "items": r.items, "members": r.members}
            for r in shown
        ],
        "more_roots": exposure.more_roots + len(exposure.roots) - len(shown),
        "other": exposure.other,
        "counted": exposure.counted,
        "narrower": exposure.narrower,
    }


def ack_record(
    at: str, reader_count: int, preview_sha256: str, exposure: Exposure
) -> dict[str, Any]:
    """The acknowledgement a source stores: when it was given, the readers it counted, the
    hash it confirmed and the exposure summary. It names no person: the governance journal's
    record of the write names who gave it, so no source option needs a person erasure."""
    return {
        "at": at,
        "reader_count": reader_count,
        "preview_sha256": preview_sha256,
        "exposure": summary(exposure),
    }


def with_ack(
    src: KnowledgeSource,
    *,
    ack: Mapping[str, Any] | None = None,
    rights: Mapping[str, Any] | None = None,
    due: str | None = None,
) -> KnowledgeSource:
    """`src` with the acknowledgement, declaration and due stamp sent set (None keeps the
    stored one, '' and {} clear it), in its fields and, for a source assigned to a worker,
    in its history options."""
    row = replace(
        src,
        collection_wide_ack=src.collection_wide_ack if ack is None else dict(ack),
        upstream_rights=src.upstream_rights if rights is None else dict(rights),
        ack_due_at=src.ack_due_at if due is None else due,
    )
    return with_ack_options(row) if is_assigned(row) else row


__all__ = [
    "COLLECTION_WIDE_ACK_MIGRATION",
    "DUE_STATES",
    "HONOURED_ACL",
    "NO_RIGHTS",
    "PER_ITEM_RIGHTS",
    "RIGHTS",
    "SUMMARY_ROOTS",
    "State",
    "ack_hash",
    "ack_record",
    "ack_state",
    "adds_root",
    "caps_of",
    "card_needs_ack",
    "due_at",
    "due_counts",
    "ignores_acl",
    "item_roots",
    "mailbox_exposure",
    "names_mail",
    "needs_ack",
    "needs_declaration",
    "past_due",
    "root_ids",
    "source_roots",
    "stored_exposure",
    "summary",
    "takes_ack",
    "with_ack",
]
