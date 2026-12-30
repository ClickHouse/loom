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
from typing import Any

from server.core.errors import BadConfigError
from server.knowledge.domain.removal_request import names_an_address, requester_of
from server.knowledge.domain.removals import Removal, decision_subject
from server.knowledge.store import document_removals as removals_store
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
    the hex HMAC-SHA-256 of the compact JSON `[org, namespace, source_uri]`, the address as
    stored (case-sensitive, never normalized), under the key `audit.keyed` derives from
    the root secret and the label `document-audit`. An address can end in an upstream
    title's words, a person's name or a slugged email address among them, and
    `loom.audit_log` outlives the document and every erasure, so an unkeyed hash would let
    any reader of the row confirm a guessed address. A namespace admin's document check
    (`audit.list` `document`) and whoever may change a source's exclusion list make the
    server hash an address they choose and read the value back, so the value binds the
    scope the row is read in, the org and the namespace the row is filed under: a guess
    hashed in one namespace matches no row of another, and none of another org. A rotated
    root secret gives every address another value, so a check matches no keyed row written
    before it. An absorb from another installation copies the team's rows as stored, keyed
    under the team's root secret (and its org name, under `--as-org`), so no check here
    matches them: the team runs the checks it needs on its own deployment first."""
    return _scoped_hmac(DOCUMENT_AUDIT_LABEL, org, namespace, source_uri)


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


async def keyed_of_earlier(org: str, namespace: str, sha256s: Sequence[str]) -> dict[str, str]:
    """For each address sha256 a row of an earlier build names a document of `namespace`
    by, the keyed hash (`address_hmac`) rows of this build name it by, as {keyed hash:
    sha256}. The address is read from the namespace's removal records, so a sha256 no
    record holds any more, as once its records finished `FINISHED_KEPT` ago, is left out."""
    uris = await removals_store.addresses_of(org, namespace, sha256s)
    return {address_hmac(org, namespace, uri): h for h, uri in uris.items()}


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
