"""`glossary` on knowledge.search, experimental and off by default: a query that names a
governed definition by its term or an alias, as memory.search's term leg matches it, also
gets the passages that hold the definition's other names.

The definitions compared are those of `glossary_namespaces` (the addressed namespace when
it names none), each checked as a read before anything is searched. They are matched
while the ordinary search runs, and waited for at most `memory_term_leg_wait_ms` after it,
as memory.search waits for its term leg. When the namespaces name the name differently,
the answer lists the alternatives and adds nothing; when a namespace could not be matched
in full (`capped`, `timed_out`, `failed`), nothing is added either, as one of its unread
definitions may name it differently.

One lexical pass searches the names the definition holds (not those a definition promoted
later took from it) under the request's filters and namespaces. Of its hits, those that
hold a whole name and that the ordinary hits do not already hold go after the ordinary
hits, at most `GLOSSARY_SHARE` of `top_k`. Nothing is stored: each search reads the
definitions as they are at that moment.

A content search's glossary leg (`content_glossary`) starts the same match (`start_match`)
and takes the same decision (`decide`), so the two searches agree on what a query names.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from server.auth.context import current_auth
from server.core.background import create_deferred_task
from server.core.error_summary import error_summary
from server.core.hashing import query_text
from server.core.read_envelope import CoverageNotes
from server.knowledge.api.models_knowledge import (
    GlossaryDefinition,
    GlossaryResult,
    GlossaryStatus,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import gaps as gaps_app
from server.knowledge.app import hit_copies, permission_recheck, source_publication
from server.knowledge.app.facet_reads import FacetAsk
from server.knowledge.app.knowledge_search import resolve_search, run_checked_search
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.source_access import prepare
from server.knowledge.domain import mark_notes
from server.knowledge.domain.search_order import check_glossary
from server.memory.app.search.term_leg import NamedDefinitions, named_definitions
from server.memory.domain.definition_check import SharedDefinition
from server.memory.domain.definitions import Name, fold_name, joined_chars, name_start
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The most passages the glossary adds, as a share of `top_k` (at least one).
GLOSSARY_SHARE = 0.25

Matched = NamedDefinitions | GlossaryStatus


def glossary_room(top_k: int) -> int:
    """How many passages the glossary may add to a page of `top_k`."""
    return max(1, math.floor(GLOSSARY_SHARE * top_k))


async def compared_namespaces(input: KnowledgeSearchInput) -> list[str]:
    """The namespaces whose definitions `input` compares (`compared`)."""
    return await compared(input.org, input.namespace, input.glossary_namespaces)


async def compared(org: str, namespace: str, names: list[str] | None) -> list[str]:
    """The namespaces whose definitions a search addressed to `namespace` compares, `names`
    or `namespace` alone, each once, in the order named: AuthInsufficientError (403) for the
    first the caller may not read, as for `namespaces`."""
    out: list[str] = []
    for name in names or [namespace]:
        # `namespace` itself comes back alone; any other name is checked as a read.
        resolved = (await readable_namespaces(org, namespace, [name]))[-1]
        if resolved not in out:
            out.append(resolved)
    return out


def start_match(
    org: str, namespaces: list[str], query: str
) -> list[asyncio.Task[NamedDefinitions]]:
    """Each of `namespaces`' governed definitions that `query` names, matched from now on, a
    task a namespace."""
    tasks = [create_deferred_task(named_definitions(org, ns, query)) for ns in namespaces]
    for task in tasks:
        task.add_done_callback(_retrieved)
    return tasks


async def search(
    input: KnowledgeSearchInput,
    ordinary: Callable[[KnowledgeSearchInput], Awaitable[KnowledgeSearchOutput]],
) -> KnowledgeSearchOutput:
    """`ordinary(input)`, the answer without the glossary, with the passages the
    definition the query names brings in after its hits and a `glossary` block saying
    what was done. The request is checked (422), then every compared namespace as a read
    (403), before anything is searched."""
    check_glossary(search_mode=input.search_mode, order=input.order)
    namespaces = await compared_namespaces(input)
    tasks = start_match(input.org, namespaces, input.query)
    try:
        output = await ordinary(input)
        await asyncio.wait(tasks, timeout=settings.memory_term_leg_wait_ms / 1000)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    answer = await with_glossary(input, namespaces, [outcome(t) for t in tasks], output)
    # The ordinary search judged its own hits (`ordinary` records no miss): a passage the
    # glossary added answers the query too.
    if output.missed and not any(h.glossary_name for h in answer.results):
        gaps_app.record_miss(
            op="knowledge.search", org=input.org, namespace=input.namespace, query=input.query
        )
    return answer


def _retrieved(task: asyncio.Task[NamedDefinitions]) -> None:
    # A match no one reads (the ordinary search failed first) leaves no unread failure.
    if not task.cancelled():
        task.exception()


def withheld(reason: BaseException) -> None:
    degradations.partial("knowledge.search", "glossary_withheld", reason)


def outcome(task: asyncio.Task[NamedDefinitions]) -> Matched:
    """What one namespace's match found, or the status that withheld it."""
    if not task.done():
        task.cancel()
        withheld(TimeoutError())
        return "timed_out"
    if task.cancelled():
        withheld(asyncio.CancelledError())
        return "failed"
    if (e := task.exception()) is not None:
        withheld(e)
        log.warning("glossary matching failed, nothing added: %s", error_summary(e))
        return "failed"
    named = task.result()
    if named.status == "timed_out":  # the term leg's work bound
        withheld(TimeoutError())
    return named


