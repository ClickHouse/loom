"""The read side of the pages built from other documents: a page of documents' edges,
and what one reader may know of their sources (FR-37, FR-37a).

`page_links` reads the edges the documents declare; `serve` decides, in one readability
read for every source on the page and one title read for the readable live ones, what
each edge says to the reader: a source they cannot read, or one that is no longer
available, is named by its state alone. `page_served` does both for a read of marks, and
a failed read serves the page without its sources. `derived_from` serves the same
sources to a read without marks, and `derived_into` lists the readable live pages built
from a document.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, cast

from server.core import ch_params
from server.core.error_summary import error_summary
from server.knowledge.api.models_anchors import DerivedFromOut, DerivedIntoOut
from server.knowledge.app import link_targets
from server.knowledge.app.link_targets import Address
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.mark_notes import ServedSource
from server.knowledge.domain.marks import Part
from server.knowledge.store import document_links, document_marks, documents
from server.knowledge.store.document_links import LinkRow
from server.observability import degradations

Key = tuple[str, str]  # (namespace, source_uri) of a page
Into = tuple[list[DerivedIntoOut], bool]  # the pages built from a document; more exist
_SourceState = Literal["live", "revised", "deleted", "gone", "returned"]
_UNSHOWN = ("", "", "", "", 0, 0)  # what an unreadable source leaves out
DERIVED_INTO_LISTED = 100  # not a setting: the pages built from a document inspect lists


@dataclass(frozen=True)
class ServedLinks:
    """A page's edges as one reader is told them."""

    by_edge: Mapping[str, ServedSource]  # edge id -> its source
    derived_from: Mapping[Key, tuple[str, ...]]  # page -> its live edges' ids
    read: bool = True  # False: the read failed, and the pages' sources are unknown

    def sources_total(self, key: Key) -> int:
        return len(self.derived_from.get(key, ()))

    def sources(
        self, key: Key, open_parts: Mapping[str, Part] | None = None
    ) -> tuple[ServedSource, ...]:
        """The page's live edges' sources; one whose edge an open source part names
        (`open_parts`, by edge id) in the state and revisions the part holds, which only
        a part has for a source back to the text used (`returned`)."""
        parts = open_parts or {}
        return tuple(
            self.of_part(parts[e]) if e in parts else self.by_edge[e]
            for e in self.derived_from.get(key, ())
        )

    def of_part(self, p: Part) -> ServedSource:
        """A source part's source, in the state and revisions the part holds."""
        src = self.by_edge.get(p["key"])
        if src is None or not src.readable:
            return ServedSource(False, p["state"], *_UNSHOWN)
        return replace(
            src, state=p["state"], revision=p["revision_used"], revision_now=p["revision_now"]
        )


NO_LINKS = ServedLinks({}, {})
LINKS_UNREAD = ServedLinks({}, {}, read=False)


async def page_links(
    org: str, docs: Sequence[Key], *, include_ended: bool = False
) -> dict[Key, list[LinkRow]]:
    """The derived_from edges each of `docs` declares: its live ones, or with
    `include_ended` each edge's newest version (a history names ended ones)."""
    out: dict[Key, list[LinkRow]] = defaultdict(list)
    for r in await document_links.of_documents(org, docs, include_ended=include_ended):
        out[(r["namespace"], r["source_uri"])].append(r)
    return dict(out)


def _served(edge: LinkRow, readable: set[Address], titles: Mapping[Address, str]) -> ServedSource:
    state = rules.served_state(document_links.facts(edge))
    target = (edge["target_namespace"], edge["target_uri"])
    if state == "gone" or target not in readable:
        return ServedSource(False, state, *_UNSHOWN)
    return ServedSource(
        readable=True,
        state=state,
        namespace=target[0],
        source_uri=target[1],
        display=rules.display(*target, edge["namespace"]),
        title=titles.get(target, ""),
        revision=int(edge["target_revision"]),
        revision_now=int(edge["target_revision_now"]) if state != "live" else 0,
    )


async def _titles(org: str, targets: Sequence[Address]) -> dict[Address, str]:
    """The titles of the live documents of `targets`, a read per form field's worth."""
    rows = [
        r for part in ch_params.chunks(targets) for r in await documents.page_documents(org, part)
    ]
    return {(r["namespace"], r["source_uri"]): r["title"] for r in rows}


