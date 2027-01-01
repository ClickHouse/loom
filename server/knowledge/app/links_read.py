"""The read side of document links: a page of documents' edges, and what one reader may
know of the documents they name (FR-37, FR-37a, FR-39, FR-40).

`page_links` reads the edges the documents declare and, when asked, the replaces
edges naming them, as private work (`_naming`), and a get's rests_on edges;
`serve` decides, from the addresses the edges name (`_named`) and, as private
work, the replacers (`_replacers`), what each edge says to the reader: a source
they cannot read, or one that is no longer available, is named by its state alone,
and so is a replacer they cannot read, while one a label hides from them is not
named at all. A read of marks runs them beside its own two rounds (`read_links`,
then `serve_read`), and a failed read serves the page without its sources and
replacers, except a failed label check of the replacers, which keeps the sources
and the other namespaces' replacers and notes nothing in `degraded`. `derived_from`
serves the same sources to a read without marks, `derived_into` lists the readable
live pages built from a document, and `replacers` each document's live replacer."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import Any, Literal, NamedTuple, cast

from server.auth import fail_closed, namespace_labels
from server.core import ch_params, label_scope, request_work
from server.core.error_summary import error_summary
from server.core.naming import is_shadow
from server.knowledge.api.models_anchors import (
    DerivedFromIn,
    DerivedFromOut,
    DerivedIntoOut,
    ReplacedByOut,
    ReplacesOut,
)
from server.knowledge.app import link_targets
from server.knowledge.app.link_targets import Address
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import Kind
from server.knowledge.domain.mark_notes import ServedReplacer, ServedSource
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
class PageLinks:
    """The edges a page of documents declares, by document, and the replaces edges naming
    one of them; apart, the rests_on edges a get reads, which name decisions."""

    declared: Mapping[Key, Sequence[LinkRow]]
    naming: Sequence[LinkRow] = ()
    rests_on: Mapping[Key, Sequence[LinkRow]] = field(default_factory=dict)


@dataclass(frozen=True)
class ServedLinks:
    """A page's edges as one reader is told them."""

    by_edge: Mapping[str, ServedSource]  # derived_from edge id -> its source
    derived_from: Mapping[Key, tuple[str, ...]]  # page -> its live derived_from edges' ids
    read: bool = True  # False: the read failed: the pages' sources and replacers are unknown
    replaced_by: Mapping[Key, ServedReplacer] = field(default_factory=dict)
    replaces: Mapping[Key, tuple[ReplacesOut, ...]] = field(default_factory=dict)
    # replaces edge id -> its replacer, live or not: what a `replaced` close names
    replacer_of_edge: Mapping[str, ServedReplacer] = field(default_factory=dict)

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
    org: str,
    docs: Sequence[Key],
    *,
    include_ended: bool = False,
    replaces: bool = False,
    replaced_by: bool = False,
    rests_on: bool = False,
) -> PageLinks:
    """The derived_from edges each of `docs` declares, and with `replaces` its replaces
    edges: its live ones, or with `include_ended` each edge's newest version (a history
    names ended ones). With `replaced_by`, the replaces edges naming one of `docs`, the
    same way; with `rests_on`, its rests_on edges, in the same statement."""
    kinds: tuple[Kind, ...] = document_links.BOTH_KINDS if replaces else ("derived_from",)
    if rests_on:
        kinds += document_links.RESTS_ON
    rows, naming = await asyncio.gather(
        document_links.of_documents(org, docs, kinds=kinds, include_ended=include_ended),
        _naming(org, docs, include_ended=include_ended) if replaced_by else _nothing(),
    )
    out: dict[Key, list[LinkRow]] = defaultdict(list)
    decided: dict[Key, list[LinkRow]] = defaultdict(list)
    for r in rows:
        (decided if r["kind"] == "rests_on" else out)[(r["namespace"], r["source_uri"])].append(r)
    return PageLinks(dict(out), naming, dict(decided))


