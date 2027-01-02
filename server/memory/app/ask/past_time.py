"""memory.ask at a past record time or about a world time.

The ask answers from what a search at that time returns
(`server.memory.app.search.past_time.search_at`) and from nothing else: no knowledge
passage, whole-document or corpus route, record, precedent, cascade, reinforcement or
response cache takes part, and none is written. With no hit, or no hit served with its
text, it abstains without a model call. The model is given the hits served with their
text and the instant asked as its now, less those probation holds out: an `external`
version no attestation of that version covers, while
`memory_ask_exclude_unverified_external` is on. Every hit stays in `results`. A
synthesized answer lists the keys it cites among the hits the model was given, or each
of them where it marks none; a `retrieval_only` answer lists every hit, and an
abstention lists none. The answer reads `recount` and `personalize` of its own request,
as an ask with no time field does. The model is handed the intent the grammar reads
from the retrieval text, and a synthesized answer reports its one synthesis call.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core.naming import named
from server.core.past_time import Instants, bound_time
from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.app.read_receipts import cited_versions
from server.memory.app.search.past_time import search_at
from server.memory.domain.query_intent import parse_query_intent
from server.observability import degradations

log = logging.getLogger(__name__)


def _synthesis_report(llm: Any, answer: str, memories: list[Any]) -> dict[str, Any]:
    """What a synthesized answer reports of its one synthesis call, in the fields an
    ask with no time field reports its calls in. One client answers from the hits'
    excerpts, as with the cascade off (`cascade._route_tier`)."""
    from server.memory.app.ask.handler import _synth_accounting
    from server.memory.app.ask.result import answer_grounding, pool_composition
    from server.memory.app.ask.state import _count_mark_of_last_call, _synth_telemetry
    from server.memory.domain.ask_budget import window_tokens
    from server.memory.domain.synth_policy import STRONG

    call = _synth_telemetry(llm)
    facts, chunks = pool_composition(memories)
    return {
        **call,
        **_synth_accounting(call["synth_model"]),
        "count_recomputed": _count_mark_of_last_call(),
        "route_tier": STRONG,
        "route_reason": "single_tier",
        "depth": "excerpt",
        "grounding": answer_grounding(answer, allow_world=False),
        "pool_facts": facts,
        "pool_chunks": chunks,
        "context_tokens_est": sum(window_tokens(memories)),
    }


def _citations(
    keys: list[str], hits: list[Any], input: MemoryAskInput, retrieval_query: str
) -> dict[str, Any]:
    """The keys an answer lists and what the answer reports of them, read from `hits`:
    the version of each and the scores of the list, as for an ask with no time field."""
    from server.memory.app.ask.handler import _grounding_for

    scores = _grounding_for(keys, hits, retrieval_query, input)
    return {
        "memory_keys": keys,
        "memory_key_versions": cited_versions(keys, hits, input.namespace),
        "temporal_consistency": scores.temporal_consistency,
        "citation_concentration": scores.citation_concentration,
    }


async def ask_at(input: MemoryAskInput, instants: Instants) -> MemoryAskOutput:
    """memory.ask at `instants`: the search's hits, its coverage, and an answer the
    strong model writes from those hits alone. A capped budget or a failed model
    answers `retrieval_only` with the hits; no hit answers `abstained`."""
    from server.memory.app.ask.handler import _ask_clients, _ask_search_input
    from server.memory.app.ask.result import _keys_cited, _keys_of, answer_class
    from server.memory.app.ask.state import _set_request_overrides
    from server.memory.app.ask.synthesis import _synthesize
    from server.memory.domain.probation import exclude_unverified_external
    from server.memory.domain.query_scaffold import split_answer_scaffold
    from server.settings import settings

    # The synthesizer reads these two switches of the request from the context.
    _set_request_overrides(input.recount, input.personalize)
    retrieval_query, scaffold = split_answer_scaffold(input.query)
    if not scaffold:
        retrieval_query = input.query
    from server.memory.app.ask.seq_filter import with_seq_filter

    search_input = await with_seq_filter(
        _ask_search_input(
            input,
            retrieval_query,
            uid=named(input.user_id),
            rid=named(input.run_id),
            sid=named(input.session_id),
        ).model_copy(update={"stated_dates_only": input.stated_dates_only}),
        input.query,
    )
    found = await search_at(search_input, instants)
    keys = [h.memory_key for h in found.results]
    served: dict[str, Any] = {
        "results": found.results,
        "coverage": found.coverage,
        "retrieval_query": retrieval_query if scaffold else "",
    }
    if not found.results:
        return MemoryAskOutput(
            source="abstained", abstain=True, abstain_reason=found.abstain_reason, **served
        )
    # A `retrieval_only` answer lists every hit.
    recalled = _citations(keys, found.results, input, retrieval_query)
    if not input.allow_synthesis:
        return MemoryAskOutput(source="retrieval_only", **served, **recalled)
    memories = [h for h in found.results if h.withheld is None]
    if not memories:
        # Every hit's text is withheld: the model has nothing to answer from.
        return MemoryAskOutput(
            source="abstained",
            abstain=True,
            abstain_reason="no hit at the time asked is served with its text",
            **served,
        )
    if settings.memory_ask_exclude_unverified_external:
        memories, _ = exclude_unverified_external(memories)
        if not memories:
            # Probation holds out every hit served with its text.
            return MemoryAskOutput(
                source="abstained",
                abstain=True,
                abstain_reason=(
                    "every hit served with its text at the time asked is an external row"
                    " nobody attested"
                ),
                **served,
            )
    # The response cache holds answers written from today's memory: it is neither read
    # nor written.
    llm, _, _, _, capped, _ = await _ask_clients(
        input.model_copy(update={"llm_cache": False}), settings
    )
    if capped or llm is None:
        reason = "budget_capped" if capped else ""
        return MemoryAskOutput(source="retrieval_only", abstain_reason=reason, **served, **recalled)
    now = instants.world or bound_time(instants.record_ns)
    # The search of this ask parsed the same text and date for its rows-per-key cap.
    intent = parse_query_intent(retrieval_query, input.observation_date or None)
    from server.memory.app.search.compact import attach_step_positions

    await attach_step_positions(input.org, input.namespace, memories, op="memory.ask")
    try:
        answer = await _synthesize(
            llm, input.query, memories, input.max_answer_chars, as_of=now, intent=intent
        )
    except Exception as e:  # noqa: BLE001 — a failed model answers with the hits alone
        log.warning("past-time ask: synthesis failed, retrieval only: %s", type(e).__name__)
        degradations.partial("llm", "retrieval_only", e)
        return MemoryAskOutput(source="retrieval_only", **served, **recalled)
    cited = _keys_cited(answer, memories) or _keys_of(memories)
    return MemoryAskOutput(
        answer=answer,
        source_class=answer_class(memories),
        source="synthesized",
        **_synthesis_report(llm, answer, memories),
        **_citations(cited, memories, input, retrieval_query),
        **served,
    )
