"""The state of a namespace's documents by address: what a reader that holds a stored
reference to a document compares it with. `head_states` answers shared documents alone,
`head_facts` every owner's, `admitted_head_facts` those of them the label condition keeps,
`stored_at` the address hashes whose live head the label condition keeps, and
`removal_events` how a deleted row last left. No text is read."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.core import audit_label, ch_params, label_scope, request_work
from server.core.datetimes import as_aware_utc
from server.core.naming import target_of
from server.knowledge.app import copy_freshness
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.sources import json_object


class HeadState(NamedTuple):
    """A shared document's head: its row version, its stored `content_sha256` over the
    title and the text ('' on a row stored without one) and whether it is deleted."""

    version: int
    content_sha256: str
    deleted: bool


async def head_states(org: str, namespace: str, keys: Iterable[str]) -> dict[str, HeadState]:
    """The head of each shared document of the namespace among `keys`, a deleted head
    included and marked. A key with no row is absent, and so are a key whose head
    belongs to one user, a copy of an assigned source nobody verified within the bound
    and a document of a native source withheld past its deletion bound: a caller cannot
    tell any of them from an address that holds nothing. What decides that, unread,
    raises `StampsUnread` (`copy_freshness.served`): an unread stamp is no deleted
    document. The keys are read where their last write is, one statement for each list
    of keys a parameter carries, one after the other."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents as documents_repo

    asked = sorted(set(keys))
    served = await copy_freshness.served(org, namespace, asked, strict=True)
    states: dict[str, HeadState] = {}
    with own_write_reads():
        for part in ch_params.chunks(served):
            heads = await documents_repo.document_heads(org, namespace, part, deleted=True)
            states.update(
                (key, HeadState(head.version, head.content_sha256, head.deleted))
                for key, head in heads.items()
                if head.user_id == "-"
            )
    return states


class HeadFacts(NamedTuple):
    """A document's head, whoever owns it: its row version, whether it is deleted and
    when, its owner (`-` a shared document), its id, revision, metadata and tags."""

    version: int
    deleted: bool
    superseded_at: datetime | None
    user_id: str
    doc_id: str
    revision: int
    metadata: dict[str, Any]  # {} when unreadable
    tags: tuple[str, ...]


def _stamp(raw: Any) -> datetime | None:
    """A head's `superseded_at`: a datetime from ClickHouse, ISO text from a Postgres head."""
    if raw is None or isinstance(raw, datetime):
        return raw
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


def _facts(row: dict[str, Any]) -> HeadFacts:
    metadata = row.get("metadata")
    superseded_at = _stamp(row.get("superseded_at"))
    return HeadFacts(
        version=int(row["version"]),
        deleted=row.get("superseded_at") is not None,
        superseded_at=superseded_at,
        user_id=str(row.get("user_id") or "-"),
        doc_id=str(row.get("doc_id") or ""),
        revision=int(row.get("revision") or 0),
        metadata=metadata if isinstance(metadata, dict) else json_object(str(metadata or "")),
        tags=tuple(row.get("tags") or ()),
    )