async def _naming(org: str, docs: Sequence[Key], *, include_ended: bool = False) -> list[LinkRow]:
    """The replaces edges naming one of `docs` (`document_links.naming`), at most
    `NAMING_MAX`, read as private work (`item_links_read.uncounted`): every reader of them
    judges each edge's declaring document afterwards, so what the read costs follows rows
    the reader may not read."""
    # Imported here: the item links read reaches this module through its imports.
    from server.knowledge.app import item_links_read

    return await item_links_read.uncounted(
        document_links.naming(
            org, docs, kind="replaces", limit=document_links.NAMING_MAX, include_ended=include_ended
        )
    )


async def _nothing() -> list[LinkRow]:
    return []


def _served(edge: LinkRow, readable: set[Address], live: Mapping[Address, str]) -> ServedSource:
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
        title=live.get(target, ""),
        revision=int(edge["target_revision"]),
        revision_now=int(edge["target_revision_now"]) if state != "live" else 0,
    )


async def titles(org: str, targets: Sequence[Address]) -> dict[Address, str]:
    """The live documents among `targets`, each with its title (`titled`)."""
    return {address: read.title for address, read in (await titled(org, targets)).items()}


class Titled(NamedTuple):
    """A live document's title, the revision of the row it was read from, that row's
    class as stored and its version."""

    title: str
    revision: int
    source_class: str
    version: int


async def titled(org: str, targets: Sequence[Address]) -> dict[Address, Titled]:
    """The live documents among `targets`, each with its title, the revision of the row
    it was read from, its class and its version, a read per form field's worth."""
    rows = [
        r for part in ch_params.chunks(targets) for r in await documents.page_documents(org, part)
    ]
    return {
        (r["namespace"], r["source_uri"]): Titled(
            r["title"],
            int(r["revision"]),
            str(r.get("source_class") or ""),
            int(r.get("version") or 0),
        )
        for r in rows
    }


def _of_kind(rows: Sequence[LinkRow], kind: Kind) -> list[LinkRow]:
    return [e for e in rows if e["kind"] == kind]


class _Replacers(NamedTuple):
    """The replacers the reverse read found, as the reader may know of them: those a label
    hides from the reader, which are served as no replacer at all, and of the others the
    ones the reader reads and the live ones, each with its title; and the label columns
    each one the reader reads is noted with (`_row_label`)."""

    hidden: frozenset[Address]
    readable: frozenset[Address]
    live: Mapping[Address, str]
    labels: Mapping[Address, Mapping[str, Any]]

    def note_served(self, edges: Iterable[LinkRow]) -> None:
        """Note each replacer the reader reads that declares one of `edges`, whose address
        and title the reply may serve, on the run's record beside the reply's own rows
        (`request_work.note_served_aside`), with its label columns: a reply whose handler
        noted no row of its own still records every set its label scopes let in. A
        replacer the caller then leaves out of its reply stays noted, which records more
        than the reply shows and never less."""
        for at in sorted({_declaring(e) for e in edges} & self.readable):
            request_work.note_served_aside(at[0], **self.labels[at])


_NO_REPLACERS = _Replacers(frozenset(), frozenset(), {}, {})


