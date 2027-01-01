"""The documents that rest on a decision (a live `rests_on` edge to its key), as the caller
may know of them: what decision.record and decision.outcome name when they change a
decision, and what memory.backlinks lists for a decision key. Also the pages a decision
purge settles (`focus_resting`), and the decision mark rows an erasure left naming an
erased namespace's decision (`erased_residue`)."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from server.core.repo_base import _CHClient
from server.knowledge.app import field_masking, item_links_read, link_targets, links_read
from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import join_address, split_address
from server.knowledge.domain.decision_marks import addresses_in, namespace_needles
from server.knowledge.store import document_links, document_marks
from server.memory.api.models_decision import RestingDocumentOut
from server.memory.app import decision_targets
from server.memory.app.read_receipts import note_document
from server.memory.domain.provenance import copied_of

RESTING_LISTED: Final = 20  # not a setting: the documents an answer lists
# Not a setting: the resting documents the caller may know of that an answer counts, and
# the rows the first read of them takes.
RESTING_COUNTED: Final = 1000


@dataclass(frozen=True)
class RestingDocuments:
    listed: list[RestingDocumentOut]
    total: int

    def sentence(self, keys: Sequence[str]) -> str:
        """`3 documents rest on decision:<hex>, which this call changed: <titles>. Tell the
        user; update the ones you wrote with knowledge.upsert.`; one document `1 document
        rests on`, several keys `decision:a and decision:b`, the titles joined by `; ` with
        `and n more` past those listed."""
        rest = "1 document rests" if self.total == 1 else f"{self.total} documents rest"
        titles = "; ".join(d.title for d in self.listed)
        more = self.total - len(self.listed)
        if more > 0:
            titles += f" and {more} more"
        return (
            f"{rest} on {_joined(keys)}, which this call changed: {titles}. "
            "Tell the user; update the ones you wrote with knowledge.upsert."
        )


NONE_RESTING: Final = RestingDocuments([], 0)


def _joined(keys: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`: `sentence` is only called with the keys that changed."""
    *head, last = keys
    return f"{', '.join(head)} and {last}" if head else last


async def resting_documents(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    cap: int = RESTING_LISTED,
    ch: _CHClient | None = None,
) -> RestingDocuments:
    """Of the first RESTING_COUNTED documents in (namespace, source_uri) order that rest on
    any of the decisions `keys` of `namespace` and that the caller may know of
    (`link_targets.readable_rows`, `_known_resting`, which reads the resting pages through
    `ch`), the live ones: at most `cap` listed, each by its title as a list of the documents
    serves it (`_masked`), and their count.
    A document is its namespace's under any read scope, as `knowledge.*` reads it. The
    reads of the resting pages and their checks count in no part of the request
    (`item_links_read.uncounted`): a page the caller may not read adds to them. The heads
    and titles of the pages it may know of count as its own. Field classes that cannot be
    read raise `FieldClassesUnavailable`, with no document listed and no receipt noted."""
    known = await item_links_read.uncounted(_known_resting(org, namespace, keys, ch=ch))
    if not known:
        return NONE_RESTING
    # Liveness and the count from the heads, which follow the Postgres document authority
    # and read no title or text; titles only for the documents listed.
    heads = await link_targets.document_heads(org, known)
    live = [p for p in known if p in heads]
    # Masked before a receipt is noted: a masking that cannot be read lists no document.
    titled = await _masked(org, await links_read.titled(org, live[:cap]))
    listed: list[RestingDocumentOut] = []
    for ns, uri in live[:cap]:
        read = titled.get((ns, uri))
        # The revision of the row its title was read from, for the read receipts of an op
        # that lists it (`decision.record`); 0, not recorded, for one the read missed.
        note_document(ns, uri, revision=read.revision if read else 0)
        listed.append(_listed(ns, uri, read))
    return RestingDocuments(listed, len(live))


