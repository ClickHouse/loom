"""The INFO lines for a query Loom composed and an entity it drew from stored records give
the text's length, never its words: those records may hold a rolling copy's words, which
no trace row stores either. The lines for the rows a completion leg added give counts,
never the rows' keys."""

from __future__ import annotations

import logging
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.settings import settings

_DRAWN = "Jane Roe"


def _words_logged(caplog: pytest.LogCaptureFixture) -> str:
    return " ".join(r.getMessage() for r in caplog.records)


async def test_the_iterative_judges_retry_query_is_logged_by_its_length(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The judge writes its retry query from the excerpts it was shown. Fails when the
    retry's log line prints the query's text."""
    import server.memory.app.search as search_pkg
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    suggested = f"where does {_DRAWN} work?"

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, suggested

    async def _search(_input: Any) -> Any:
        return NS(results=[])

    hit = _MemorySearchHit(
        memory_key="user_employer",
        memory_type="semantic",
        content_excerpt=f"{_DRAWN} works at the mill",
        distance=0.5,
        similarity=0.5,
        rank_score=0.5,
        source="fact",
        namespace="n",
    )
    budget = NS(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = NS(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=5),
        final_hits=[hit],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_pkg, "handle_memory_search", _search)
    with caplog.at_level(logging.INFO, logger=fallbacks.log.name):
        await fallbacks._maybe_iterative_retry(ctx)  # type: ignore[arg-type]
    logged = _words_logged(caplog)
    assert f"retrying with a query of {len(suggested)} characters" in logged
    assert "Roe" not in logged


async def test_a_bridge_entity_is_logged_by_its_length(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A chain question's bridge entity is a name the pool's hits state. Fails when the
    entity follow's log line prints the name."""
    from server.memory.app.ask import pool

    async def _by_key(*_: Any, **__: Any) -> list[Any]:
        return [NS(memory_key="jane_roe_citizen_of", source="fact", source_class="asserted")]

    monkeypatch.setattr(pool, "bridge_rows_by_key", _by_key)
    question = "What is the citizenship of the CEO of Acme Corp?"
    run = pool._AskRun(
        search_input=NS(query=question, namespace="n", org="o", observation_date=None),
        question=question,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )
    run.ranked = [NS(memory_key="acme_ceo", source="fact", entities=[_DRAWN])]
    run.query_text = question
    with caplog.at_level(logging.INFO, logger=pool.logger.name):
        await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert run.entity_followed == [_DRAWN]
    logged = _words_logged(caplog)
    assert f"entity-follow of {len(_DRAWN)} characters via key added 1 hit(s)" in logged
    assert "Roe" not in logged


# A key part no fixture names elsewhere, in every key a completion leg reads or adds.
_MARK = "zygomark"


def _ask_run(question: str, ranked: list[Any]) -> Any:
    from server.memory.app.ask import pool

    run = pool._AskRun(
        search_input=NS(query=question, namespace="n", org="o", observation_date=None),
        question=question,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )
    run.ranked = list(ranked)
    run.query_text = question
    return run


def _key_hit(key: str) -> NS:
    return NS(
        memory_key=key,
        source="fact",
        source_class="asserted",
        verified=False,
        status="active",
        content_excerpt="a fact",
        value="a fact",
    )


async def _bridge_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.ask import pool

    calls: list[list[str]] = []

    async def _complete(_inp: Any, prefixes: list[str], *_: Any, **__: Any) -> list[Any]:
        calls.append(prefixes)
        return [_key_hit(f"{_MARK}_gala_location")] if len(calls) == 1 else []

    monkeypatch.setattr(pool, "_bridge_complete_memories", _complete)
    await pool._complete_bridges(
        _ask_run("where is the gala", [_key_hit(f"user_{_MARK}_gala_duration")])
    )
    assert calls[0] == [f"user_{_MARK}_gala", f"{_MARK}_gala"]


async def _option_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.ask import pool

    async def _inject(*_: Any, **__: Any) -> list[Any]:
        return [_key_hit(f"user_{_MARK}_job")]

    monkeypatch.setattr(pool, "_inject_identifier_memories", _inject)
    await pool._complete_options(
        _ask_run("What is her job?\nA) Corporate Attorney\nB) Paralegal", [])
    )


async def _facet_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Facet completion down to its store read, so its own log line runs."""
    import server.memory.store as memory_repo
    from server.memory.app.ask import pool

    async def _by_facet(**kw: Any) -> list[dict[str, Any]]:
        assert kw["facets"] == [_MARK]
        return [{"memory_key": f"ann_{_MARK}", "content_excerpt": "41", "source_class": ""}]

    async def _no_turns(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pool, "is_count_intent", lambda _intent: True)
    monkeypatch.setattr(memory_repo, "find_by_key_facet", _by_facet)
    monkeypatch.setattr("server.memory.app.ask_literal_evidence.literal_complete", _no_turns)
    ranked = [_key_hit(f"jane_{_MARK}"), _key_hit(f"john_{_MARK}")]
    await pool._complete_facets(_ask_run("how many cousins are over 30", ranked))


@pytest.mark.parametrize(
    ("leg", "logged"),
    [
        (_bridge_leg, ["memory.ask: bridge completion added 1 memories for 2 prefix(es)"]),
        (_option_leg, ["memory.ask: option completion added 1 memories for 2 option(s)"]),
        (_facet_leg, ["memory.ask: facet completion of 1 facet(s) → 1 row(s) (2 already ranked)"]),
    ],
    ids=["bridge", "option", "facet"],
)
async def test_a_completion_leg_logs_counts_and_no_memory_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, leg: Any, logged: list[str]
) -> None:
    """Bridge completion reads the prefixes it cuts from the top hits' memory keys, facet
    completion the key suffixes they share, and option completion adds rows by their keys;
    a key can name a person or a copied document's words. Fails when a leg's log line
    prints a key, a prefix or a facet."""
    with caplog.at_level(logging.INFO):
        await leg(monkeypatch)
    lines = [r.getMessage() for r in caplog.records if "completion" in r.getMessage()]
    assert lines == logged
    assert _MARK not in _words_logged(caplog)


def _verdict(**over: Any) -> NS:
    """A verifier's answer that changed the option letter, naming `_DRAWN` wherever it
    names a word the answer drew from the pool."""
    return NS(
        **{
            "text": "B) the answer",
            "corrected": True,
            "changed": True,
            "from_letter": "A",
            "to_letter": "B",
            "letter": "B",
            "named": _DRAWN,
            "values": {_DRAWN: 41.0, "Ann": 39.0},
            "comparative": "older",
            "detail": f"letters in {_DRAWN}: 7",
            "clocks": None,
            **over,
        }
    )


@pytest.mark.parametrize("lettered", [True, False], ids=["unoffered", "unlettered"])
def test_the_option_verifiers_log_letters_and_no_drawn_word(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, lettered: bool
) -> None:
    """The verifiers that move an answer's option letter read the values, names and places
    the answer states, which it drew from the pool. Fails when one's log line prints such a
    word."""
    from server.memory.app.ask import synthesis
    from server.memory.domain import (
        ask_arithmetic,
        ask_compare,
        ask_latest_value,
        ask_option_guard,
    )

    fixed = {
        (ask_option_guard, "reconcile_unoffered_claim"): _verdict(corrected=lettered),
        (ask_option_guard, "reconcile_missing_letter"): _verdict(),
        (ask_latest_value, "prefer_latest_statement"): _verdict(changed=False),
        (ask_compare, "verify_comparison"): _verdict(),
        (ask_arithmetic, "verify_arithmetic"): _verdict(),
        (ask_option_guard, "verify_entity_location"): _verdict(),
        (ask_option_guard, "verify_relative_date_option"): _verdict(),
        (ask_option_guard, "lead_with_needed_figure"): _verdict(),
        (ask_option_guard, "reconcile_place_options"): _verdict(),
    }
    for (module, name), verdict in fixed.items():
        monkeypatch.setattr(module, name, lambda *_a, _v=verdict, **_k: _v)
    with caplog.at_level(logging.INFO, logger=synthesis.logger.name):
        text = synthesis._reconciled_option("A) x", "q?", [], structured_mode=False)
    assert text == "B) the answer"
    logged = _words_logged(caplog)
    assert ("named an offered option unoffered" in logged) is lettered
    assert ("named it without a letter" in logged) is not lettered
    assert "comparison → B (older, 2 value(s))" in logged and "arithmetic → B" in logged
    assert "Roe" not in logged and "Ann" not in logged