async def serve(org: str, links: PageLinks, *, closes: bool = True) -> ServedLinks:
    """What the reader may know of every edge of `links`: the documents the edges name,
    addresses a page stored, as counted work (`_named`), and the replacers, rows the
    reverse read found, as private work (`_replacers`), at once. A replacer a label hides
    from the reader is left out as if its edge did not exist; another must be live to be
    a document's replacer. One stored in a derived shadow is named under its target. The
    replacers the reader reads are noted on the run's record (`_Replacers.note_served`):
    each document's replacer, and with `closes` the replacer of every edge, which a
    `replaced` close may name; without it no edge's replacer is served."""
    edges = [e for rows in links.declared.values() for e in rows]
    targets = {(e["target_namespace"], e["target_uri"]) for e in edges if e["target_key"]}
    (readable, live), found = await asyncio.gather(
        _named(org, targets), _replacers(org, {_declaring(e) for e in links.naming})
    )
    naming = [e for e in links.naming if _declaring(e) not in found.hidden]
    chosen = _chosen(naming, found.readable, found.live)
    of_edge = naming if closes else []
    found.note_served([*chosen.values(), *of_edge])
    derived = {k: _of_kind(rows, "derived_from") for k, rows in links.declared.items()}
    by_edge = {e["edge_id"]: _served(e, readable, live) for rows in derived.values() for e in rows}
    sources = {
        k: tuple(e["edge_id"] for e in rows if e["tombstoned_at"] is None)
        for k, rows in derived.items()
    }
    replaces = {
        k: _replaces(_of_kind(rows, "replaces"), readable, live)
        for k, rows in links.declared.items()
    }
    return ServedLinks(
        by_edge,
        {k: v for k, v in sources.items() if v},
        replaced_by={t: _replacer(e, found.readable, found.live) for t, e in chosen.items()},
        replaces={k: v for k, v in replaces.items() if v},
        replacer_of_edge={e["edge_id"]: _replacer(e, found.readable, found.live) for e in of_edge},
    )


def _declaring(edge: LinkRow) -> Address:
    return (edge["namespace"], edge["source_uri"])


async def _named(org: str, targets: set[Address]) -> tuple[set[Address], dict[Address, str]]:
    """The addresses among `targets`, which a page stored, that the reader may know of
    (`link_targets.readable`), and the live ones among those with their titles: the
    request's own work, as a page names them whoever reads it. Nothing is read for no
    target."""
    if not targets:
        return set(), {}
    with fail_closed.keeping_unverified():
        readable = await link_targets.readable(org, targets)
    return readable, await titles(org, sorted(readable))


async def _replacers(org: str, pages: set[Address]) -> _Replacers:
    """`pages`, the replacers the reverse read found, as the reader may know of them: those
    whose newest row, a deleted one included, a label hides from the reader
    (`documents.label_judged`: a derived shadow's row of a set the reader lacks, a row that
    carries a removal it does not hold, a target's tombstone that such a row in the shadow
    outranks, as a labelled write leaves when it moves a document there); of the others,
    those the reader reads and the live ones, with their titles (`titled`). The reach of
    each is asked as a links read asks it of a row its label check admitted
    (`link_targets.reached_rows`): a derived shadow's row's through its target, and only
    for a row the label check kept, so one where it found no row stays unreadable. A
    hidden one runs no reach check and no titles read, and every statement counts in no
    part of the request (`item_links_read.uncounted`), since what each read costs follows
    rows the reader may not read. A label check that fails takes the replacers it was to
    judge as hidden and marks the answer the server's (`_label_judged`). Nothing is read
    for no page.

    The label check builds the label scope of each replacer's namespace, which only the
    replacer's own edge may have brought into the request, so what those scopes note stays
    with the check (`namespace_labels.judged_apart`): the shadows they let in, the platform
    grants and the checks that admitted their builds, the audience's marks, and the marks
    of a read of a mirror and the `degraded` entries their item checks leave. So does what
    the reach checks note of a namespace with no replacer the withheld-copies read keeps
    (`link_targets.readable_rows`), and what the read of whether the replacers the reader
    may not read are live notes (`_live_apart`). The titles read of the replacers the
    reader reads builds their namespaces' scopes again and notes them as any read does."""
    if not pages:
        return _NO_REPLACERS
    # Imported here: the item links read reaches this module through its imports.
    from server.knowledge.app import item_links_read

    return await item_links_read.uncounted(_judged_replacers(org, pages))