async def _known_resting(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[link_targets.Address]:
    """The first RESTING_COUNTED documents in (namespace, source_uri) order that rest on
    any of `keys` and that the caller may know of: reads of RESTING_COUNTED rows, then
    twice as many each time up to `document_links.NAMING_MAX`, each from the last
    document the one before read, until they hold that many or the rows end, so a
    document the caller may not read takes no place among them. Each read's checks hold
    what they note (`link_targets.notes_held`) and give it back for the documents up to
    the last one counted, or for every document read while fewer are counted."""
    known: list[link_targets.Address] = []
    after: link_targets.Address | None = None
    take = RESTING_COUNTED
    while len(known) < RESTING_COUNTED:
        pages = await document_links.resting_pages(
            org, namespace, keys, limit=take, after=after, ch=ch
        )
        with link_targets.notes_held() as held:
            readable = await link_targets.readable_rows(org, pages) if pages else set()
        known += [p for p in pages if p in readable]
        # Every read before the one that holds the last document counted holds fewer, so
        # it gives back every document, and that read those up to it: documents the caller
        # may not read decide how far past it the read goes.
        last = known[RESTING_COUNTED - 1] if len(known) >= RESTING_COUNTED else None
        held.give_back(p for p in pages if last is None or p <= last)
        if len(pages) < take:
            break
        after, take = pages[-1], min(take * 2, document_links.NAMING_MAX)
    return known[:RESTING_COUNTED]


async def _masked(
    org: str, titled: Mapping[link_targets.Address, links_read.Titled]
) -> dict[link_targets.Address, links_read.Titled]:
    """`titled` with each title masked under the document it names, as `knowledge.list`
    serves it (`field_masking.mask_texts`, surface `list`): the values of a field class
    the request does not read there read `masked`."""
    rows = [(at, read) for at, read in titled.items() if read.title]
    texts = await field_masking.mask_texts(org, [(at, (r.title,)) for at, r in rows], "list")
    masked = {at: r._replace(title=t) for (at, r), (t,) in zip(rows, texts, strict=True)}
    return {**titled, **masked}


def _listed(ns: str, uri: str, read: links_read.Titled | None) -> RestingDocumentOut:
    """The document at `ns`/`uri` as listed: by its title, with the class of the row it
    was read from when that row was copied (`provenance.copied_of`), so the fence reaches
    a synced or mirrored document's title. One with no title, or that the titles read
    misses (deleted since, or a commit ClickHouse lacks yet), is named by its source_uri,
    so the list and the count agree."""
    if read is None or not read.title:
        return RestingDocumentOut(namespace=ns, source_uri=uri, title=uri)
    return RestingDocumentOut(
        namespace=ns, source_uri=uri, title=read.title, source_class=copied_of(read.source_class)
    )


# not a setting: pages one purge group focuses; past it, the sweep
FOCUS_RESTING_MAX: Final = 10_000


async def focus_resting(org: str, namespace: str, keys: Sequence[str]) -> int:
    """Queue the documents resting on `keys` in `namespace`, whose decisions a purge
    removed with every version (so no delta read sees them), and those whose decision
    mark rows name one of them, as `settle` focus items. The pages queued."""
    from server.knowledge.app import anchor_reconcile  # the purge's import graph stays small

    if not keys:
        return 0
    linked = await document_links.resting_pages(org, namespace, keys, limit=FOCUS_RESTING_MAX)
    needles = [json.dumps(join_address(namespace, k)) for k in keys]
    marked = await document_marks.pages_naming(org, needles, limit=FOCUS_RESTING_MAX)
    pages = sorted(set(linked) | set(marked))[:FOCUS_RESTING_MAX]
    await anchor_reconcile.focus(org, documents=pages, live_only=True, settle=True)
    return len(pages)


@dataclass(frozen=True)
class ErasedResidue:
    rows: int  # mark rows naming an address in `addresses`
    pages: tuple[tuple[str, str], ...]  # their documents, sorted
    addresses: frozenset[str]  # erased-namespace addresses holding no row


NO_RESIDUE: Final = ErasedResidue(0, (), frozenset())


async def erased_residue(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> ErasedResidue:
    """The `decision` mark rows outside `namespaces` whose newest version names an
    address in them whose decision holds no row (rolling-upgrade rule: what an erasure
    step below this build left), with their pages and those addresses."""
    rows = await document_marks.decision_rows_naming(
        org, namespace_needles(namespaces), outside=namespaces, ch=ch
    )
    if not rows:
        return NO_RESIDUE
    named = [addresses_in(marks.decode_parts(r.parts), namespaces) for r in rows]
    by_ns: dict[str, set[str]] = defaultdict(set)
    for address in set().union(*named):
        ns, key = split_address(address)
        by_ns[ns].add(key)
    gone: set[str] = set()
    for ns, keys in sorted(by_ns.items()):
        states = await decision_targets.key_states(org, ns, sorted(keys))
        gone |= {join_address(ns, k) for k, s in states.items() if not s.exists}
    hit = [(r, n & gone) for r, n in zip(rows, named, strict=True) if n & gone]
    return ErasedResidue(
        len(hit),
        tuple(sorted({(r.namespace, r.source_uri) for r, _ in hit})),
        frozenset().union(*(n for _, n in hit)),
    )
