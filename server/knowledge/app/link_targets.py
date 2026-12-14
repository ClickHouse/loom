"""What a write's `derived_from` names, and which targets a caller may know of.

The only place that decides "may this caller know of this target": `resolve` checks a
write's sources before anything is embedded, `readable` decides what a read names and
which sources a confirm may name. A source that is missing, unreadable, named at a
revision above its live one, the page itself or named twice is refused with one text, so
the answer never says which.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from server.auth.authz import Role, row_reach
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core import ch_params
from server.core.errors import BackendUnavailableError, ValidationError
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.app import copy_freshness
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.document_links import SentSource, TargetHead
from server.knowledge.domain.mark_notes import refusal_text
from server.knowledge.store import document_links, document_parses, documents

Address = tuple[str, str]  # (namespace, source_uri)
UNVERIFIED = "a read permission of a source could not be checked; retry"


@dataclass(frozen=True)
class ResolvedSource:
    """One `derived_from` entry, checked: the address it names and the head it holds."""

    index: int  # position in the request's derived_from
    namespace: str
    source_uri: str
    key: int
    revision: int
    head: TargetHead

    def sent(self) -> SentSource:
        return SentSource(self.namespace, self.source_uri, self.key, self.revision, self.head)


@dataclass(frozen=True)
class LinkPlan:
    """A write's resolved link fields."""

    derived_from: tuple[ResolvedSource, ...]  # () ends every link


def _refused(index: int, entry: int | None) -> ValidationError:
    field = f"derived_from[{index}]"
    field = field if entry is None else f"entries[{entry}].{field}"
    extra = {"index": index} | ({"entry": entry} if entry is not None else {})
    return ValidationError(
        refusal_text("derived_from_unknown", field=field), reason="derived_from_unknown", **extra
    )