@dataclass(frozen=True)
class Decision:
    """What the compared namespaces' matches decide, for both searches: the `glossary`
    block's status and receipts and, under `expanded`, the names every compared namespace's
    copy of the definition keeps in its order (`kept`), of them those the query holds
    (`held`), and the other names a search looks for (`names`, `other_names`)."""

    status: GlossaryStatus
    receipts: list[GlossaryDefinition] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)


def decide(query: str, compared: list[str], matched: list[Matched]) -> Decision:
    """The decision of `matched`, each compared namespace's match of `query`: a namespace
    not matched in full, or no match, adds nothing; a name the query holds that two
    namespaces define differently adds nothing and lists each definition; otherwise the
    first definition the first namespace that names one names applies, with every
    namespace's copy of it, by value."""
    statuses = {m if isinstance(m, str) else m.status for m in matched}
    limit = next((s for s in ("failed", "timed_out", "capped") if s in statuses), None)
    if limit is not None:
        return Decision(limit)
    named = [
        (ns, m) for ns, m in zip(compared, matched, strict=True) if isinstance(m, NamedDefinitions)
    ]
    if not any(m.definitions for _, m in named):
        return Decision("no_match")
    if alternatives := _disputed(query, named):
        return Decision("ambiguous", [_receipt(ns, d) for ns, d in alternatives])
    chosen = next(m.definitions[0] for _, m in named if m.definitions)
    copies = [(ns, m, d) for ns, m in named if (d := _first_copy(m, chosen.sha256)) is not None]
    receipts = [_receipt(ns, d) for ns, _, d in copies]
    # The names every namespace's copy keeps: a later definition may take one in one.
    kept = [m.names.get(d.memory_key, []) for _, m, d in copies]
    common = set.intersection(*({fold_name(n) for n in k} for k in kept))
    names = [n for n in kept[0] if fold_name(n) in common]
    held = held_names(query, names)
    return Decision("expanded", receipts, names, other_names(names, held), held)


async def with_glossary(
    input: KnowledgeSearchInput,
    compared: list[str],
    matched: list[Matched],
    output: KnowledgeSearchOutput,
) -> KnowledgeSearchOutput:
    """`output` with what `matched`, each compared namespace's match, brings in."""
    decision = decide(input.query, compared, matched)
    if decision.status != "expanded":
        return _answered(output, decision.status, decision.receipts)
    names = decision.names
    free, weak = _room_on_page(input.top_k, output.results)
    room = min(glossary_room(input.top_k), free + len(weak))
    try:
        added, notes = await _added(input, output, names, room) if names and room else ([], None)
    except Exception as e:  # noqa: BLE001 — the glossary's pass never fails the ordinary answer
        withheld(e)
        log.warning("glossary pass failed, nothing added: %s", error_summary(e))
        return _answered(output, "failed")
    # Past the free slots, each added passage takes the place of the lowest-ranked hit
    # no lexical or exact-key leg matched.
    dropped = {id(h) for h in weak[: max(0, len(added) - free)]}
    kept_hits = [h for h in output.results if id(h) not in dropped]
    return _answered(output, "expanded", decision.receipts, [*kept_hits, *added], notes)