async def serve(org: str, derived: Mapping[Key, Sequence[LinkRow]]) -> ServedLinks:
    """What the reader may know of every edge of `derived`: one readability read for
    every source, one title read for the readable ones."""
    edges = [e for rows in derived.values() for e in rows]
    targets = {(e["target_namespace"], e["target_uri"]) for e in edges if e["target_key"]}
    if not targets:
        readable: set[Address] = set()
        titles: dict[Address, str] = {}
    else:
        readable = await link_targets.readable(org, targets)
        titles = await _titles(org, sorted(readable))
    by_edge = {e["edge_id"]: _served(e, readable, titles) for e in edges}
    live = {
        k: tuple(e["edge_id"] for e in rows if e["tombstoned_at"] is None)
        for k, rows in derived.items()
    }
    return ServedLinks(by_edge, {k: v for k, v in live.items() if v})


async def page_served(org: str, docs: Sequence[Key], *, include_ended: bool = False) -> ServedLinks:
    """`serve` of the edges `docs` declare (`page_links`); LINKS_UNREAD when a read failed,
    after a degradation note."""
    try:
        return await serve(org, await page_links(org, docs, include_ended=include_ended))
    except Exception as e:  # noqa: BLE001 — a failed links read leaves the sources out, never the marks
        degradations.partial("knowledge", "links_unread", error_summary(e))
        return LINKS_UNREAD


def source_out(s: ServedSource) -> DerivedFromOut:
    """A source on the wire."""
    return DerivedFromOut(
        readable=s.readable,
        state=cast(_SourceState, s.state),
        namespace=s.namespace,
        source_uri=s.source_uri,
        title=s.title,
        revision=s.revision,
        revision_now=s.revision_now,
    )


def derived_from_out(sources: Sequence[ServedSource]) -> list[DerivedFromOut]:
    """A page's sources on the wire: the readable ones by address, then the others."""
    ordered = sorted(sources, key=lambda s: (not s.readable, s.namespace, s.source_uri))
    return [source_out(s) for s in ordered]


async def derived_from(org: str, docs: Sequence[Key]) -> dict[Key, list[DerivedFromOut]]:
    """Each of `docs`' sources on the wire as a read of its marks serves them: a source an
    open part names in the part's state, which only a part has for a source back to the
    text used. One edges read, then the sources and the open marks of the pages with
    edges."""
    derived = await page_links(org, docs)
    served, held = await asyncio.gather(
        serve(org, derived), document_marks.open_of_documents(org, list(derived))
    )
    return {
        k: derived_from_out(served.sources(k, marks.open_source_parts(held.get(k, ()))))
        for k in docs
    }


async def derived_into(
    org: str, docs: Sequence[Key], *, limit: int = DERIVED_INTO_LISTED
) -> dict[Key, Into]:
    """Each of `docs`: the live pages built from it that the reader reads, by address,
    at most `limit` (true: more exist); the pages they cannot read are not counted, nor
    are deleted ones, whose edges stay live. One reverse read for all of `docs`, the
    first `limit + 1` edges of each; the documents it leaves short of `limit + 1` pages,
    with edges left, read twice as many again, while such a read takes at most
    NAMING_MAX edges (past that, what is listed and `more` are of the edges read)."""
    into: dict[Key, list[DerivedIntoOut]] = {k: [] for k in docs}
    seen: set[str] = set()  # the edges whose page was decided
    wanted, each = list(docs), limit + 1
    while wanted:
        edges = await document_links.naming(
            org, wanted, kind="derived_from", limit=each * len(wanted), per_target=each
        )
        fresh = [e for e in edges if e["edge_id"] not in seen]
        seen.update(e["edge_id"] for e in fresh)
        for target, page in await _dependants(org, fresh):
            into[target].append(page)
        read = Counter((e["target_namespace"], e["target_uri"]) for e in edges)
        wanted = [k for k in wanted if read[k] == each and len(into[k]) <= limit]
        each *= 2
        if each * len(wanted) > document_links.NAMING_MAX:
            break
    return {k: (sorted(into[k], key=_address)[:limit], len(into[k]) > limit) for k in docs}


async def _dependants(org: str, edges: Sequence[LinkRow]) -> list[tuple[Key, DerivedIntoOut]]:
    """The live page each edge belongs to, when the reader reads it, with the source the
    edge names."""
    pages = {(e["namespace"], e["source_uri"]) for e in edges}
    readable = await link_targets.readable(org, pages) if pages else set()
    titles = await _titles(org, sorted(readable)) if readable else {}
    return [
        (
            (e["target_namespace"], e["target_uri"]),
            DerivedIntoOut(
                namespace=e["namespace"],
                source_uri=e["source_uri"],
                title=titles[(e["namespace"], e["source_uri"])],
                revision=int(e["target_revision"]),
                state=cast(Literal["live", "revised", "deleted"], e["state"]),
            ),
        )
        for e in edges
        if (e["namespace"], e["source_uri"]) in titles
    ]


def _address(d: DerivedIntoOut) -> Key:
    return (d.namespace, d.source_uri)