def by_namespace(targets: Iterable[Address]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for ns, uri in sorted(set(targets)):
        out[ns].append(uri)
    return out


async def document_heads(
    org: str, targets: Iterable[Address], *, deleted: bool = False
) -> dict[Address, documents.DocumentHead]:
    """The stored heads of `targets` (deleted ones too with `deleted`), no permission
    checked (workers, effects, erasure): one read per namespace and per form field's worth
    of its addresses."""
    found: dict[Address, documents.DocumentHead] = {}
    for ns, uris in by_namespace(targets).items():
        for part in ch_params.chunks(uris):
            got = await documents.document_heads(org, ns, part, deleted=deleted)
            found |= {(ns, uri): h for uri, h in got.items()}
    return found


async def heads(org: str, targets: Iterable[Address]) -> dict[Address, TargetHead]:
    """The heads of `targets`, deleted ones included, no permission checked (workers and
    effects): each with the first revision of its live text, from its current parse
    record (0 when the record is not current)."""
    found = await document_heads(org, targets, deleted=True)
    records = await document_parses.currency(org, sorted(found))
    out: dict[Address, TargetHead] = {}
    for key, h in found.items():
        rec = records.get(key)
        current = document_parses.is_current(
            rec, content_sha256=h.content_sha256, version=h.version
        )
        since = int(rec["revision"]) if rec is not None and current else 0
        out[key] = TargetHead(h.revision, h.content_sha256, h.user_id, h.deleted, since)
    return out


async def _reach(
    org: str, namespaces: Iterable[str], *, verified: bool = False
) -> dict[str, bool | None]:
    """Whether the caller reads each namespace; None where the refusal was unverified, or
    with `verified` a retryable 503."""
    names = sorted(set(namespaces))
    answers = await asyncio.gather(*(row_reach(org, ns, Role.VIEWER) for ns in names))
    if verified and None in answers:
        raise BackendUnavailableError(UNVERIFIED, retry_after_s=1)
    return dict(zip(names, answers, strict=True))


async def _not_withheld(org: str, targets: Iterable[Address]) -> set[Address]:
    out: set[Address] = set()
    for ns, uris in by_namespace(targets).items():
        out |= {(ns, uri) for uri in await copy_freshness.served(org, ns, uris)}
    return out


async def readable(org: str, targets: Iterable[Address], *, verified: bool = False) -> set[Address]:
    """The targets the current caller may know of: it reads their namespace and the
    address is not a copy withheld from reads. A refusal that could not be verified counts
    as unreadable, or with `verified` raises a retryable 503 (a confirm, whose 403 would
    be a final answer)."""
    wanted = set(targets)
    reach = await _reach(org, (ns for ns, _ in wanted), verified=verified)
    return await _not_withheld(org, (t for t in wanted if reach[t[0]]))


def address(org: str, page_namespace: str, namespace: str | None, source_uri: str) -> Address:
    """The source a caller names: in `namespace` (`@me` their personal one), else in the
    page's. ValueError for `@me` from a caller who has no personal namespace."""
    ns = personal_namespace(current_auth(), org, namespace) if namespace else page_namespace
    return (ns, source_uri)


def _addresses(
    org: str, page: Address, sent: Sequence[DerivedFromIn], entry: int | None
) -> list[Address]:
    """Each entry's address; a personal alias of a caller who has none, the page itself
    or a second entry for one address is refused."""
    out: list[Address] = []
    for i, s in enumerate(sent):
        try:
            at = address(org, page[0], s.namespace, s.source_uri)
        except ValueError:
            raise _refused(i, entry) from None
        if at == page or at in out:
            raise _refused(i, entry)
        out.append(at)
    return out


@dataclass(frozen=True)
class _Reads:
    """What one or more writes' resolution read: reachable namespaces, withheld
    addresses, heads and the declaring documents' live edges by target."""

    reach: Mapping[str, bool | None]
    served: set[Address]
    heads: Mapping[Address, TargetHead]
    carried: Mapping[Address, set[tuple[Address, int]]]  # declaring doc -> (target, revision)


async def _read(
    org: str, namespace: str, declaring: Sequence[Address], targets: set[Address]
) -> _Reads:
    others = {ns for ns, _ in targets} - {namespace}
    reach = {namespace: True} | await _reach(org, others, verified=True)
    visible = {t for t in targets if reach[t[0]]}
    served, found, edges = await asyncio.gather(
        _not_withheld(org, visible),
        heads(org, visible),
        document_links.of_documents(org, declaring),
    )
    carried: dict[Address, set[tuple[Address, int]]] = defaultdict(set)
    for e in edges:
        target = (e["target_namespace"], e["target_uri"])
        carried[(e["namespace"], e["source_uri"])].add((target, int(e["target_revision"])))
    return _Reads(reach, served, found, carried)


def _checked(
    reads: _Reads,
    declaring: Address,
    addresses: Sequence[Address],
    sent: Sequence[DerivedFromIn],
    *,
    org: str,
    entry: int | None,
) -> LinkPlan:
    """The plan of one write, or the refusal of its first unusable entry. A source named
    at its live revision or below is usable; a deleted one only at the revision a live
    edge of the page already names (the page keeps it)."""
    out: list[ResolvedSource] = []
    for i, (address, s) in enumerate(zip(addresses, sent, strict=True)):
        head = reads.heads.get(address)
        if head is None or address not in reads.served:
            raise _refused(i, entry)
        live = not head.deleted and s.revision <= head.revision
        if not live and (address, s.revision) not in reads.carried.get(declaring, set()):
            raise _refused(i, entry)
        key = rules.target_key(org, *address)
        out.append(ResolvedSource(i, address[0], address[1], key, s.revision, head))
    return LinkPlan(tuple(out))


async def resolve(
    org: str, namespace: str, source_uri: str, *, derived_from: Sequence[DerivedFromIn] | None
) -> LinkPlan | None:
    """The write's `derived_from`, checked before anything is embedded; None when the
    field was not sent. Raises the one 422 for an unusable entry, and 503 when a read
    permission could not be verified."""
    return (await _resolve(org, namespace, [(source_uri, derived_from)], bulk=False))[0]


async def resolve_many(
    org: str, namespace: str, entries: Sequence[tuple[str, Sequence[DerivedFromIn] | None]]
) -> list[LinkPlan | None]:
    """Each bulk entry's plan (`(source_uri, derived_from)`), in order. The first refusal
    names its entry: an entry's address fault (the page itself, an address named twice,
    `@me` from a caller with no personal namespace) before any entry's unusable source,
    which only the reads find."""
    return await _resolve(org, namespace, entries, bulk=True)


async def _resolve(
    org: str,
    namespace: str,
    entries: Sequence[tuple[str, Sequence[DerivedFromIn] | None]],
    *,
    bulk: bool,
) -> list[LinkPlan | None]:
    """Reads shared by every entry: one permission check per source namespace other than
    the page's; per source namespace, a withheld-copy read when it names a copy address
    and a heads read per form field's worth of its addresses; a parse-record read per form
    field's worth of the sources found (`heads`); the declaring pages' live edges."""
    addresses = [
        _addresses(org, (namespace, uri), sent or (), i if bulk else None)
        for i, (uri, sent) in enumerate(entries)
    ]
    targets = {a for group in addresses for a in group}
    if not targets:
        return [LinkPlan(()) if sent is not None else None for _, sent in entries]
    declaring = [(namespace, uri) for uri, sent in entries if sent]
    reads = await _read(org, namespace, declaring, targets)
    return [
        None
        if sent is None
        else _checked(reads, (namespace, uri), addrs, sent, org=org, entry=i if bulk else None)
        for i, ((uri, sent), addrs) in enumerate(zip(entries, addresses, strict=True))
    ]