async def head_facts(org: str, namespace: str, keys: Iterable[str]) -> dict[str, HeadFacts]:
    """Every head among `keys`, any owner, a deleted one marked; a key with no row is
    absent. A withheld copy is kept: the copy freshness bound is not applied, so a caller
    that serves a document applies it itself. Read where the last write is, one statement
    for each list of keys a parameter carries."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents as documents_repo

    facts: dict[str, HeadFacts] = {}
    with own_write_reads():
        for part in ch_params.chunks(sorted(set(keys))):
            rows = await documents_repo.head_facts(org, namespace, part)
            facts.update((uri, _facts(row)) for uri, row in rows.items())
    return facts


async def admitted_head_facts(
    org: str, namespace: str, keys: Iterable[str]
) -> dict[str, HeadFacts]:
    """`head_facts` less the addresses whose newest row, a deleted one included, the
    request's label condition leaves out, and those whose document a labelled write moved
    into the derived shadow under a set the condition leaves out, whose tombstone the
    shadow's row outranks (`documents.label_hidden` with `deleted_heads`): each answers as
    an address with no row, for a count its caller reads. A withheld copy is kept: the
    copy freshness bound is not applied, so a caller that serves a document applies it
    itself. Every head is read whatever the condition keeps, so the scope of the
    namespace's target and the org decide, before the read, whether the request holds its
    store figures back (`request_work.withhold_store_parts_under`), and the condition's
    own reads, under the namespace and its shadow, are decided by the scope and the org's
    label state: none while the scope leaves no row of the namespace out and the org
    holds no labelled row."""
    from server.knowledge.store import documents as documents_repo

    wanted = sorted(set(keys))
    scope = await label_scope.scope(org, [target_of(namespace)])
    await request_work.withhold_store_parts_under(org, scope)
    facts = await head_facts(org, namespace, wanted)
    hidden = await documents_repo.label_hidden(
        org, namespace, wanted, scope=scope, deleted_heads=True
    )
    return {uri: f for uri, f in facts.items() if uri not in hidden}


async def stored_at(org: str, namespace: str, address_sha256s: Iterable[str]) -> frozenset[str]:
    """The hashes among `address_sha256s` (each `removal_audit.address_sha256` of an
    address) whose document the namespace stores: its head, any owner's, is not deleted
    and the label condition keeps it (`documents.admitted_heads`). A head the condition
    hides answers as an address that holds nothing, as Check a link answers it, so the
    answer confirms no document the caller cannot read. A purged document leaves no row,
    so its hash is never among them. One statement finds the addresses of every hash in
    ClickHouse (`uris_at_address_sha256`, which reads every row of the namespace), then
    their heads are read where the last write is, one statement for each list of
    addresses a parameter carries. Left out though stored: a copy in the namespace's
    mirror, which is not read, so the answer shows no admin whether the mirror stores an
    item their access may not admit, and, under the Postgres authority, a document stored
    again until its commit is published to ClickHouse. Both reads count whatever label
    columns the rows carry, and the heads are read only where the first found an address,
    so the request holds its store figures back by the target's scope and the org before
    the first (`documents.judged_scope`)."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents as documents_repo

    await documents_repo.judged_scope(org, namespace)
    uris = await documents_repo.uris_at_address_sha256(org, namespace, list(address_sha256s))
    stored: set[str] = set()
    with own_write_reads():
        for part in ch_params.chunks(sorted(uris)):
            stored.update(await documents_repo.admitted_heads(org, namespace, part))
    return frozenset(address_sha256(uri) for uri in stored)


class RemovalEvent(NamedTuple):
    """How a deleted row left, by the audit row that counts for its tombstone
    (`removal_events`): a `knowledge.delete`, `knowledge.bulk_delete` or `knowledge.move`,
    who wrote it and when (UTC), and for a move the namespace it went to ('' for a
    delete)."""

    event_type: str
    actor: str
    ts: datetime
    moved_to: str = ""


async def removal_events(
    org: str, namespace: str, deleted_at: Mapping[tuple[str, str], datetime]
) -> dict[tuple[str, str], RemovalEvent]:
    """The move, else the newest delete or bulk delete, that counts for each deleted row's
    tombstone at `deleted_at[(name, address)]`, `name` being `namespace` or its derived
    shadow (`deletions.removal_events`): the delete rows of `namespace`, which tell of the
    address under both names, and each move's own row, written where the documents went,
    that names `name` as where they came from. Only an audit row whose labels the current
    request is served counts (`audit_label.served_labels`), and the labels of the rows
    answered are noted on the request as a reader that shows audit rows notes them
    (`audit_label.answered_labels`). A row with none is absent, and so is one whose
    candidates carry more than `deletions.LABEL_LISTS_MAX` distinct label lists, the
    unlabelled one included, served or not."""
    from server.knowledge.store import deletions

    found = await deletions.removal_events(org, namespace, deleted_at)
    lists = Counter(_event_key(r) for r in found)
    rows = [r for r in found if lists[_event_key(r)] <= deletions.LABEL_LISTS_MAX]
    shown = await audit_label.served_labels(org, (str(r["labels"]) for r in rows))
    out: dict[tuple[str, str], tuple[RemovalEvent, str]] = {}
    for r in rows:
        if (labels := str(r["labels"])) not in shown:
            continue  # as for no such row
        event = RemovalEvent(
            str(r["event_type"]), str(r["actor"]), as_aware_utc(r["ts"]), str(r["moved_to"])
        )
        key = _event_key(r)
        if (held := out.get(key)) is None or _rank(event) > _rank(held[0]):
            out[key] = event, labels
    await audit_label.answered_labels(org, (labels for _, labels in out.values()))
    return {key: event for key, (event, _) in out.items()}


def _event_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """The deleted row an events row is of: its name and address."""
    return str(row["doc_namespace"]), str(row["source_uri"])


def _rank(event: RemovalEvent) -> tuple[bool, datetime]:
    """A move first, then the newest, as the statement ranks the rows of one label list."""
    return event.event_type == "knowledge.move", event.ts