async def _judged_replacers(org: str, pages: set[Address]) -> _Replacers:
    by_namespace = link_targets.by_namespace(pages)
    with namespace_labels.judged_apart():
        judged = await asyncio.gather(
            *(_label_judged(org, ns, uris) for ns, uris in by_namespace.items())
        )
    hidden = frozenset(
        (ns, uri) for ns, (_, uris) in zip(by_namespace, judged, strict=True) for uri in uris
    )
    kept = {
        (ns, uri): row
        for ns, (rows, _) in zip(by_namespace, judged, strict=True)
        for uri, row in rows.items()
    }
    shown = pages - hidden
    if not shown:
        return _Replacers(hidden, frozenset(), {}, {})
    asked = {a for a in shown if a in kept or not is_shadow(a[0])}
    readable = frozenset(await link_targets.reached_rows(org, asked))
    read, unread = await asyncio.gather(
        titled(org, sorted(readable)), _live_apart(org, shown - readable)
    )
    labels = {a: _row_label(kept.get(a), read.get(a)) for a in readable}
    return _Replacers(hidden, readable, {**unread, **{a: t.title for a, t in read.items()}}, labels)


def _row_label(kept: Mapping[str, Any] | None, read: Titled | None) -> dict[str, Any]:
    """The label columns a replacer the reader reads is noted with: those the label check
    read of its row, when that row is the one the reply serves (its title read at the same
    version, or none read, as for a deleted one, whose address alone is served). Otherwise
    none, so the record takes what any row of its namespace could carry
    (`Served.fallback_shadows`, `fallback_targets`): a revision stored between the label
    check and the titles read, whose title the reply serves, or a namespace whose rows the
    condition leaves none out, where the label check reads nothing: in an org that holds
    no labelled row, or a mirror or a code store, whose check judges no deleted head.
    Outside those, in an org that may hold one, the check reads every replacer's row, so
    its own label columns are noted."""
    if kept is None or (read is not None and read.version != int(kept.get("version") or 0)):
        return {"label_set_id": None, "reach_removed": None}
    return {"label_set_id": kept.get("label_set_id"), "reach_removed": kept.get("reach_removed")}


async def _live_apart(org: str, addresses: Collection[Address]) -> dict[Address, str]:
    """`titles` of `addresses`, replacers the reader may not read: nothing of them but
    their liveness is served, so the label scopes the read builds keep nothing on the
    request (`namespace_labels.judged_apart`)."""
    if not addresses:
        return {}
    with namespace_labels.judged_apart():
        return await titles(org, sorted(addresses))


