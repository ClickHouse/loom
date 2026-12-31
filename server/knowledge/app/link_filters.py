"""A search's link filters as the documents its legs keep or leave out
(docs/architecture/links.md#filters).

`linked_to` keeps the documents a visible link reaches from the item or board it names,
a link whose attributes, masked by field class as the reader is served them, hold the
values it names when it names any, and `not_linked` leaves out each candidate document
that holds a visible link of its relations. Both read links as a links read serves them
(`item_links_read.node_links`), under the one authority rule: a link counts only when
the reader reads the item that asserts it and both its ends, so a link an unreadable
item asserts neither keeps nor leaves out a document, and no refusal counts one. The
rows a filter's answer is drawn from are noted on the run's record of the reader's reads.
A search compiles them once, before any leg reads, and refuses past a bound rather than
filter part of what it names: past `knowledge_links_traverse_max_nodes` links of the
item or candidates holding one, or past the candidates one `not_linked` reads, it
answers 422 with the narrowing to send.
The candidates are the documents of the namespaces searched and the mirrored copies a
search shows the reader: a mirror's copies are read apart, each page checked as it is
read (`item_links_read.visible`), and the bound counts the copies the check keeps.
When the finding records cannot be read, a link with a finding at an end or owned by one
counts for neither filter, and `degraded` names `knowledge: finding_records_unread`. A
link with a mined decision at an end counts only where the decision resolves for the
reader (`decision_ends.resolve`, as a links read shows it); when the decisions cannot be
read it counts for neither filter, and `degraded` names `knowledge: decisions_unread`. A
copy of a source past the withhold bound or withheld for an acknowledgement, and a
document a native withhold leaves out (`copy_freshness.Withheld.ahead_of_legs`), are no
candidates, as no leg reads them; a copy whose stamps could not be read is one, as a leg
that reads them later may serve it. A later page of the search reads the links of the
documents it serves again alone.
The filters read mirrored copies under the plan of their own links read
(`item_links_read.scope_for`), and a `linked_to` item in a namespace outside it under a
second one. The terms carry those plans, and every search run that takes the terms
continues them before its first read (`ReadPlan.follow`).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, Literal

from server.core import pg
from server.core.ch import caller_shaped, class_timeout_s, plain_reads, query_tag
from server.core.diagnostics import private_work
from server.core.errors import ValidationError
from server.core.instances import fleet_at_cached
from server.core.tag_sql import exact_tag_filter
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.api.models_links import LinkedTo, NotLinked
from server.knowledge.app import copy_freshness, field_masking, item_links_read
from server.knowledge.app.item_links_read import Address, LinkScope, NodeLinks, SeedRef
from server.knowledge.app.readable import readable_named
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.addresses import canonical, strip_mirror
from server.knowledge.domain.date_range import date_filters
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION, AuthorityTerms, LogicalLink
from server.knowledge.domain.kinds import github_boards
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.domain.sources import source_id_tag
from server.knowledge.store import item_links as store
from server.settings import LINK_NODES_MAX_SETTING, RELATION_ATTRIBUTES_MAX_SETTING, settings

if TYPE_CHECKING:
    from server.knowledge.app.source_access import ReadPlan

# not a setting: candidates read per page
WITNESS_CANDIDATES: Final = 1_000
# not a setting: pages one filter reads
WITNESS_PAGES_MAX: Final = 20
# What a search past a bound narrows by.
NARROW: Final = "kinds, sources, tags, uri_prefix or dates"

Direction = Literal["out", "in", "both"]


@dataclass(frozen=True, slots=True)
class LinkFilterTerms:
    """A search's link filters as the documents they keep and leave out, each
    `(namespace, source_uri)` as stored: a mirrored copy under its mirror and its own
    address."""

    # `linked_to`: the documents a visible link reaches; () keeps none; None = no such
    # filter.
    linked: tuple[Address, ...] | None = None
    # `not_linked`: the candidates holding a visible link; () leaves none out.
    unlinked: tuple[Address, ...] = ()
    # The plans the filters read mirrored copies under, which a search that takes the
    # terms continues (`ReadPlan.follow`); no part of the terms' value.
    plans: tuple[ReadPlan, ...] = field(default=(), compare=False, repr=False)

    def __deepcopy__(self, memo: dict[int, object]) -> LinkFilterTerms:
        # Immutable: a deep copy of the input it rides on shares it rather than copying
        # up to two node caps of addresses.
        return self


async def compile_link_filters(
    input: KnowledgeSearchInput,
    namespaces: Sequence[str],
    selection: SourceSelection | None,
    *,
    among: Collection[Address] | None = None,
) -> LinkFilterTerms:
    """`input`'s link filters over the documents its search reads, of `namespaces` and
    the sources `selection` keeps. A relation the addressed namespace's registry does not
    know, an address no link can name, more `linked_to.attributes` than a link carries or
    one no relation named declares is refused before any link read. An item the caller
    cannot read, or none at `linked_to`'s address, reaches nothing, as one with no links
    does. A row stored under a derived rule's name of the addressed namespace is no link:
    a rule's links are computed at read, so a filter naming one matches none. With
    `among`, the documents a later page of the search serves again, `not_linked` reads
    their links alone, under no bound: the page's first answer kept them under the
    bounds."""
    lt, nl = input.linked_to, input.not_linked
    if lt is None and nl is None:
        return LinkFilterTerms()
    with query_tag("knowledge.links.filter"), plain_reads():
        # Refused before any link read.
        ix = await load_relations(input.org, input.namespace)
        if lt is not None:
            _check_address(lt.address)
        lt_pairs = _pairs(ix, lt, "linked_to")
        nl_pairs = _pairs(ix, nl, "not_linked")
        if lt is not None and lt.attributes is not None:
            _check_attributes(ix, lt_pairs, lt.attributes)
        skip = ix.derived_names
        if among is not None:
            # A later page reads the links of the documents it serves again, in their
            # namespaces whatever its source filter selects now.
            namespaces = sorted({*namespaces, *(ns for ns, _ in among)})
        elif selection is not None and not selection.homes:
            namespaces = []  # the source filter selects no document to search
        # Before every live replica reads the link tables no link exists.
        if not namespaces or not await fleet_at_cached(LINK_STORE_MIGRATION):
            return LinkFilterTerms(None if lt is None else ())
        scope = await item_links_read.scope_for(input.org, input.namespace, also=namespaces)
        plans = [scope.plan]
        limit = settings.knowledge_links_traverse_max_nodes
        linked = None
        if lt is not None:
            linked = await _linked_to(input, scope, lt, lt_pairs, skip, limit, plans)
        unlinked: tuple[Address, ...] = ()
        if nl is not None and among is not None:
            unlinked = await _holding_among(scope, nl, nl_pairs, skip, among)
        elif nl is not None:
            candidates = _candidates(input, scope, namespaces, selection)
            unlinked = await _not_linked(scope, nl, nl_pairs, skip, candidates, limit)
    return LinkFilterTerms(linked, unlinked, tuple(plans))


def _pairs(
    ix: RelationIndex, sent: LinkedTo | NotLinked | None, field: str
) -> list[tuple[str, str]]:
    """The stored `(relation, direction)` pairs filter `field` reads: [] for every
    relation, or for no filter."""
    if sent is None:
        return []
    return item_links_read.stored_pairs(
        ix, sent.relations, sent.direction, field=f"{field}.relations"
    )


def _check_address(address: str) -> None:
    try:
        canonical(address)
    except ValueError:
        raise ValidationError(
            "linked_to.address is not an address a link can name: send an item's address "
            "as a search hit or a graph node names it",
            reason="link_filter_address",
            field="linked_to.address",
        ) from None


def _check_attributes(
    ix: RelationIndex, pairs: Sequence[tuple[str, str]], attributes: Collection[str]
) -> None:
    """Refuses more `attributes` than a link carries, or a name none of the relations of
    `pairs` declares, plain or as a member of a family (`relations.declared_attribute`), as no
    link of them holds it."""
    limit = settings.knowledge_relation_attributes_max
    if len(attributes) > limit:
        raise ValidationError(
            f"linked_to.attributes: more attributes than a link carries ({limit}, setting "
            f"{RELATION_ATTRIBUTES_MAX_SETTING}); name fewer",
            reason="limit_exceeded",
            field="linked_to.attributes",
            setting=RELATION_ATTRIBUTES_MAX_SETTING,
            limit=limit,
        )
    named = [rel for name in sorted({r for r, _ in pairs}) if (rel := ix.get(name)) is not None]
    for name in attributes:
        if not any(relations.declared_attribute(rel, name) is not None for rel in named):
            raise ValidationError(
                f"linked_to.attributes: no relation of linked_to.relations declares {name}; "
                "name the attributes they declare, as namespace.list_ontology lists them",
                reason="attribute_unknown",
                field="linked_to.attributes",
            )


async def _item_namespace(input: KnowledgeSearchInput, lt: LinkedTo) -> str | None:
    """The namespace `linked_to` reads its item in: the addressed one when unset, else
    the one it names (`@me` the caller's personal collection), gated as a read of its
    own; None for one the caller may not read."""
    if lt.namespace is None:
        return input.namespace
    read, _ = await readable_named(input.org, input.namespace, [lt.namespace])
    return read[0] if read else None


def _past_nodes(field: str, what: str, narrow: str, limit: int) -> ValidationError:
    """The refusal of a filter past the node cap: `narrow` is the narrowing to send, ''
    where none narrows and only the setting helps."""
    ask = f"{narrow}, or ask" if narrow else "ask"
    return ValidationError(
        f"{field}: {what} than one filter reads ({limit}, setting {LINK_NODES_MAX_SETTING}); "
        f"{ask} a platform admin to raise the setting",
        reason="limit_exceeded",
        field=field,
        setting=LINK_NODES_MAX_SETTING,
        limit=limit,
    )


async def _linked_to(
    input: KnowledgeSearchInput,
    scope: LinkScope,
    lt: LinkedTo,
    pairs: Sequence[tuple[str, str]],
    skip: Sequence[str],
    limit: int,
    plans: list[ReadPlan],
) -> tuple[Address, ...]:
    """The live documents the visible links of the item or board at `lt.address` reach
    whose attributes hold `lt.attributes`, none stored under a relation `skip` names, each
    the copy the read resolved its end to. The item's namespace widens `scope` for this
    read alone, so the links `not_linked` counts do not depend on it, and the plan of the
    widened scope joins `plans`. More than `limit` links refuse, counted before the
    attributes are matched, and at a board's address, whose items' links neither
    relations nor a direction narrows, the refusal names the setting alone; an entity
    end is no document. What the filter keeps is drawn from the item and every link it
    read, kept or not: their rows are noted on the run's record of the reader's reads
    (`item_links_read.served_rows`), so a write drawn from the search carries a labelled
    item's label set."""
    at = await _item_namespace(input, lt)
    if at is None:
        return ()
    if at not in scope.namespaces:
        also = {*scope.namespaces, at}
        scope = await item_links_read.scope_for(scope.org, input.namespace, also=also)
        plans.append(scope.plan)
    seed = await _seed(scope, lt.address, at)
    if seed is None:
        return ()
    terms = item_links_read.authority_terms(scope, lt.authority)
    got = (
        await item_links_read.node_links(
            scope,
            [seed],
            pairs,
            terms,
            limit,
            hub_degree=settings.knowledge_links_hub_degree,
            skip=skip,
            direction=lt.direction,
        )
    )[seed]
    if len(got.links) > limit:
        # A board's seed is stored at no address. Its items' `member_of` links all run
        # toward it, so neither relations nor a direction narrows them.
        if not seed.source_uri:
            raise _past_nodes("linked_to", "the board has more links", "", limit)
        narrow = "name relations or a direction"
        raise _past_nodes("linked_to", "the item has more links", narrow, limit)
    drawn = (r for link in got.links for r in item_links_read.served_rows(seed, got, link))
    item_links_read.note_served([seed.row, *drawn])
    links = [
        link for link in got.links if (end := got.resolved.get(link.link)) and end.state == "live"
    ]
    if lt.attributes is not None:
        links = await _holding_values(scope.org, seed, got, links, lt.attributes)
    return tuple(sorted({_end(got, link) for link in links}))


async def _seed(scope: LinkScope, address: str, at: str) -> SeedRef | None:
    """What `linked_to` reads the links of: the board at a board's address, which no item
    stands for, else the item at `address` in namespace `at` the reader may read live;
    None for none."""
    board = canonical(address)
    if github_boards.board_at(board) is not None:
        return item_links_read.board_seed(scope.org, board, at)
    seeds, _ = await item_links_read.seed_refs(
        scope, [(at, f) for f in document_addresses(address)]
    )
    return seeds[0] if seeds else None


def _end(got: NodeLinks, link: LogicalLink) -> Address:
    end = got.resolved[link.link]
    return (end.namespace, end.source_uri)


async def _holding_values(
    org: str,
    seed: SeedRef,
    got: NodeLinks,
    links: Sequence[LogicalLink],
    wanted: Mapping[str, str | list[str]],
) -> list[LogicalLink]:
    """Those of `links`, read into `got`, whose attributes hold each value of `wanted`
    exactly, or one value of a list, as the reader is served them on an edge: masked
    under the items the edge records (`item_links_read.masked_under`), joined
    (`field_masking.masked_attributes`), so a value of a field class hidden from the
    reader matches only as `masked`, which is all a links read shows of it. A masking
    that cannot be read refuses the search (`FieldClassesUnavailable`)."""
    allowed = {name: {v} if isinstance(v, str) else set(v) for name, v in wanted.items()}
    # Masking renames nothing, so a link that lacks a name sent never matches.
    named = [link for link in links if allowed.keys() <= link.attributes.keys()]
    served = await field_masking.masked_attributes(
        org,
        [
            (item_links_read.masked_under(seed, link, got.resolved[link.link]), link.attributes)
            for link in named
        ],
    )
    return [
        link
        for link, attributes in zip(named, served, strict=True)
        if all(attributes[name] in values for name, values in allowed.items())
    ]


def _candidates(
    input: KnowledgeSearchInput,
    scope: LinkScope,
    namespaces: Sequence[str],
    selection: SourceSelection | None,
) -> tuple[store.CandidateFilter, store.CandidateFilter | None]:
    """The documents `input`'s legs may read, a superset, as the two reads of
    `_not_linked`, both under the filters a document row answers as its chunks do, its
    date bounds as the legs read them: those of `namespaces`, and the copies in the
    mirrors of the sources registered there that the reader's plan binds and the source
    filter keeps, None when it keeps none. The read of mirrors takes those sources'
    `source-id:` tags and, outside the Postgres authority, the stored keys that may admit
    the reader or the tags of the observed sources it presents to, whose copies store no
    key, as a mirror's discovery statements take them."""
    searched = store.CandidateFilter(
        namespaces=tuple(sorted(set(namespaces))),
        source_homes=selection.homes if selection is not None else (),
        tags=exact_tag_filter(input.tags, every=input.tags_every, exclude=input.exclude_tags),
        uri_prefixes=tuple(input.uri_prefix),
        **date_filters(input),
    )
    bound = {
        (mirror, source_id_tag(sid))
        for (mirror, sid), registered in scope.plan.sources.items()
        if registered in namespaces
    }
    if selection is not None:
        bound &= set(selection.homes)  # a mirrored source's home is its mirror and that tag
    if not bound:
        return searched, None
    return searched, replace(
        searched,
        namespaces=tuple(sorted({mirror for mirror, _ in bound})),
        source_tags=tuple(sorted({tag for _, tag in bound})),
        access_keys=None if pg.enabled() else tuple(scope.plan.discovery_keys()),
        observed_tags=tuple(scope.plan.discovery_tags()),
    )


async def _not_linked(
    scope: LinkScope,
    nl: NotLinked,
    pairs: Sequence[tuple[str, str]],
    skip: Sequence[str],
    candidates: tuple[store.CandidateFilter, store.CandidateFilter | None],
    limit: int,
) -> tuple[Address, ...]:
    """The candidates the reader is shown that hold a visible link of `pairs`, none
    stored under a relation `skip` names. Every candidate is read before any link, in two
    reads: the documents of the namespaces searched (`_candidate_pages`), then the
    mirrored copies a search shows the reader (`_shown_copies`), so a search past the
    candidates one filter reads refuses at the cost of those reads alone. The documents
    are then checked a page at a time (`_readable`), and the links of the candidates
    kept are read a page of whole candidates at a time, so neither a counted statement
    nor where a page of links ends follows a document the request withholds, which the
    first read keeps. More than `limit` candidates holding a link refuse rather than
    leave out part of them. When the finding records cannot be read, a link with a
    finding at an end or owned by one counts for neither filter
    (`findings.resolve_records`), nor, when the decisions cannot be read, one with a
    decision at an end (`decision_ends.resolve`)."""
    searched, mirrors = candidates
    terms = item_links_read.authority_terms(scope, nl.authority)
    pages = await _candidate_pages(scope.org, searched)
    room = WITNESS_PAGES_MAX * WITNESS_CANDIDATES - sum(len(rows) for rows in pages)
    copies = await _shown_copies(scope, mirrors, room)
    # The copies are those their check kept: their links are read with no second check.
    kept = [row for rows in pages for row in await _readable(scope, rows)] + copies
    holding: set[Address] = set()
    for part in batched(kept, WITNESS_CANDIDATES):
        holding |= await _linked(scope, part, pairs, skip, terms, nl.direction)
        if len(holding) > limit:
            raise _past_holders(limit)
    return tuple(sorted(holding))


def _past_holders(limit: int) -> ValidationError:
    return _past_nodes(
        "not_linked", "more documents hold such a link", f"narrow the search by {NARROW}", limit
    )


async def _holding_among(
    scope: LinkScope,
    nl: NotLinked,
    pairs: Sequence[tuple[str, str]],
    skip: Sequence[str],
    among: Collection[Address],
) -> tuple[Address, ...]:
    """Those of `among` the reader may read that hold a visible link of `pairs` now, none
    stored under a relation `skip` names."""
    heads = await item_links_read.head_rows(scope.org, among)
    terms = item_links_read.authority_terms(scope, nl.authority)
    readable = await _readable(scope, list(heads.values()))
    return tuple(sorted(await _linked(scope, readable, pairs, skip, terms, nl.direction)))


async def _candidate_pages(
    org: str, candidates: store.CandidateFilter
) -> list[list[dict[str, Any]]]:
    """Every candidate of `candidates`, the documents of the namespaces searched, in key
    order, WITNESS_CANDIDATES a page, less what their withhold leaves out ahead of the
    legs (`_withheld`). One past WITNESS_PAGES_MAX pages refuses, read by a page of one.
    The statements count in no part of the request's work (`item_links_read.uncounted`):
    the withhold keeps the copies whose stamps could not be read, which the request
    withholds, so the statements' rows and bytes, and how many pages they take, follow
    copies the caller cannot read."""
    exclude = await _withheld(org, candidates)
    pages: list[list[dict[str, Any]]] = []
    after: Address = ("", "")
    for page in range(WITNESS_PAGES_MAX + 1):
        past = page == WITNESS_PAGES_MAX
        with caller_shaped(narrow=NARROW):
            rows = await item_links_read.uncounted(
                store.witness_candidates(
                    org,
                    candidates,
                    after=after,
                    n=1 if past else WITNESS_CANDIDATES,
                    exclude=exclude,
                )
            )
        if rows and past:
            raise _past_candidates()
        if rows:
            pages.append(rows)
        if len(rows) < WITNESS_CANDIDATES:
            break
        after = _address(rows[-1])
    return pages


async def _withheld(org: str, candidates: store.CandidateFilter) -> Callable[[dict[str, Any]], str]:
    """The term that leaves out of a candidate read what the withhold of its own
    namespaces leaves out ahead of the legs (`Withheld.ahead_of_legs`), so the read of
    mirrors carries no native withhold's term of the namespaces searched."""
    held = await copy_freshness.withheld(org, candidates.namespaces)
    return held.ahead_of_legs().sql


def _refused(why: str) -> ValidationError:
    """The refusal of a search whose candidates one `not_linked` does not read."""
    return ValidationError(
        f"not_linked: {why}; narrow it by {NARROW}",
        reason="link_filter_candidates",
        field="not_linked",
    )


def _past_candidates() -> ValidationError:
    return _refused(
        f"the search has more than {WITNESS_PAGES_MAX * WITNESS_CANDIDATES} candidate "
        "documents, more than one filter reads"
    )


def _clock() -> float:
    """The clock a read of mirrors is timed by."""
    return time.monotonic()


def _address(row: Mapping[str, Any]) -> Address:
    return (str(row["namespace"]), str(row["source_uri"]))


async def _shown_copies(
    scope: LinkScope, mirrors: store.CandidateFilter | None, room: int
) -> list[dict[str, Any]]:
    """The copies of `mirrors` that search and listing show the reader, in key order,
    less what their withhold leaves out ahead of the legs (`_withheld`): each page of
    WITNESS_CANDIDATES is checked as it is read (`item_links_read.visible`), and only the
    copies the check keeps are candidates, so a copy that is absent, deleted, not
    readable, or readable and not shown is none. The first copy kept past `room`
    refuses. The pages run within the time one caller-shaped read may run, the
    statements, the checks and the wait of the plan's asks together, and a page that
    would start past it refuses; 0 is no ceiling. No copy for no mirror, nor for a plan
    that failed or could not be read, before the read or during it: such a plan is shown
    no copy."""
    plan = scope.plan
    if mirrors is None or plan.failed or plan.unread:
        return []
    exclude = await _withheld(scope.org, mirrors)
    ceiling_s = settings.ch_caller_shaped_max_execution_s or class_timeout_s("read")
    started = _clock()
    kept: list[dict[str, Any]] = []
    after: Address = ("", "")
    while True:
        # The statement alone runs under the caller-shaped ceilings, as the first read's, and
        # as private work, as a mirror leg of search does.
        with caller_shaped(narrow=NARROW), private_work():
            rows = await store.witness_candidates(
                scope.org, mirrors, after=after, n=WITNESS_CANDIDATES, exclude=exclude
            )
        shown = await item_links_read.visible(scope.org, scope, rows)
        if plan.failed or plan.unread:
            return []
        kept += [row for row in rows if _address(row) in shown]
        if len(kept) > room:
            raise _past_candidates()
        if len(rows) < WITNESS_CANDIDATES:
            return kept
        if ceiling_s > 0 and _clock() - started > ceiling_s:
            raise _refused(
                "the search's candidate documents take longer to read than one read may run"
            )
        after = _address(rows[-1])


async def _readable(scope: LinkScope, rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Those of `rows`, documents a read found, the reader may read, in order. The check
    counts in no part of the request's work (`item_links_read.uncounted`): whether it
    checks a namespace and reads its withheld copies follows the rows it is given, which
    may be documents the request withholds."""
    readable = await item_links_read.uncounted(item_links_read.visible(scope.org, scope, rows))
    return [row for row in rows if _address(row) in readable]


async def _linked(
    scope: LinkScope,
    rows: Sequence[Mapping[str, Any]],
    pairs: Sequence[tuple[str, str]],
    skip: Sequence[str],
    terms: AuthorityTerms,
    direction: Direction,
) -> set[Address]:
    """Those of `rows`, candidates their check kept, that hold a visible link of `pairs`,
    none stored under a relation `skip` names: each a seed of `node_links`, which stops
    it at its first. A candidate left out is left out on the word of its own row and of
    the rows its first link draws on, which are noted on the run's record of the reader's
    reads (`item_links_read.served_rows`): a labelled document behind it then labels a
    write drawn from the search."""
    refs: list[SeedRef] = []
    for row in rows:
        ns, uri = _address(row)
        address = strip_mirror(uri, list(row.get("tags") or ()))
        refs.append(SeedRef(ns, uri, address, ns, (), row=item_links_read.served_row(scope, row)))
    if not refs:
        return set()
    seeds = [ref for ref in await item_links_read.with_keys(scope.org, refs) if ref.keys]
    hub_degree = settings.knowledge_links_hub_degree
    found: set[Address] = set()
    # Copies of one address are each their own seed, read in separate calls: a links read
    # gives a key's rows to one seed, and copies of one address share its key.
    for part in item_links_read.disjoint(seeds):
        got = await item_links_read.node_links(
            scope, part, pairs, terms, 0, hub_degree=hub_degree, skip=skip, direction=direction
        )
        held = [s for s in part if got[s].links]
        item_links_read.note_served(
            r
            for s in held
            for link in got[s].links
            for r in item_links_read.served_rows(s, got[s], link)
        )
        found |= {(s.namespace, s.source_uri) for s in held}
    return found
