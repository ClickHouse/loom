"""Opt-in one-hop retrieval for knowledge.search. A link is a candidate, never a grant."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator, Sequence
from contextlib import nullcontext

from server.auth.context import current_auth
from server.auth.fail_closed import keeping_unverified
from server.core import ifc, request_work
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.read_envelope import CoverageNotes
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    LinkAlert,
    _SearchHit,
)
from server.knowledge.api.models_links import ExpandLinks
from server.knowledge.app import (
    coverage_tally,
    field_masking,
    hit_copies,
    hit_documents,
    knowledge_search,
    links_expand,
    links_read,
    permission_recheck,
    source_access,
    source_publication,
)
from server.knowledge.app.facet_reads import FacetAsk
from server.knowledge.app.hit_documents import stored_at
from server.knowledge.app.link_filters import LinkFilterTerms
from server.knowledge.domain import check_rules, link_ranking, mark_notes
from server.knowledge.domain.link_ranking import Document, Edges
from server.knowledge.store import document_parses
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.settings import settings

# A relative address and its root fallback are two ways to resolve one link.
Addresses = tuple[Document, ...]
_RELATIONS = ("contradicts", "corroborates", "extends", "extended_by")


async def _markdown(org: str, hits: Sequence[_SearchHit]) -> dict[Document, list[Addresses]]:
    """Only current parses of the text the search served. An address in masked
    text must not influence which other documents are returned. A role check over a
    served hit's namespace that could not verify leaves its links out, and its mark
    reaches the request through the private work the expansion runs in
    (`fail_closed.keeping_unverified`).
    """
    revisions = {stored_at(h): h.revision for h in hits}
    if not revisions:
        return {}
    with keeping_unverified():
        masking = await field_masking.masking_for(org, {ns for ns, _ in revisions})
    keys = [k for k in revisions if not masking.names(k[0])]
    rows = await hit_documents.page_rows(org, keys) if keys else []
    heads = {
        (r["namespace"], r["source_uri"]): (r["content_sha256"], r["version"])
        for r in rows
        if r["revision"] == revisions[(r["namespace"], r["source_uri"])]
        and r["hidden_json"] in ("", "[]")
    }
    links = await document_parses.link_targets(
        org, heads, links_since=check_rules.LINKS_SINCE_PARSE_VERSION
    )
    return {
        key: [
            tuple((ns or key[0], uri) for uri in (primary, alt) if uri)
            for ns, primary, alt in links.get(key, ())
        ]
        for key in revisions
    }


def _resolve(links: list[Addresses], visible: set[Document]) -> set[Document]:
    found = set()
    for options in links:
        for target in options:
            if target in visible:
                found.add(target)
                break
    return found


def _add_replacement(hit: _SearchHit, neighbors: dict[Document, str]) -> None:
    # A document declares what it replaces. Follow that edge in reverse only.
    repl = hit.replaced_by
    if repl and repl.readable:
        dest = (repl.namespace, repl.source_uri)
        if dest != stored_at(hit):
            neighbors[dest] = "supersedes"


async def _edges(input: KnowledgeSearchInput, seeds: list[_SearchHit]) -> Edges:
    # Read strong links with the fetch's visibility and field masking. Keep the
    # caller's expand.links request independent of the links used for ranking.
    copies = [h.model_copy() for h in seeds]
    expanding = links_expand.Expanding(
        ExpandLinks(relations=list(_RELATIONS)),
        settings.knowledge_links_expand_max,
        (),
        registered_only=True,
    )
    # Discovery reads must not count as withheld search results.
    with coverage_tally.collect():
        coverage = await links_expand.decorate(
            input.org, input.namespace, expanding, copies, op="knowledge.search"
        )
    if coverage and coverage.state == "unavailable":
        degradations.partial("knowledge", "link_graph_unavailable", "typed links unavailable")
    edges: Edges = {}
    for hit in copies:
        key = stored_at(hit)
        found: dict[Document, str] = {}
        for item in hit.linked or ():
            node, edge = item.node, item.edge
            dest = node._stored_at
            if not dest or dest == key or node.state != "live" or edge.authority != "strong":
                continue
            relation = edge.relation
            if relation in _RELATIONS:
                if relation == "extended_by":
                    relation = "extends"
                if link_ranking.WEIGHTS[relation] > link_ranking.WEIGHTS.get(
                    found.get(dest, ""), 0
                ):
                    found[dest] = relation
        _add_replacement(hit, found)
        edges[key] = found
    return edges


def _markdown_candidates(
    links: dict[Document, list[Addresses]], targets: set[Document], direct: set[Document]
) -> Iterator[Document]:
    """Give each link a chance before spending spare slots on alternate addresses."""
    fallbacks: dict[Document, None] = {}
    for group in links.values():
        for options in group:
            if not options or options[0] in direct:
                continue
            eligible = [t for t in options if t in targets]
            if eligible:
                yield eligible[0]
                for fallback in eligible[1:]:
                    fallbacks[fallback] = None
    yield from fallbacks


async def _search_neighbors(
    input: KnowledgeSearchInput,
    output: KnowledgeSearchOutput,
    targets: set[Document],
    edges: Edges,
    links: dict[Document, list[Addresses]],
) -> knowledge_search.CheckedSearch | None:
    """Read passages by their stored addresses under the ordinary search's filters,
    source plan and audience. Reuse the original vector even on a lexical seed search.
    """
    if not targets or not output.query_vec:
        return None
    extra = input.model_copy(
        update={
            "link_graph": False,
            "glossary": False,
            "glossary_namespaces": [],
            "live_sources": [],
            "search_mode": "semantic",
            "match": "any",  # Only the seeds need all the query words.
            "rewrite": "off",
            "literal": "off",
            "rerank": "none",
            "narrow_spans": False,
            "top_k": settings.search_top_k_max,
            "collapse_documents": True,
            "facet_counts": None,
            "facet_values": None,
            "facets": None,
            "recheck_permissions": 0,
        }
    )
    resolved = await knowledge_search.resolve_search(extra)
    terms: LinkFilterTerms = resolved.input._links or LinkFilterTerms()
    targets = targets.difference(terms.unlinked)
    if terms.linked is not None:
        targets.intersection_update(terms.linked)
    if not targets:
        return None
    plan = await source_access.prepare(input.org, list(resolved.namespaces), counts_left_out=True)
    readable = set(resolved.namespaces) | {ns for ns, _ in plan.discovery_sources}
    targets = {t for t in targets if t[0] in readable}
    if not targets:
        return None
    if len(targets) > settings.knowledge_links_traverse_max_nodes:
        degradations.partial("knowledge", "link_graph_cut", "too many candidate documents")
        return None
    if len(targets) > resolved.input.top_k:
        degradations.partial("knowledge", "link_graph_cut", "candidate page full")
        # Give readable typed links a place before semantic distance cuts the page.
        # The final ranking also accounts for the links the candidates carry.
        ranked = link_ranking.rank(list(edges), edges, {t: set() for t in targets})
        if ranked:
            page = {n.document for n in ranked[: resolved.input.top_k]}
            direct = {stored_at(h) for h in output.results}
            for address in _markdown_candidates(links, targets, direct):
                if len(page) == resolved.input.top_k:
                    break
                page.add(address)
            targets = page
    if len(targets) == 1:
        resolved.input.top_k = 1
    resolved.input._links = dataclasses.replace(terms, linked=tuple(sorted(targets)))
    request = dataclasses.replace(
        resolved,
        gaps=False,
        query_vec=tuple(output.query_vec),
        facets=FacetAsk(filters=output._facet_filters),
    )
    return await knowledge_search.run_checked_search(request, plan)


def _eligible(
    output: KnowledgeSearchOutput,
    checked: knowledge_search.CheckedSearch,
    targets: set[Document],
    dedupe: bool,
) -> dict[Document, _SearchHit]:
    revoked = permission_recheck.revoked(current_auth())
    seen = {h.ref for h in output.results} | {a.ref for h in output.results for a in h.alternates}
    hits: dict[Document, _SearchHit] = {}
    for hit in checked.output.results:
        key = stored_at(hit)
        if (
            key not in targets
            or key in revoked
            or hit.ref in seen
            or any(a.ref in seen for a in hit.alternates)
            or hit.noise
        ):
            continue
        if dedupe and not output._seen_copies.isdisjoint(hit_copies.copy_keys(hit)):
            continue
        hits.setdefault(key, hit)
    return hits


def _replaceable(hit: _SearchHit) -> bool:
    return not (
        hit.glossary_name
        or hit.lexical_score > 0
        or hit.keys_matched
        or "words" in hit.matched_by
        or "literal" in hit.matched_by
    )


def _alert_targets(hit: _SearchHit, edges: Edges) -> dict[Document, str]:
    """A hit can name a readable replacement even beyond the traversal seed limit."""
    targets = {
        target: kind
        for target, kind in edges.get(stored_at(hit), {}).items()
        if kind in ("contradicts", "supersedes")
    }
    _add_replacement(hit, targets)
    return targets


def _place(
    top_k: int,
    hits: list[_SearchHit],
    edges: Edges,
    candidates: dict[Document, _SearchHit],
    outgoing: dict[Document, set[Document]],
    *,
    machine_authored: str = "demote",
) -> tuple[list[_SearchHit], list[_SearchHit]]:
    """Keep the first result, strong matches and every seed supporting a chosen neighbor."""
    kept = list(hits)
    added: list[_SearchHit] = []
    protected = {stored_at(hits[0])}
    # Do not lose an existing alert in order to introduce an unrelated neighbor.
    direct = {stored_at(h): h for h in reversed(hits)}
    for key, hit in direct.items():
        for target in _alert_targets(hit, edges):
            if target in direct:
                protected.update((key, target))
    ranked = link_ranking.rank([stored_at(h) for h in hits], edges, outgoing)
    demote = machine_authored == "demote"
    if demote:
        ranked.sort(key=lambda n: ifc.machine_authored(candidates[n.document].author_kind))
    for n in ranked:
        if len(added) >= max(1, top_k // 4):
            break
        if not n.seeds.issubset({stored_at(h) for h in kept}):
            continue
        if len(kept) + len(added) >= top_k:
            must_keep = protected | n.seeds
            machine = demote and ifc.machine_authored(candidates[n.document].author_kind)
            for i in reversed(range(len(kept))):
                hit = kept[i]
                key = stored_at(hit)
                if key in must_keep and hit is direct[key]:
                    continue
                if machine and not ifc.machine_authored(hit.author_kind):
                    continue
                if _replaceable(hit):
                    kept.pop(i)
                    break
            else:
                continue
        protected.update(n.seeds)
        added.append(
            candidates[n.document].model_copy(
                update={"link_score": n.score, "ranked_by": "link_graph"}
            )
        )
    return kept, added


async def _fold_page(
    input: KnowledgeSearchInput,
    direct: list[_SearchHit],
    kept: list[_SearchHit],
    added: list[_SearchHit],
) -> list[_SearchHit]:
    """Fold across passes before giving up a place for a linked passage."""
    hits = direct + added
    rows = await links_read.replaces_naming(
        input.org, list(dict.fromkeys(stored_at(h) for h in hits))
    )
    page = hit_copies.fold_copies(
        [h.model_copy() for h in hits],
        replaced=hit_copies.replaced_among_hits(hits, rows),
        lifecycles=None,
        ranked=True,
    )
    # Identical text inherits the original scores. The link still brought
    # the replacement onto this page.
    for hit in page:
        if hit.link_score is not None:
            hit.ranked_by = "link_graph"
    # A fold may have freed a slot. Drop only as many of the proposed
    # displacements as still necessary, starting with the lowest-ranked.
    protected = {h.ref for h in kept + added}
    for i in reversed(range(len(page))):
        if len(page) <= input.top_k:
            break
        hit = page[i]
        if hit.ref not in protected and not any(a.ref in protected for a in hit.alternates):
            page.pop(i)
    return page


def _alerts(results: list[_SearchHit], edges: Edges) -> None:
    """Only name hits still on the page after folding replacements."""
    refs = {stored_at(h): h.ref for h in reversed(results)}
    for i, hit in enumerate(results):
        alerts = [
            LinkAlert(
                relation="supersedes" if kind == "supersedes" else "contradicts", ref=refs[other]
            )
            for other, kind in sorted(_alert_targets(hit, edges).items())
            if refs.get(other)
        ]
        if alerts:
            results[i] = hit.model_copy(update={"link_alerts": alerts})


async def _expand(
    input: KnowledgeSearchInput, output: KnowledgeSearchOutput
) -> KnowledgeSearchOutput:
    if input.top_k == 1:
        return output
    direct: dict[Document, _SearchHit] = {}
    for hit in output.results:
        direct.setdefault(stored_at(hit), hit)
    seeds = list(direct.values())[: settings.knowledge_links_traverse_max_seeds]
    edges = await _edges(input, seeds)
    # Even on a full page, two direct results can warrant an alert.
    room = len(output.results) < input.top_k or any(_replaceable(h) for h in output.results[1:])
    links = await _markdown(input.org, seeds) if room else {}
    targets = {t for neighbors in edges.values() for t in neighbors}
    targets.update(t for group in links.values() for options in group for t in options)
    targets.difference_update(direct)
    checked = (
        await _search_neighbors(input, output, targets, edges, links) if room and targets else None
    )
    try:
        candidates = _eligible(output, checked, targets, input.dedupe) if checked else {}
        visible = direct.keys() | candidates.keys()
        for key, group in links.items():
            for dest in _resolve(group, visible) - {key}:
                edges[key].setdefault(dest, "references")
        chosen = {t for neighbors in edges.values() for t in neighbors}
        candidates = {k: h for k, h in candidates.items() if k in chosen}
        visible = direct.keys() | candidates.keys()
        onward = await _markdown(input.org, list(candidates.values())) if candidates else {}
        outgoing = {key: _resolve(group, visible) for key, group in onward.items()}
        kept, added = _place(
            input.top_k,
            output.results,
            edges,
            candidates,
            outgoing,
            machine_authored=input.machine_authored,
        )
        permission_recheck.without_copies(added, permission_recheck.revoked(current_auth()))
        results = kept + added
        if input.dedupe and added:
            results = await _fold_page(input, output.results, kept, added)
    except BaseException:
        if checked:
            checked.discard()
        raise
    notes = output._coverage_notes
    if checked and added:
        source_publication.retain(checked.proofs)
        notes = CoverageNotes.joined(notes, checked.output._coverage_notes)
        if input.recheck_permissions:
            notes.add(permission_recheck.item_notes(added, current_auth()))
    elif checked:
        checked.discard()
    results = knowledge_search.machine_order(results, input.machine_authored)
    _alerts(results, edges)
    answer = output.model_copy(
        update={
            "results": results,
            "dedupe_collapsed": hit_copies.folds(results),
            "code_note": mark_notes.once_per_reply(results),
        }
    )
    answer._coverage_notes = notes
    return answer


async def expand(
    input: KnowledgeSearchInput, output: KnowledgeSearchOutput
) -> KnowledgeSearchOutput:
    try:
        async with asyncio.timeout(request_time_left_s("knowledge.search")):
            with private_work() if request_work.mirror_marked() else nullcontext():
                return await _expand(input, output)
    except Exception as e:  # noqa: BLE001 — an unavailable graph leaves the ordinary results intact
        with private_work() if request_work.mirror_marked() else nullcontext():
            degradations.partial("knowledge", "link_graph_unavailable", error_summary(e))
        return output