async def _label_judged(
    org: str, namespace: str, uris: list[str]
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """The rows of `uris`, of `namespace`, that the label condition keeps, with their label
    columns, and apart the addresses whose newest row a label hides from the reader
    (`documents.label_judged`), a read per form field's worth of them. A check that fails
    keeps no row, hides every one of `uris` and marks the answer the server's, as a check
    that could not be verified does: a replacer it could not judge may be one a label
    hides, whose failed read must leave the page's links served and no `degraded` entry."""
    kept: dict[str, dict[str, Any]] = {}
    hidden: set[str] = set()
    try:
        for part in ch_params.chunks(uris):
            rows, out = await documents.label_judged(org, namespace, part, deleted_heads=True)
            kept |= rows
            hidden |= out
    except Exception:  # noqa: BLE001 — a replacer no check judged is hidden, never fails the page
        fail_closed.note_answered_unverified()
        return {}, set(uris)
    return kept, hidden


def _chosen(
    naming: Sequence[LinkRow], readable: Collection[Address], live: Mapping[Address, str]
) -> dict[Key, LinkRow]:
    """Each replaced document's replacer, by the edge that names it: of the live ones with
    a live edge, one the reader reads first, then the newest edge."""

    def rank(e: LinkRow) -> tuple[bool, int, str]:
        return ((e["namespace"], e["source_uri"]) in readable, int(e["version"]), e["edge_id"])

    chosen: dict[Key, LinkRow] = {}
    for e in naming:
        target = (e["target_namespace"], e["target_uri"])
        if e["tombstoned_at"] is not None or (e["namespace"], e["source_uri"]) not in live:
            continue
        if target not in chosen or rank(e) > rank(chosen[target]):
            chosen[target] = e
    return chosen


def _replacer(
    edge: LinkRow, readable: Collection[Address], live: Mapping[Address, str]
) -> ServedReplacer:
    """The replacer that declares `edge` as the reader may know of it, named as a reply
    names a row: one stored in a derived shadow under its target (`label_scope.present`),
    shown with its namespace when that is not the replaced document's."""
    at = (edge["namespace"], edge["source_uri"])
    if at not in readable:
        return ServedReplacer(False)
    ns, page = label_scope.present(at[0]), label_scope.present(edge["target_namespace"])
    return ServedReplacer(True, ns, at[1], rules.display(ns, at[1], page), live.get(at, ""))


def _replaces(
    rows: Sequence[LinkRow], readable: set[Address], live: Mapping[Address, str]
) -> tuple[ReplacesOut, ...]:
    """A document's live replaces edges on the wire, each holding its target's address,
    which a get matches with the frontmatter it serves (`ReplacesOut._target`): the
    readable ones by address, then the others."""
    out = []
    for e in rows:
        if e["tombstoned_at"] is not None:
            continue
        target = (e["target_namespace"], e["target_uri"])
        declared_by = cast(Literal["field", "frontmatter"], e["declared_by"])
        if not e["target_key"] or target not in readable:
            served = ReplacesOut(readable=False, declared_by=declared_by)
        else:
            served = ReplacesOut(
                readable=True,
                declared_by=declared_by,
                namespace=target[0],
                source_uri=target[1],
                title=live.get(target, ""),
                live=target in live,
            )
        served._target = target
        out.append(served)
    return tuple(sorted(out, key=lambda r: (not r.readable, r.namespace, r.source_uri)))


def replaced_by_out(r: ServedReplacer | None) -> ReplacedByOut | None:
    """A replacer on the wire."""
    if r is None:
        return None
    return ReplacedByOut(
        readable=r.readable, namespace=r.namespace, source_uri=r.source_uri, title=r.title
    )


async def replacers(org: str, docs: Sequence[Key]) -> Mapping[Key, ServedReplacer]:
    """Each of `docs` a live document replaces: that replacer, as the reader may know of
    it (`serve`). One reverse read for all of `docs`, at most `NAMING_MAX` edges; none
    when a read failed, after a degradation note, except a failed label check, which
    keeps the other namespaces' replacers and notes nothing in `degraded`
    (`_label_judged`)."""
    if not docs:
        return {}
    try:
        return (await serve(org, PageLinks({}, await _naming(org, docs)), closes=False)).replaced_by
    except Exception as e:  # noqa: BLE001 — a failed links read leaves the replacers out, never the rows
        degradations.partial("knowledge", "links_unread", error_summary(e))
        return {}


async def replaces_naming(org: str, docs: Sequence[Key]) -> list[LinkRow]:
    """The live replaces edges naming one of `docs`: one reverse read, at most
    `NAMING_MAX` edges; none when it failed, after a degradation note. A search's head
    reads them once for what it folds (`replaced_among`) and for what it ranks as
    current (`superseded`)."""
    if not docs:
        return []
    try:
        return await _naming(org, docs)
    except Exception as e:  # noqa: BLE001 — a failed links read leaves the replacers out, never the rows
        degradations.partial("knowledge", "links_unread", error_summary(e))
        return []


def replaced_among(docs: Collection[Key], edges: Sequence[LinkRow]) -> dict[Key, Key]:
    """Each of `docs` that another of `docs` replaces by one of `edges`, the live edges
    naming them (`replaces_naming`): that replacer, the first by address where several
    do. Both ends are among `docs`, so no readability read is needed: the caller reads
    every one of them."""
    named = set(docs)
    out: dict[Key, Key] = {}
    for edge in sorted(edges, key=lambda row: (row["namespace"], row["source_uri"])):
        replacer = (edge["namespace"], edge["source_uri"])
        target = (edge["target_namespace"], edge["target_uri"])
        if replacer in named and target != replacer:
            out.setdefault(target, replacer)
    return out


async def superseded(org: str, edges: Sequence[LinkRow]) -> frozenset[Key]:
    """The documents another live document replaces by one of `edges`, the live edges
    naming them (`replaces_naming`): those `serve` marks `replaced_by`, whoever may read
    the replacer and whether or not it is withheld from reads, so a hit's `current`
    prior and its mark agree. One read of the live ones among the replacers, with no
    readability read: its label condition leaves out a replacer a label hides from the
    reader. Nothing of a replacer is served, so the read is private work whose label
    scopes keep nothing on the request (`item_links_read.uncounted`,
    `namespace_labels.judged_apart`), as `serve` reads the replacers. A read that fails
    ranks no hit as replaced and marks the answer the server's, whatever private work the
    search runs this in (`fail_closed.keeping_unverified`), as `serve` takes a replacer no
    check judged as hidden: one it could not read may be one a label hides."""
    ends = (
        ((e["namespace"], e["source_uri"]), (e["target_namespace"], e["target_uri"])) for e in edges
    )
    pairs = [(replacer, target) for replacer, target in ends if replacer != target]
    if not pairs:
        return frozenset()
    # Imported here: the item links read reaches this module through its imports.
    from server.knowledge.app import item_links_read

    async def live_replacers() -> set[Address]:
        with namespace_labels.judged_apart():
            rows = await documents.page_documents(org, sorted({r for r, _ in pairs}))
        return {(r["namespace"], r["source_uri"]) for r in rows}

    with fail_closed.keeping_unverified():
        try:
            live = await item_links_read.uncounted(live_replacers())
        except Exception:  # noqa: BLE001 — a replacer the read could not judge ranks no hit as replaced, never fails the search
            fail_closed.note_answered_unverified()
            return frozenset()
    return frozenset(target for replacer, target in pairs if replacer in live)


async def read_links(
    org: str,
    docs: Sequence[Key],
    *,
    include_ended: bool = False,
    replaces: bool = False,
    replaced_by: bool = False,
    rests_on: bool = False,
) -> PageLinks | None:
    """`page_links` for a read of marks; None when it failed, after a degradation note."""
    try:
        return await page_links(
            org,
            docs,
            include_ended=include_ended,
            replaces=replaces,
            replaced_by=replaced_by,
            rests_on=rests_on,
        )
    except Exception as e:  # noqa: BLE001 — a failed links read leaves the sources out, never the marks
        degradations.partial("knowledge", "links_unread", error_summary(e))
        return None


async def serve_read(org: str, links: PageLinks | None) -> ServedLinks:
    """`serve` of what `read_links` read; LINKS_UNREAD when it read nothing or `serve`
    failed, after a degradation note."""
    if links is None:
        return LINKS_UNREAD
    try:
        return await serve(org, links)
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


async def named_sources(
    org: str, page: Key, sent: Sequence[DerivedFromIn], edges: Sequence[LinkRow]
) -> list[DerivedFromOut]:
    """The sources an agent's write of `page` names (`derived_from`, which an agent never
    names by `@me`) on the wire, as the reader may know of them: each at the revision
    named and in the state its new link would take now (`rules.new_state`; gone when
    nothing is at its address). A source the reader's write of the page could not record
    (`link_targets.usable_source`: deleted or named past its head, and no live edge of the
    page in `edges`, its live ones as `page_links` reads them, holds it at that revision)
    is unreadable, as that write refuses it. One read of their heads, then the readable
    ones' titles."""
    if not sent:
        return []
    named = [(link_targets.address(org, page[0], s.namespace, s.source_uri), s) for s in sent]
    targets = sorted({at for at, _ in named})
    readable, held = await asyncio.gather(
        link_targets.readable(org, targets), link_targets.heads(org, targets)
    )
    carried = {
        ((e["target_namespace"], e["target_uri"]), int(e["target_revision"]))
        for e in _of_kind(edges, "derived_from")
    }
    shown = await titles(org, sorted(readable)) if readable else {}
    out: list[ServedSource] = []
    for at, s in named:
        head = held.get(at)
        state = rules.new_state(head, s.revision) if head is not None else "gone"
        if (
            head is None
            or at not in readable
            or not link_targets.usable_source(head, s.revision, carried=(at, s.revision) in carried)
        ):
            out.append(ServedSource(False, state, *_UNSHOWN))
            continue
        now = head.revision if state != "live" else 0
        display = rules.display(*at, page[0])
        out.append(ServedSource(True, state, *at, display, shown.get(at, ""), s.revision, now))
    return derived_from_out(out)


async def ended(
    org: str,
    page: Key,
    edges: Sequence[LinkRow],
    *,
    sources: Sequence[DerivedFromIn] | None,
    field: Collection[Address] | None,
    frontmatter: Collection[Address],
) -> tuple[list[ReplacesOut], list[DerivedFromOut]]:
    """The links of `page` (its live `edges` of both kinds, as `page_links` reads them) a
    write ends (`rules.ended`: `sources` its `derived_from`, `field` the documents its
    `replaces` names, each None when not sent, `frontmatter` those its text names), as
    the reader may know of them: the documents the page stops replacing and the sources
    it stops recording. `serve`'s reads for the ended ones alone."""
    sent = None
    if sources is not None:
        sent = {link_targets.address(org, page[0], s.namespace, s.source_uri) for s in sources}
    ending = {
        e.edge_id
        for e in rules.ended(
            [document_links.facts(e) for e in edges],
            sources=sent,
            field=field,
            frontmatter=frontmatter,
        )
    }
    if not ending:
        return [], []
    served = await serve(org, PageLinks({page: [e for e in edges if e["edge_id"] in ending]}))
    return list(served.replaces.get(page, ())), derived_from_out(served.sources(page))


async def derived_from(org: str, docs: Sequence[Key]) -> dict[Key, list[DerivedFromOut]]:
    """Each of `docs`' sources on the wire as a read of its marks serves them: a source an
    open part names in the part's state, which only a part has for a source back to the
    text used. One edges read, then the sources and the open marks of `docs`, those the
    reader may read (`document_marks.open_reads`): a derived shadow's open mark another
    document left there names that document's part state and revisions. The open marks
    are read whatever edges were found, so whether that read holds the request's store
    figures back depends on no edge, whose row carries no label."""
    derived = await page_links(org, docs)
    served, held = await asyncio.gather(
        serve(org, derived), document_marks.open_reads(org, list(docs))
    )
    return {
        k: derived_from_out(
            served.sources(k, marks.open_source_parts(r.mark for r in held.get(k, ())))
        )
        for k in docs
    }


async def derived_into(
    org: str, docs: Sequence[Key], *, limit: int = DERIVED_INTO_LISTED
) -> dict[Key, Into]:
    """Each of `docs`: the live pages built from it that the reader reads, by address,
    at most `limit` (true: more exist); the pages they cannot read are not counted, nor
    are deleted ones, whose edges stay live. A read takes the first `limit + 1` keys of
    each document in the reverse table, as many documents a read as fit in NAMING_MAX
    keys, then the live edges at those keys; a document it leaves short of `limit + 1`
    pages, with keys left, reads on from the last key it took, twice as many keys each
    time up to NAMING_MAX, until it holds `limit + 1` or its keys end. A key decides
    where the next read starts whether or not its edge is live, so a key whose edge is
    gone is read past. No bound cuts what is listed or `more`: a page the reader may not
    read takes a place in a read. Every statement counts in no part of the request
    (`item_links_read.uncounted`): the reads take the keys of pages the reader may not
    read, which decide whether a document reads on and which pages' checks and titles
    are read. So each read's checks hold what they note (`link_targets.notes_held`) and
    give it back for the pages of its live edges up to the one that proves `more`, by
    address, or for every such page of a document that has none."""
    # Imported here: the item links read reaches this module through its imports.
    from server.knowledge.app import item_links_read

    return await item_links_read.uncounted(_derived_into(org, docs, limit))


async def _derived_into(org: str, docs: Sequence[Key], limit: int) -> dict[Key, Into]:
    into: dict[Key, list[DerivedIntoOut]] = {k: [] for k in docs}
    wanted, each = list(into), min(limit + 1, document_links.NAMING_MAX)
    after: dict[Key, document_links.Declaring] = {}  # the last key of each that reads on
    while wanted:
        reads: list[tuple[Sequence[Key], document_links.Declaring | None]]
        if after:
            reads = [((k,), after[k]) for k in wanted]
        else:
            fit = max(1, document_links.NAMING_MAX // each)
            reads = [(part, None) for part in batched(wanted, fit)]
        left: list[Key] = []
        # One read's edges at a time, at most NAMING_MAX, and of each document's pages the
        # first `limit + 1` by address, which decide what is listed and `more`: a later
        # read's pages sort after an earlier one's.
        for part, past in reads:
            taken = await document_links.reverse_keys(
                org, part, kind="derived_from", per_target=each, after=past
            )
            edges = await document_links.edges_at(org, taken, kind="derived_from")
            with link_targets.notes_held() as held:
                found = await _dependants(org, edges)
            for target, page in found:
                into[target].append(page)
            for k in part:
                into[k].sort(key=_address)
                del into[k][limit + 1 :]
                if len(taken[k]) == each and len(into[k]) <= limit:
                    left.append(k)
                    after[k] = taken[k][-1]
            # A document's reads take its keys in order from the start, and it reads on
            # while it holds at most `limit` pages, so the page that proves more,
            # `into[k][limit]`, is found in its last read. An earlier read gives back the
            # pages of all its live edges and the last read those up to that one: the same
            # pages with or without pages the reader may not read. A key whose edge is
            # gone names no page here.
            upto = {k: _address(into[k][limit]) for k in part if len(into[k]) > limit}
            kept: list[Key] = []
            for e in edges:
                doc = (e["target_namespace"], e["target_uri"])
                at = (e["namespace"], e["source_uri"])
                if doc not in upto or at <= upto[doc]:
                    kept.append(at)
            held.give_back(kept)
        wanted, each = left, min(each * 2, document_links.NAMING_MAX)
    return {k: (into[k][:limit], len(into[k]) > limit) for k in docs}


async def _dependants(org: str, edges: Sequence[LinkRow]) -> list[tuple[Key, DerivedIntoOut]]:
    """The live page each edge belongs to, when the reader reads it, with the source the
    edge names."""
    pages = {(e["namespace"], e["source_uri"]) for e in edges}
    readable = await link_targets.readable_rows(org, pages) if pages else set()
    live = await titles(org, sorted(readable)) if readable else {}
    return [
        (
            (e["target_namespace"], e["target_uri"]),
            DerivedIntoOut(
                namespace=e["namespace"],
                source_uri=e["source_uri"],
                title=live[(e["namespace"], e["source_uri"])],
                revision=int(e["target_revision"]),
                state=cast(Literal["live", "revised", "deleted"], e["state"]),
            ),
        )
        for e in edges
        if (e["namespace"], e["source_uri"]) in live
    ]


def _address(d: DerivedIntoOut) -> Key:
    return (d.namespace, d.source_uri)
