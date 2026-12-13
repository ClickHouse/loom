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
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from collections.abc import Awaitable, Callable

from server.core.background import create_deferred_task
from server.core.error_summary import error_summary
from server.core.hashing import query_text
from server.knowledge.api.models_knowledge import (
    GlossaryDefinition,
    GlossaryResult,
    GlossaryStatus,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import source_publication
from server.knowledge.app.knowledge_search import resolve_search, run_checked_search
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.source_access import prepare
from server.knowledge.domain.documents import MAX_SEARCH_TOP_K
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
    """The namespaces whose definitions `input` compares, each once, in the order named:
    AuthInsufficientError (403) for the first the caller may not read, as for
    `namespaces`."""
    compared: list[str] = []
    for name in input.glossary_namespaces or [input.namespace]:
        # `namespace` itself comes back alone; any other name is checked as a read.
        resolved = (await readable_namespaces(input.org, input.namespace, [name]))[-1]
        if resolved not in compared:
            compared.append(resolved)
    return compared


async def search(
    input: KnowledgeSearchInput,
    ordinary: Callable[[KnowledgeSearchInput], Awaitable[KnowledgeSearchOutput]],
) -> KnowledgeSearchOutput:
    """`ordinary(input)`, the answer without the glossary, with the passages the
    definition the query names brings in after its hits and a `glossary` block saying
    what was done. The request is checked (422), then every compared namespace as a read
    (403), before anything is searched."""
    check_glossary(search_mode=input.search_mode, order=input.order)
    compared = await compared_namespaces(input)
    tasks = [create_deferred_task(named_definitions(input.org, ns, input.query)) for ns in compared]
    for task in tasks:
        task.add_done_callback(_retrieved)
    try:
        output = await ordinary(input)
        await asyncio.wait(tasks, timeout=settings.memory_term_leg_wait_ms / 1000)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    return await with_glossary(input, compared, [_outcome(t) for t in tasks], output)


def _retrieved(task: asyncio.Task[NamedDefinitions]) -> None:
    # A match no one reads (the ordinary search failed first) leaves no unread failure.
    if not task.cancelled():
        task.exception()


def _withheld(reason: BaseException) -> None:
    degradations.partial("knowledge.search", "glossary_withheld", reason)


def _outcome(task: asyncio.Task[NamedDefinitions]) -> Matched:
    """What one namespace's match found, or the status that withheld it."""
    if not task.done():
        task.cancel()
        _withheld(TimeoutError())
        return "timed_out"
    if task.cancelled():
        _withheld(asyncio.CancelledError())
        return "failed"
    if (e := task.exception()) is not None:
        _withheld(e)
        log.warning("glossary matching failed, nothing added: %s", error_summary(e))
        return "failed"
    named = task.result()
    if named.status == "timed_out":  # the term leg's work bound
        _withheld(TimeoutError())
    return named


async def with_glossary(
    input: KnowledgeSearchInput,
    compared: list[str],
    matched: list[Matched],
    output: KnowledgeSearchOutput,
) -> KnowledgeSearchOutput:
    """`output` with what `matched`, each compared namespace's match, brings in."""
    statuses = {m if isinstance(m, str) else m.status for m in matched}
    limit = next((s for s in ("failed", "timed_out", "capped") if s in statuses), None)
    if limit is not None:
        return _answered(output, limit)
    # One definition per namespace: the first the query names there. Namespaces whose
    # first differ in value are ambiguous, whether they define one name differently or
    # name two.
    found = [
        (ns, m, m.definitions[0])
        for ns, m in zip(compared, matched, strict=True)
        if isinstance(m, NamedDefinitions) and m.definitions
    ]
    if not found:
        return _answered(output, "no_match")
    receipts = [_receipt(ns, d) for ns, _, d in found]
    if len({d.sha256 for _, _, d in found}) > 1:
        return _answered(output, "ambiguous", receipts)
    # The names every namespace's copy keeps: a later definition may take one in one.
    kept = [m.names.get(d.memory_key, []) for _, m, d in found]
    held = set.intersection(*({fold_name(n) for n in k} for k in kept))
    names = other_names(input.query, [n for n in kept[0] if fold_name(n) in held])
    try:
        added = await _added(input, output.results, names) if names else []
    except Exception as e:  # noqa: BLE001 — the glossary's pass never fails the ordinary answer
        _withheld(e)
        log.warning("glossary pass failed, nothing added: %s", error_summary(e))
        return _answered(output, "failed")
    return _answered(output, "expanded", receipts, added)


def _answered(
    output: KnowledgeSearchOutput,
    status: GlossaryStatus,
    receipts: list[GlossaryDefinition] | None = None,
    added: list[_SearchHit] | None = None,
) -> KnowledgeSearchOutput:
    glossary = GlossaryResult(status=status, definitions=receipts or [])
    results = [*output.results, *(added or [])]
    return output.model_copy(update={"results": results, "glossary": glossary})


def other_names(query: str, names: list[str]) -> list[str]:
    """The names, each once by its folded form as first written, that `query` does not
    hold and that a lexical search can find (one word of the tokenizer's length at
    least)."""
    chars = joined_chars(query_text(query))
    folded = "".join(chars).casefold()
    unique: dict[str, str] = {}
    for n in names:
        unique.setdefault(fold_name(n), n)
    return [
        n
        for n in unique.values()
        if name_start(chars, Name.of(n), folded) is None and knowledge_bm25.tokenize(n)
    ]


async def _added(
    input: KnowledgeSearchInput, served: list[_SearchHit], names: list[str]
) -> list[_SearchHit]:
    """The passages of one lexical pass over `names` that hold a whole name and that no
    hit of `served` holds, at most `glossary_room`, each marked with its name."""
    room = glossary_room(input.top_k)
    extra = input.model_copy(
        update={
            "query": " ".join(names),
            "search_mode": "lexical",
            "match": "any",  # `match: "all"` asks for every word of the query, not the names'
            "rerank": "none",
            "narrow_spans": False,
            "glossary": False,
            "live_sources": [],
            # The ordinary hits may come back too: read past them.
            "top_k": min(MAX_SEARCH_TOP_K, input.top_k + room),
        }
    )
    request = dataclasses.replace(await resolve_search(extra), gaps=False)
    checked = await run_checked_search(request, await prepare(input.org, list(request.namespaces)))
    prepared = [(n, Name.of(n)) for n in names]
    seen = {_passage(h, input.collapse_sections) for h in served}
    added: list[_SearchHit] = []
    for hit in checked.output.results:
        if len(added) == room:
            break
        key = _passage(hit, input.collapse_sections)
        if key in seen or (name := held_name(hit.content, prepared)) is None:
            continue
        hit.glossary_name = name
        added.append(hit)
        seen.add(key)
    # The pass's documents are evidence of the answer only when one of its hits is served.
    if added:
        source_publication.retain(checked.proofs)
    else:
        checked.discard()  # nothing of the pass is served: neither its proofs nor its notes
    return added


def _passage(hit: _SearchHit, collapse: bool) -> tuple[str, str, str]:
    """What one served hit stands for: its section when the search folds sections into
    one hit, else its chunk."""
    part = hit.section if collapse and hit.section else f"#{hit.chunk_idx}"
    return (hit.namespace, hit.source_uri, part)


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