def _first_copy(m: NamedDefinitions, sha256: str) -> SharedDefinition | None:
    return next((d for d in m.definitions if d.sha256 == sha256), None)


def _disputed(
    query: str, named: list[tuple[str, NamedDefinitions]]
) -> list[tuple[str, SharedDefinition]]:
    """The definitions behind each name the query holds that two compared namespaces give
    different values, each once; empty when they agree on every such name."""
    chars = joined_chars(query_text(query))
    folded = "".join(chars).casefold()
    by_name: dict[str, list[tuple[str, SharedDefinition]]] = {}
    for ns, m in named:
        for d in m.definitions:
            for n in m.names.get(d.memory_key, []):
                if name_start(chars, Name.of(n), folded) is not None:
                    by_name.setdefault(fold_name(n), []).append((ns, d))
    alternatives: list[tuple[str, SharedDefinition]] = []
    for holders in by_name.values():
        if len({d.sha256 for _, d in holders}) > 1:
            alternatives += [h for h in holders if h not in alternatives]
    return alternatives


def _room_on_page(top_k: int, served: list[_SearchHit]) -> tuple[int, list[_SearchHit]]:
    """The empty slots of a page of `top_k`, and the hits an added passage may take the
    place of, lowest-ranked first: those no lexical or exact-key leg matched. A hit that
    matched the query's words or keys is never displaced."""
    weak = [h for h in reversed(served) if h.lexical_score <= 0 and not h.keys_matched]
    return max(0, top_k - len(served)), weak


def _answered(
    output: KnowledgeSearchOutput,
    status: GlossaryStatus,
    receipts: list[GlossaryDefinition] | None = None,
    results: list[_SearchHit] | None = None,
    notes: CoverageNotes | None = None,
) -> KnowledgeSearchOutput:
    """`output` with the `glossary` block of `status`, serving `results` when the glossary
    changed them, with the coverage `notes` of the pass whose passages they add."""
    glossary = GlossaryResult(status=status, definitions=receipts or [])
    if results is None:
        return output.model_copy(update={"glossary": glossary})
    # The note and the copies' count speak of the hits served: an added passage may name
    # code or hold copies, a dropped one may have been the only one that did.
    answer = output.model_copy(
        update={
            "results": results,
            "glossary": glossary,
            "code_note": mark_notes.once_per_reply(results),
            "dedupe_collapsed": hit_copies.folds(results),
        }
    )
    if notes is not None:
        # In a new slot: the copy shares the ordinary output's, which keeps its own notes.
        answer._coverage_notes = CoverageNotes.joined(output._coverage_notes, notes)
    return answer


def other_names(names: list[str], held: list[str]) -> list[str]:
    """The names, each once by its folded form as first written, but those the query holds
    (`held`, `held_names` of `names`) and those a lexical search cannot find (no word of
    the tokenizer's length)."""
    unique: dict[str, str] = {}
    for n in names:
        unique.setdefault(fold_name(n), n)
    skip = set(held)
    return [n for n in unique.values() if n not in skip and knowledge_bm25.tokenize(n)]


