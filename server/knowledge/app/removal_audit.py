"""The audit rows of document removals: one per document removed for privacy, deferred
by a legal hold, or purged. A row names the document by a keyed hash of its address
(`address_hmac`), never by its title, address, upstream id or an unkeyed hash of its
address, so the trail outlives the document without holding what was removed or a value
a reader can confirm a guessed address against, and names how the removal was decided
where its record does."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import namespace_labels
from server.core import label_scope
from server.core.errors import BadConfigError
from server.identity.app.restricted_access import administered_namespaces
from server.identity.domain.label_settings_audit import names_an_admin
from server.knowledge.domain.removal_request import names_an_address, requester_of
from server.knowledge.domain.removals import (
    COUNTING_EVENTS,
    ONE_DOCUMENT_EVENTS,
    Removal,
    counts_mirror_copies,
    decision_subject,
)
from server.observability import audit

PURGED = "knowledge.document.purged"
REMOVED = "knowledge.document.removed"
DEFERRED = "knowledge.document.deferred"


# The label of the keyed hash a removal's audit row holds a requester's email address as
# (`audit.keyed`): a protocol constant, since another label gives every stored row another
# value.
REQUESTER_AUDIT_LABEL = b"removal-requester-audit"
# The label of the keyed hash an audit row names a document's address by (`address_hmac`):
# a protocol constant, since another label gives every stored row another value and a
# document check then matches no row written before.
DOCUMENT_AUDIT_LABEL = b"document-audit"


def address_sha256(source_uri: str) -> str:
    """sha256 of the UTF-8 address as stored: case-sensitive, never normalized here. The
    key the stores hold a document's records by; an audit row, which every reader of its
    namespace reads, names the address by `address_hmac` instead."""
    return hashlib.sha256(source_uri.encode("utf-8")).hexdigest()


def address_hmac(org: str, namespace: str, source_uri: str) -> str:
    """The keyed hash an audit row names the document at `source_uri` in `namespace` by:
    `sha256_hmac` of its `address_sha256`, never a hash a reader of the log can compute
    from a guessed address. A namespace admin's document check and whoever may change a
    source's exclusion list make the server hash an address they choose, so the value
    binds the org and the namespace the row is filed under: a guess hashed in one
    namespace matches no row of another."""
    return sha256_hmac(org, namespace, address_sha256(source_uri))


async def copies_audited(org: str, namespace: str, uris: Sequence[str]) -> dict[str, Any]:
    """What a `knowledge.delete` row of retired copies of a source assigned to a worker
    subject in `namespace`, at `uris`, says of them: how many (`documents`) and the keyed
    hash of each address (`address_hmacs`), which a document check matches. Such a copy is
    stored under its upload's label, which can carry a removal entry, and every reader of
    the namespace reads the row, whose scopes its writer does not hold: wherever the org
    may hold a labelled row the count is null and no hash is named, as a removal for
    good's own row withholds its count. Decided by the org's label state as
    `namespace_labels` reads it in any process, the workers child among them, which
    installs no label scope loader, and never by the copies `uris` names."""
    if await namespace_labels.may_hold_labelled_rows(org):
        return {"documents": None}
    return documents_counted(org, namespace, uris)


async def counts_served(org: str, rows: Sequence[tuple[str, str]]) -> list[bool]:
    """For each (event type, namespace) of `rows`, whether its audit row is answered with
    what it counts and names of the namespace's documents (`removals.COUNTING_EVENTS`):
    only where the caller's label scope of that namespace leaves none of its rows out, so
    it holds every removal entry a document there can carry. A row an earlier build wrote,
    one written where the org held no labelled row, and a purge's receipt, which every
    build writes with its counts, may count or name a document the caller is not served.
    Decided by the scope of the row's namespace alone, one scope of the namespaces of such
    rows; True for a row of any other event, and no scope read without one. A scope whose
    removals were not read leaves rows out (`summary_unread`), so it answers False."""
    return await _scope_whole(org, rows, COUNTING_EVENTS)


async def documents_served(org: str, rows: Sequence[tuple[str, str]]) -> list[bool]:
    """For each (event type, namespace) of `rows`, whether its audit row is served at all:
    a row that names one document of its namespace by its keyed hash
    (`removals.ONE_DOCUMENT_EVENTS`) only where the caller's label scope of that namespace
    leaves none of its rows out, since the row names no label while the document may carry
    a removal entry the caller does not hold, and its existence, its hash and the number of
    such rows would tell of that document. Decided by the scope of the row's namespace
    alone, one scope of the namespaces of such rows, as `counts_served` decides; True for a
    row of any other event, and no scope read without one; False where the scope's
    removals were not read (`summary_unread`). Every reader that leaves out the rows its
    label scope does not admit applies it beside that filter (`audit_pages.served`, the
    erasure export's `_label_served`) but `audit.mirror_purges`, whose mirror rows no
    label scope decides (`audit_pages.label_served`). The answers of `audit.list` and of
    the erasure export take it again for the rows they serve (`answer_shown`), so the
    scope notes on the request what it let in (`namespace_labels._note_taken`); the
    snapshot tail and a request's audit chain answer through `audit_label.answered`
    alone."""
    return await _scope_whole(org, rows, ONE_DOCUMENT_EVENTS)


class Shown(NamedTuple):
    """What an audit answer shows of one served row (`caller_audit_subject`)."""

    # What it counts and names of its namespace's documents.
    counts: bool
    # The admins a label settings change names.
    admins: bool


async def answer_shown(
    org: str, rows: Sequence[tuple[str, str, str]], *, documents: bool = True
) -> list[Shown]:
    """For each (event type, namespace, stored subject) of the audit rows an answer
    serves, what it shows of the row (`Shown`): its counts where `counts_served` answers
    them, and for a purge's receipt that may count a copy in the namespace's mirror
    (`removals.counts_mirror_copies`) only to an admin of the namespace besides; the
    admins a label settings change names only to such an admin. One admin check a
    namespace of the rows that need one (`administered_namespaces`), which withholds
    where it cannot be made. The rows of one document a page served passed
    `documents_served` there (`documents`); their scopes are taken again here, outside
    the page's decision, so each notes on the request what it let in."""
    mirrored = [counts_mirror_copies(event, subject) for event, _, subject in rows]
    admin_of = await administered_namespaces(
        org,
        (
            ns
            for (event, ns, subject), mirror in zip(rows, mirrored, strict=True)
            if mirror or names_an_admin(event, subject)
        ),
    )
    named = [(event, ns) for event, ns, _ in rows]
    counted = await counts_served(org, named)
    if documents:
        await documents_served(org, named)
    return [
        Shown(counts=whole and (not mirror or ns in admin_of), admins=ns in admin_of)
        for (_, ns, _), whole, mirror in zip(rows, counted, mirrored, strict=True)
    ]


async def _scope_whole(
    org: str, rows: Sequence[tuple[str, str]], events: frozenset[str]
) -> list[bool]:
    """For each (event type, namespace) of `rows`, False for a row of `events` whose
    namespace the caller's label scope leaves a row out of (`LabelScope.leaves_out`); one
    scope of the namespaces of such rows, none read without one."""
    decided = sorted({ns for event, ns in rows if event in events})
    if not decided:
        return [True] * len(rows)
    held = await label_scope.scope(org, decided)
    return [event not in events or not held.leaves_out(ns) for event, ns in rows]


def documents_counted(org: str, namespace: str, uris: Sequence[str]) -> dict[str, Any]:
    """How many documents a `knowledge.delete` row of `uris` in `namespace` retired, and
    the keyed hash of each address (`address_hmacs`)."""
    return {
        "documents": len(uris),
        "address_hmacs": [address_hmac(org, namespace, uri) for uri in uris],
    }


def sha256_hmac(org: str, namespace: str, sha256: str) -> str:
    """The keyed hash of the address whose `address_sha256` is `sha256`: the hex
    HMAC-SHA-256 of the compact JSON `[org, namespace, sha256]` under the key `audit.keyed`
    derives from the root secret and the label `document-audit`. Over the sha256, not the
    address, so a row an earlier build wrote, which holds the sha256, gives the keyed hash
    of its document with no other read."""
    return _scoped_hmac(DOCUMENT_AUDIT_LABEL, org, namespace, sha256)


def requester_hmac(org: str, namespace: str, address: str) -> str:
    """The keyed hash a removal's audit row holds a requester's email address as: the hex
    HMAC-SHA-256 of the compact JSON `[org, namespace, address]`, the address case-folded
    as the requester is stored, under the key `audit.keyed` derives from the root secret
    and the label `removal-requester-audit`. Any viewer of the namespace reads the row and
    it outlives the requester's erasure, so an unkeyed hash would confirm a guessed
    address; no reader compares it. The namespace is in the hashed value because only a
    caller who may change a source there makes the server hash a chosen address in it:
    whoever may change a source's exclusion list, by an exclusion that changes nothing,
    and a namespace admin, by a `knowledge.source.set_rules` dry run, each writing a row
    that names them. A guess hashed in one namespace matches no row of another, so one
    requester's rows in two namespaces hold two values."""
    return _scoped_hmac(REQUESTER_AUDIT_LABEL, org, namespace, address)


def _scoped_hmac(label: bytes, org: str, namespace: str, value: str) -> str:
    """The hex HMAC-SHA-256 of the compact JSON `[org, namespace, value]` under the key
    `audit.keyed` derives from the root secret and `label`."""
    scoped = json.dumps([org, namespace, value], separators=(",", ":"), ensure_ascii=False)
    return audit.keyed(label, scoped)


def audit_requester(org: str, namespace: str, given: str) -> dict[str, Any]:
    """How an audit row names the requester a call sent: a principal as stored
    (case-folded), an email address as `{"hmac"}` (`requester_hmac`). {} when none was
    sent, since the caller asked and the row's actor names them, and for a refused
    requester, whose call wrote nothing."""
    try:
        requester = requester_of(given, "")
    except BadConfigError:
        return {}
    if not requester:
        return {}
    if names_an_address(requester):
        return {"requester": {"hmac": requester_hmac(org, namespace, requester)}}
    return {"requester": requester}


@dataclass(frozen=True, slots=True)
class RemovedRow:
    org: str
    namespace: str
    source_uri: str
    item_type: str
    item_time: datetime | None
    cause: str
    source_name: str
    # How the removal was decided, as its record names it.
    mechanism: str = ""
    listing_count: int = 0
    listing_digest: str = ""
    profile_digest: str = ""
    # A purge of the versions below the document's head alone: the document stays.
    older_versions: bool = False

    @classmethod
    def of(cls, org: str, namespace: str, r: Removal) -> RemovedRow:
        """The audit row of one stored record."""
        return cls(
            org=org,
            namespace=namespace,
            source_uri=r.source_uri,
            item_type=r.item_type,
            item_time=r.item_time,
            cause=r.cause,
            source_name=r.source_name,
            mechanism=r.mechanism,
            listing_count=r.listing_count,
            listing_digest=r.listing_digest,
            profile_digest=r.profile_digest,
        )


def _subject(row: RemovedRow, event_type: str, pass_id: str) -> dict[str, Any]:
    decided = decision_subject(
        mechanism=row.mechanism,
        listing_count=row.listing_count,
        listing_digest=row.listing_digest,
        profile_digest=row.profile_digest,
    )
    address = address_hmac(row.org, row.namespace, row.source_uri)
    if event_type == PURGED:
        return {
            "address_hmac": address,
            "purge_cause": row.cause,
            "pass_id": pass_id,
            **({"older_versions": True} if row.older_versions else {}),
            **decided,
        }
    return {
        "address_hmac": address,
        "item_time": row.item_time.isoformat() if row.item_time is not None else None,
        "item_type": row.item_type,
        "cause": row.cause,
        "pass_id": pass_id,
        "source": row.source_name,
        **decided,
    }


async def audit_removed(
    rows: Sequence[RemovedRow], *, event_type: str, pass_id: str, actor: str
) -> None:
    """One audit row per document, one insert per (org, namespace) (`audit.emit_many`),
    naming it by `address_hmac`, never by a title, an address or an upstream id. A failed
    write never raises; an event type other than the three does.
    `knowledge.document.purged` names the cause `purge_cause`, as `knowledge.restore`
    answers it, and adds `older_versions: true` for a purge of the versions below the
    document's head alone."""
    if event_type not in (PURGED, REMOVED, DEFERRED):
        raise ValueError(f"not a document removal event: {event_type!r}")
    scoped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        scoped[(row.org, row.namespace)].append(_subject(row, event_type, pass_id))
    for (org, namespace), subjects in sorted(scoped.items()):
        await audit.emit_many(
            event_type, org=org, namespace=namespace, actor=actor, subjects=subjects
        )
