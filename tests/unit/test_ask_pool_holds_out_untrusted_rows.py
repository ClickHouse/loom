"""memory.ask's pool keeps two kinds of row out of synthesis.

The first is a declared-`external` row nobody attested, or a hit that repeats
one. It is held out while LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL is on
(the default): from the question's own search before any leg reads the pool,
and from every hit any other leg adds once the last of them ran. The second is
a superseded row, which leaves the pool unless the caller asked for retired
rows with `include_superseded`. Either way the search or read that found a row
still lists it as a hit: only the synthesis pool changes. The pure filters have
their own tests; these check that the pool applies them under the settings that
govern them.
"""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app.ask import pool
from server.settings import settings


def _hit(key: str, **over: Any) -> NS:
    base: dict[str, Any] = {
        "memory_key": key,
        "source_class": "asserted",
        "verified": False,
        "status": "active",
        "content_excerpt": f"{key} fact",
        "value": f"{key} fact",
    }
    base.update(over)
    return NS(**base)


HITS = [
    _hit("vendor_doc", source_class="external"),
    _hit("vendor_doc_attested", source_class="external", verified=True),
    _hit("old_price", status="superseded"),
    _hit("price"),
]


def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_superseded: bool = False,
    hits: list[Any] | None = None,
) -> pool._AskRun:
    async def _search(_inp: Any) -> NS:
        return NS(results=list(HITS if hits is None else hits))

    async def _no_masks(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(pool, "superseded_rows_for_pool", _no_masks)
    return pool._AskRun(
        search_input=NS(include_superseded=include_superseded),
        question="what does it cost?",
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )


def _keys(hits: list[Any]) -> list[str]:
    return [h.memory_key for h in hits]


async def test_defaults_hold_out_unattested_external_and_superseded_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert settings.memory_ask_exclude_unverified_external is True
    run = _run(monkeypatch)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["vendor_doc_attested", "price"]
    assert run.superseded_dropped == 1
    assert _keys(run.retrieval.results) == _keys(HITS), "the caller's hits are untouched"


async def test_the_probation_setting_off_lets_external_rows_through(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    settings_override(memory_ask_exclude_unverified_external=False)
    run = _run(monkeypatch)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["vendor_doc", "vendor_doc_attested", "price"]


async def test_a_caller_asking_for_retired_rows_keeps_them_in_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(monkeypatch, include_superseded=True)
    await pool._retrieve(run)
    assert "old_price" in _keys(run.ranked) and run.superseded_dropped == 0
    assert "vendor_doc" not in _keys(run.ranked), "probation is independent of supersession"


def _chunk_hit(index: int, classes: list[str], unattested: bool) -> Any:
    """A memory.search chunk hit as its leg builds it from a stage 2 row and the wire
    conversion keeps it."""
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.retrieval.chunks import _chunk_primary_hit
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from tests.unit.test_memory_search_service import _q
    from tests.unit.test_untrusted_fence import _chunk_row

    row = {**_chunk_row(classes, "", index=index), "parent_unattested_external": int(unattested)}
    hit = _chunk_primary_hit(
        row, _q(query_text="refunds"), set(), set(), boost=0.0, parity=False, alpha=0.5
    )
    return _stamp_row_fields(
        hit,
        _MemorySearchHit(
            memory_key=hit.memory_key,
            memory_type=hit.memory_type,
            content_excerpt=hit.content_excerpt,
            distance=hit.distance,
            similarity=1.0 - hit.distance,
            rank_score=hit.rank_score,
            source=hit.source,
            source_class=hit.source_class,
        ),
    )


async def test_a_chunk_speaks_as_the_memory_it_was_cut_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk of an external memory takes the memory's attestation: it is held out when
    one of the memory's live `external` rows does not attest its content and stays when
    every one does, as the memory's own hit is, whatever class it names, so a chunk of an
    unattested `external` row beside an `imported` one, which names `imported`, is held
    too; a chunk of Loom's own text stays. The hits the caller sees are untouched."""
    hits = [
        _chunk_hit(0, ["external"], unattested=False),
        _chunk_hit(1, ["external"], unattested=True),
        _chunk_hit(2, ["asserted"], unattested=False),
        _chunk_hit(3, ["external", "imported"], unattested=True),
        _chunk_hit(4, ["external", "imported"], unattested=False),
    ]
    assert [h.source_class for h in hits] == ["external", "external", "", "imported", "imported"]
    assert all(h.verified is False for h in hits)  # the wire field is the row's alone
    run = _run(monkeypatch, hits=hits)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["chunk:s1:0", "chunk:s1:2", "chunk:s1:4"]
    assert _keys(run.retrieval.results) == _keys(hits)


# What every leg other than the question's own search can add: an `external` row nobody
# attested, a chunk of Loom's own text cut from a memory one of whose rows is such a row,
# and a session digest that repeats one, each held whatever class it names; and an
# attested `external` row, which stays.
def _leg_hits(leg: str) -> tuple[list[Any], list[Any]]:
    held = [
        _hit(f"{leg}_web", source_class="external"),
        _hit(
            f"chunk:{leg}:0",
            source="chunk",
            source_class="",
            parent_memory_key=f"{leg}_web",
            _repeats_unattested_external=True,
        ),
        _hit(
            f"summary:{leg}",
            source="summary",
            source_class="imported",
            _repeats_unattested_external=True,
        ),
    ]
    return held, [_hit(f"{leg}_vetted", source_class="external", verified=True)]


def _leg_run(question: str, ranked: list[Any] | None = None) -> pool._AskRun:
    run = pool._AskRun(
        search_input=NS(query=question, namespace="n", org="o", observation_date=None),
        question=question,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )
    run.ranked = list(ranked or [])
    run.query_text = question
    return run


def _searched(monkeypatch: pytest.MonkeyPatch, sub: list[Any]) -> None:
    """Each search after the question's own answers `sub`."""

    async def _search(_inp: Any) -> NS:
        return NS(results=list(sub))

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)


async def _compound(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    _searched(monkeypatch, found)
    run = _leg_run("How many books did I buy? Additionally, how many films did I see?")
    await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    return run


async def _decomposition(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    class _Splitter:
        async def complete(self, *_: Any, **__: Any) -> NS:
            return NS(text="Who leads the team?\nWhere does that person live?")

    _searched(monkeypatch, found)
    run = _leg_run("Where does the person who leads the team live?")
    await pool._widen_by_question(run, llm=_Splitter(), llm_cheap=None, decompose="always")
    assert run.decomposed
    return run


_CHAIN_Q = "What is the citizenship of the CEO of Acme Corp?"
_FIRST_HOP = _hit("acme_ceo", source="fact", entities=["Jane Roe"])


async def _bridge_by_key(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    async def _by_key(*_: Any, **__: Any) -> list[Any]:
        return list(found)

    monkeypatch.setattr(pool, "bridge_rows_by_key", _by_key)
    run = _leg_run(_CHAIN_Q, [_FIRST_HOP])
    await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert run.entity_followed == ["Jane Roe"]
    return run


async def _bridge_semantic(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    async def _no_key(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pool, "bridge_rows_by_key", _no_key)
    _searched(monkeypatch, found)
    run = _leg_run(_CHAIN_Q, [_FIRST_HOP])
    await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert run.entity_followed == ["Jane Roe"]
    return run


def _named_evidence(source: str) -> Any:
    """The phase that injects the rows the question names, with `source` (the identifier
    read, its chase or the mention-time chunks) answering the leg's hits."""

    async def drive(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
        anchor = _hit("pr_117831", content_excerpt="PR 117831 merged")

        async def _inject(*_: Any, **__: Any) -> list[Any]:
            return list(found) if source == "identifier" else [anchor]

        async def _chase(*_: Any, **__: Any) -> tuple[list[Any], int]:
            return (list(found), 1) if source == "chase" else ([], 0)

        async def _mentioned(*_: Any, **__: Any) -> list[Any]:
            return list(found) if source == "mention" else []

        monkeypatch.setattr(pool, "_inject_identifier_memories", _inject)
        monkeypatch.setattr(pool, "_chase_identifiers", _chase)
        monkeypatch.setattr(pool, "_mention_window_chunks", _mentioned)
        run = _leg_run("what do we know about PR 117831")
        await pool._inject_named_evidence(run)
        return run

    return drive


async def _options(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    async def _inject(*_: Any, **__: Any) -> list[Any]:
        return list(found)

    monkeypatch.setattr(pool, "_inject_identifier_memories", _inject)
    run = _leg_run("What is her job?\nA) Corporate Attorney\nB) Paralegal")
    await pool._complete_options(run)
    return run


async def _bridges(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    calls: list[list[str]] = []

    async def _complete(_inp: Any, prefixes: list[str], *_: Any, **__: Any) -> list[Any]:
        calls.append(prefixes)
        return list(found) if len(calls) == 1 else []

    monkeypatch.setattr(pool, "_bridge_complete_memories", _complete)
    run = _leg_run("where is the gala", [_hit("user_success_gala_duration")])
    await pool._complete_bridges(run)
    assert calls[0] == ["user_success_gala", "success_gala"]
    return run


async def _facets(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> pool._AskRun:
    async def _complete(*_: Any, **__: Any) -> list[Any]:
        return list(found)

    async def _no_turns(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pool, "is_count_intent", lambda _intent: True)
    monkeypatch.setattr(pool, "derive_key_facets", lambda *_a, **_k: ["age"])
    monkeypatch.setattr(pool, "_facet_complete_memories", _complete)
    monkeypatch.setattr("server.memory.app.ask_literal_evidence.literal_complete", _no_turns)
    run = _leg_run("how many cousins are over 30", [_hit("user_cousin_age")])
    await pool._complete_facets(run)
    return run


_LEGS = {
    "compound_part": _compound,
    "decomposed_hop": _decomposition,
    "bridge_follow_by_key": _bridge_by_key,
    "bridge_follow_semantic": _bridge_semantic,
    "identifier_injection": _named_evidence("identifier"),
    "identifier_chase": _named_evidence("chase"),
    "mention_window": _named_evidence("mention"),
    "option_completion": _options,
    "bridge_completion": _bridges,
    "facet_completion": _facets,
}


@pytest.mark.parametrize("leg", sorted(_LEGS))
@pytest.mark.parametrize("held_out", [True, False], ids=["probation_on", "probation_off"])
async def test_every_leg_s_hits_meet_probation_before_synthesis(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any, leg: str, held_out: bool
) -> None:
    """A hit any leg other than the question's own search adds to the pool (a compound
    part's or a decomposed hop's search, the bridge follow by key or by meaning, the rows
    and chunks the question names, their chase, the chunks of the dates it mentions, the
    rows stating its options, bridge and facet completion) leaves the pool, so synthesis
    never reads it, when it is an `external` row nobody attested or repeats one, whatever
    class it names; an attested one stays. The read that found it still lists it. Fails
    when a leg's hits skip probation."""
    settings_override(memory_ask_exclude_unverified_external=held_out)
    held, kept = _leg_hits(leg)
    found = [*held, *kept]
    run = await _LEGS[leg](monkeypatch, found)
    added = [k for k in _keys(found) if k in _keys(run.ranked)]
    assert added == _keys(found), "the leg added its hits to the pool"
    pool._hold_out_unattested(run)
    pooled = _keys(run.ranked)
    assert [k for k in _keys(held) if k in pooled] == ([] if held_out else _keys(held))
    assert all(k in pooled for k in _keys(kept))
    assert _keys(found) == _keys([*held, *kept]), "the read that found them lists them all"


async def test_the_pool_holds_out_what_the_last_leg_adds_before_it_is_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_fill_pool` runs probation once the last leg that adds a row ran, before the
    answer's results and the synthesis window are cut from the pool, so a hit facet
    completion appends after every other leg is held out of both. Fails when probation
    runs before a leg that adds rows."""
    from server.memory.app.ask import pipeline

    late, kept = _leg_hits("facets")

    async def _nothing(*_: Any, **__: Any) -> Any:
        return (False, False, False)

    async def _appends(run: Any) -> None:
        run.ranked.extend([*late, *kept])

    async def _as_is(ranked: list[Any], *_: Any) -> list[Any]:
        return ranked

    async def _marks(_run: Any) -> None:
        return None

    for phase in (
        "_retrieve",
        "_widen_by_question",
        "_order_pool",
        "_inject_named_evidence",
        "_complete_options",
        "_complete_bridges",
    ):
        monkeypatch.setattr(pipeline, phase, _nothing)
    monkeypatch.setattr(pipeline, "_complete_facets", _appends)
    monkeypatch.setattr(pipeline, "_tag_belt", _as_is)
    monkeypatch.setattr(pipeline, "_served_pool", _as_is)
    monkeypatch.setattr(pipeline, "_mark_definitions", _marks)
    run = _leg_run("how many cousins are over 30", [_hit("price")])
    await pipeline._fill_pool(run, llm=None, llm_cheap=None, decompose=None)
    assert _keys(run.ranked) == _keys(run.results) == _keys(run.synth_pool)
    assert _keys(run.ranked) == ["price", *_keys(kept)]