async def _added(
    input: KnowledgeSearchInput, output: KnowledgeSearchOutput, names: list[str], room: int
) -> tuple[list[_SearchHit], CoverageNotes | None]:
    """The passages of one lexical pass over `names` that hold a whole name and that no
    hit of `output` serves: not its passage, nor a copy it lists, nor with `dedupe` one
    of its text or its link or of a seen hit's the search left out
    (`KnowledgeSearchOutput._seen_copies`), nor under `collapse_documents` another
    passage of its document. At most `room`, each marked with its name, with the pass's
    coverage notes, None when it adds none. The pass ranks by the names' words and takes
    the ordinary search's query vector for its distances, so it calls no embedder. Under
    `snippet_chars` it cuts each passage around the literal, else the names' words, the
    words that found it; the checks read each passage whole. It rechecks no access: a hit
    of an item the ordinary search's recheck found revoked is not added, nor kept among
    the copies folded into an added hit, and one added in the first rechecked places is
    named as unrechecked unless a recheck of the request admitted its item."""
    served = output.results
    extra = input.model_copy(
        update={
            "query": " ".join(names),
            "search_mode": "lexical",
            "match": "any",  # `match: "all"` asks for every word of the query, not the names'
            "rerank": "none",
            "narrow_spans": False,
            "glossary": False,
            "live_sources": [],
            # The ordinary search resolved and counted the facets: the pass keeps their
            # resolved filter alone (below).
            "facets": None,
            "facet_counts": None,
            "facet_values": None,
            # The ordinary hits may come back too: read past them.
            "top_k": min(settings.search_top_k_max, input.top_k + room),
            # Most of the pass's hits are never served: asking their sources would spend
            # past the `2n` items a recheck is bounded to.
            "recheck_permissions": 0,
        }
    )
    request = dataclasses.replace(
        await resolve_search(extra),
        gaps=False,
        query_vec=tuple(output.query_vec),
        facets=FacetAsk(filters=output._facet_filters),
    )
    plan = await prepare(input.org, list(request.namespaces), counts_left_out=True)
    checked = await run_checked_search(request, plan)
    prepared = [(n, Name.of(n)) for n in names]
    seen = {_passage(h, input) for h in served}
    # The pass folds its own head: its hit kept can be a copy a served hit lists, or one
    # of a served hit's text or link that the two searches' heads ranked apart.
    copies = {ref for h in served for ref in _refs(h)}
    shared = (
        {key for h in served for key in hit_copies.copy_keys(h)} | output._seen_copies
        if input.dedupe
        else set()
    )
    auth = current_auth()
    revoked = permission_recheck.revoked(auth)
    added: list[_SearchHit] = []
    for hit in checked.output.results:
        if len(added) == room:
            break
        key = _passage(hit, input)
        listed = not copies.isdisjoint(_refs(hit))
        copy = listed or not shared.isdisjoint(hit_copies.copy_keys(hit))
        # The whole passage: a snippet's window, placed by the names' words or the
        # literal, may leave the name out.
        if (
            key in seen
            or copy
            or hit._stored_at in revoked
            or (name := held_name(hit.passage_text, prepared)) is None
        ):
            continue
        hit.glossary_name = name
        added.append(hit)
        seen.add(key)
    # The pass folds its own copies, a revoked item's included: its address and title
    # would be served, and the copy counted, under a hit the pass adds.
    permission_recheck.without_copies(added, revoked)
    # The pass's documents are evidence of the answer only when one of its hits is served.
    if added:
        source_publication.retain(checked.proofs)
        notes = checked.output._coverage_notes
        if input.recheck_permissions:
            notes.add(permission_recheck.item_notes(added, auth))
        return added, notes
    checked.discard()  # nothing of the pass is served: neither its proofs nor its notes
    return added, None


def _refs(hit: _SearchHit) -> list[str]:
    """The refs of `hit` and of the copies folded into it."""
    return [hit.ref, *(alt.ref for alt in hit.alternates)]


def _passage(hit: _SearchHit, input: KnowledgeSearchInput) -> tuple[str, str, str]:
    """What one served hit stands for: its document when the search serves one hit per
    document, its section when it folds sections into one hit, else its chunk."""
    if input.collapse_documents:
        part = ""
    elif input.collapse_sections and hit.section:
        part = hit.section
    else:
        part = f"#{hit.chunk_idx}"
    return (hit.namespace, hit.source_uri, part)


def held_names(query: str, names: list[str]) -> list[str]:
    """The names of `names` that `query` holds whole, as written."""
    chars = joined_chars(query_text(query))
    folded = "".join(chars).casefold()
    return [n for n in names if name_start(chars, Name.of(n), folded) is not None]


def held_name(text: str, names: list[tuple[str, Name]]) -> str | None:
    """The first of `names` that `text` holds whole, as written, or None."""
    chars = joined_chars(query_text(text))
    folded = "".join(chars).casefold()
    return next((n for n, name in names if name_start(chars, name, folded) is not None), None)


def _receipt(namespace: str, d: SharedDefinition) -> GlossaryDefinition:
    return GlossaryDefinition(
        namespace=namespace,
        memory_key=d.memory_key,
        version=d.version,
        promotion_event=d.promotion_event,
        content_sha256=d.sha256,
    )
