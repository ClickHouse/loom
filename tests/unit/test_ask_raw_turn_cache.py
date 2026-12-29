"""A model call of `memory.ask` whose prompt holds a raw session turn neither reads nor
writes the response cache. Erasure and `memory.redact` delete a cached response by the
memory keys its row lists, and no memory key names a raw turn: one that joins the window
as a hit (a turn of a batch still waiting for extraction, a turn that states the value a
count question names) is listed under a key that names no stored row, a fact hit served
its source passage (`bodies: "source"`) under the fact's key, and a block of turns beside
the window (an ordering question's window turns, the dated turns of the not-recorded
second reading, the source turns of the deep pass) under none. The deep pass's selector,
the premise check and the answer's judge are calls of the same ask: the selector is
uncached when a candidate holds a turn, the premise check when a trusted row it prints
does, the judge once a synthesis of its ask read one. Any other call reads and writes the
cache."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

import server.memory.app.search as hsearch
from server.memory.app import after_write, ask_literal_evidence, ask_when_evidence, deep_evidence
from server.memory.app.answer_consistency import TrustedRow
from server.memory.app.ask import cascade, pool, reader
from server.memory.app.pending_evidence import PendingTurn, pending_hits
from server.memory.app.search import payload
from server.memory.app.search.named_memories import memory_name
from server.settings import settings
from tests.unit.model_cache_fake import settle
from tests.unit.test_memory_ask_precedents import _ask
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture
from tests.unit.test_rolling_ask_cache import _Cache

TURN = "I painted the hallway teal last weekend."
ANSWER = "Your favorite color is blue [m1]."
NOT_RECORDED = "The memories do not record the hallway's color [m1]."
VERDICT = '{"label": "entailed", "p_entail": 0.9, "p_contradict": 0.0}'


@pytest.fixture
def cache(prec_env: Any, monkeypatch: pytest.MonkeyPatch) -> _Cache:
    """The response cache's table, which the ask reads and writes."""
    table = _Cache()
    monkeypatch.setattr(settings, "memory_ask_llm_cache_default", True)
    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    return table


def _replies(env: Any, *texts: str) -> None:
    """The model answers its calls with `texts` in order, the last one from then on."""
    left = list(texts)
    complete = env.llm.complete

    async def scripted(system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        env.llm._text = left.pop(0) if len(left) > 1 else left[0]
        return await complete(system, user, max_tokens, **kw)

    env.llm.complete = scripted


def _dated_turn() -> ask_when_evidence.DatedTurn:
    return ask_when_evidence.DatedTurn(day="2026-01-02", role="user", content=TURN)


async def _no_source_turns(**_k: Any) -> list[deep_evidence.EvidenceTurn]:
    return []


def _a_waiting_batch(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A turn of a batch still waiting for extraction joins the pool as a hit."""

    async def stage(*_a: Any, **_k: Any) -> list[Any]:
        turn = PendingTurn("q1", "s1", 0, "user", TURN, 2.0)
        return pending_hits([turn], namespace="ns")

    monkeypatch.setattr(pool, "_pending_evidence_stage", stage)
    return {}


def _a_count_question(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A turn that states the value a count question names joins the pool as a hit."""

    async def complete(_input: Any, _stem: str, ranked: list[Any], **_k: Any) -> list[Any]:
        said = {"session_id": "s1", "observed_at": "2026-01-02 10:30:00", "content": TURN}
        ask_literal_evidence.LAST_LITERAL_STATEMENTS.set(1)
        return ask_literal_evidence.turn_hits([said], ranked, max_hits=5)

    monkeypatch.setattr(pool, "derive_key_facets", lambda *_a, **_k: [])
    monkeypatch.setattr(ask_literal_evidence, "literal_complete", complete)
    return {"query": "How many rooms did I paint teal?", "depth": "excerpt"}


def _an_ordering_question(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The turns of an ordering question's time window stand beside the window."""

    async def order_window(*_a: Any, **_k: Any) -> tuple[str, str]:
        turns = ask_when_evidence.render_turns([_dated_turn()])
        return turns, ask_when_evidence.ORDER_TURNS_NOTE

    monkeypatch.setattr(cascade, "_order_window_turns", order_window)
    return {}


def _the_deep_pass(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source turns behind the selected facts stand beside the window."""

    async def source_turns(**_k: Any) -> list[deep_evidence.EvidenceTurn]:
        return [deep_evidence.EvidenceTurn(("m1",), "user", "2026-01-02 10:30:00", TURN)]

    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", source_turns)
    return {"depth": "raw", "deep_select": "top"}


def _a_source_passage(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The search serves the first fact hit the turn its memory was extracted from, under
    the fact's own key, when the ask's retrieval leg asks for source passages."""
    search = hsearch.handle_memory_search

    async def passages(hits: list[Any], search_input: Any) -> dict[tuple[str, ...], Any]:
        name = memory_name(hits[0], search_input.namespace)
        return {name: payload._Passage("e1", TURN, (0, 0), "", False)}

    async def served(search_input: Any) -> Any:
        out = await search(search_input)
        out.results[0]._row_identity = ("a", "u", "-")
        await payload._expand_source_bodies(out.results, search_input)
        return out

    monkeypatch.setattr(payload, "_source_passages", passages)
    monkeypatch.setattr(hsearch, "handle_memory_search", served)
    return {"bodies": "source"}


# Each way a raw turn reaches the first synthesis prompt of an ask: it arranges the read
# and returns the request fields the ask is made with.
_PATHS: dict[str, Callable[[pytest.MonkeyPatch], dict[str, Any]]] = {
    "waiting_batch": _a_waiting_batch,
    "count_question": _a_count_question,
    "order_window": _an_ordering_question,
    "deep_pass": _the_deep_pass,
    "source_passage": _a_source_passage,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_PATHS))
async def test_a_synthesis_whose_prompt_holds_a_raw_turn_is_uncached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the response a synthesis wrote from a raw turn is read from the cache
    or stored in it: its row would list no key that names the turn."""
    out = await _ask(**_PATHS[path](monkeypatch))
    await settle()
    assert out.source == "synthesized"
    [(_system, user)] = prec_env.llm.calls
    assert TURN in user, "the turn reached the synthesis prompt"
    assert cache.reads == 0 and cache.rows == {}
    assert (out.llm_cache, out.llm_cache_hits, out.llm_cache_misses) == (True, 0, 0)


@pytest.mark.asyncio
async def test_the_not_recorded_second_reading_is_uncached_and_the_first_reading_is_cached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reading's prompt holds memory rows alone and is cached; the second holds
    the dated turns and is not. Fails when the cache holds the answer written from the
    turns, or when the first reading is no longer cached."""

    async def dated_turns(**_k: Any) -> list[ask_when_evidence.DatedTurn]:
        return [_dated_turn()]

    monkeypatch.setattr(ask_when_evidence, "fetch_dated_turns", dated_turns)
    _replies(prec_env, NOT_RECORDED, "The hallway is teal [m1].")
    out = await _ask()
    await settle()
    first, second = (user for _system, user in prec_env.llm.calls)
    assert TURN not in first and TURN in second
    assert (out.answer, out.when_evidence_turns) == ("The hallway is teal [m1].", 1)
    assert cache.reads == 1
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (NOT_RECORDED, ["m1", "m2"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked", [{}, {"depth": "raw", "deep_select": "top"}], ids=["plain", "deep_pass_opens_none"]
)
async def test_an_ask_over_memory_rows_alone_is_cached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]
) -> None:
    """Fails when a prompt of memory rows is kept out of the cache: the plain ask's, and
    that of a deep pass that opened no turn, whose prompt holds the window alone."""
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    first = await _ask(precedents=False, **asked)
    await settle()
    assert first.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert cache.reads == 1
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, ["m1", "m2"])
    assert (first.llm_cache_hits, first.llm_cache_misses) == (0, 1)
    again = await _ask(precedents=False, **asked)
    assert again.answer == first.answer and len(prec_env.llm.calls) == 1
    assert (again.llm_cache_hits, again.llm_cache_misses) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", [True, False], ids=["turn_candidate", "memory_candidates"])
async def test_the_deep_selector_is_uncached_when_a_candidate_is_a_raw_turn(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, turn: bool
) -> None:
    """The selector's prompt lists each candidate's excerpt, a turn hit's too. Fails when
    a selection over a turn is cached, or when one over memory rows alone is not."""
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    if turn:
        _a_waiting_batch(monkeypatch)
    _replies(prec_env, '{"picks": [0]}', ANSWER)
    out = await _ask(depth="raw", deep_select="llm", precedents=False)
    await settle()
    selection, synthesis = (user for _system, user in prec_env.llm.calls)
    assert selection.startswith("Question: ") and (TURN in selection) is turn
    assert out.deep_selector == "llm" and (TURN in synthesis) is turn
    assert (cache.reads, len(cache.rows)) == ((0, 0) if turn else (2, 2))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inline", "deferred"])
@pytest.mark.parametrize("turn", [True, False], ids=["read_a_turn", "memory_rows"])
async def test_the_judge_of_an_answer_written_from_a_raw_turn_is_uncached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, mode: str, turn: bool
) -> None:
    """The judge's prompt holds the answer and the rows it cites, so it repeats what the
    synthesis read. Fails when the verdict on an answer written from a turn is cached, by
    a judge that runs before the response or after it, or when a verdict on an answer
    written from memory rows alone is not."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    if turn:
        _an_ordering_question(monkeypatch)
    _replies(prec_env, ANSWER, VERDICT)
    out = await _ask(consistency=mode, precedents=False)
    await after_write.drain()
    await settle()
    synthesis, judged = (user for _system, user in prec_env.llm.calls)
    assert (TURN in synthesis) is turn and "Answer under audit:" in judged
    assert out.consistency == ("entailed" if mode == "inline" else "")
    assert (cache.reads, len(cache.rows)) == ((0, 0) if turn else (2, 2))


@pytest.mark.asyncio
async def test_the_judge_is_uncached_once_any_synthesis_of_its_ask_read_a_turn(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The judge follows its ask, not the call that wrote the answer it reads: the second
    reading read the dated turns and came back empty, so the answer served is the first
    reading's, written from memory rows alone, and its judge still runs outside the cache.
    Fails when the verdict on that answer is read from the cache or stored in it."""

    async def dated_turns(**_k: Any) -> list[ask_when_evidence.DatedTurn]:
        return [_dated_turn()]

    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    monkeypatch.setattr(ask_when_evidence, "fetch_dated_turns", dated_turns)
    _replies(prec_env, NOT_RECORDED, "", VERDICT)
    out = await _ask(consistency="inline", precedents=False)
    await settle()
    first, second, judged = (user for _system, user in prec_env.llm.calls)
    assert TURN not in first and TURN in second and TURN not in judged
    assert (out.answer, out.consistency) == (NOT_RECORDED, "entailed")
    assert cache.reads == 1
    [row] = cache.rows.values()
    assert row["text"] == NOT_RECORDED


@pytest.mark.asyncio
@pytest.mark.parametrize("passage", [True, False], ids=["source_passage", "memory_rows"])
async def test_the_premise_check_is_uncached_when_a_trusted_row_is_shown_as_its_passage(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, passage: bool
) -> None:
    """The premise check prints each pinned row as the window holds it, so a row served
    its source passage puts the turn in the check's prompt. Fails when a check over such
    a row is cached, or when one over memory rows alone is not."""

    async def pinned(*_a: Any, **_k: Any) -> list[TrustedRow]:
        return [TrustedRow("m1", pinned=True)]

    monkeypatch.setattr(settings, "memory_ask_premise_check", True)
    monkeypatch.setattr(reader, "_trusted_in_pool", pinned)
    asked = _a_source_passage(monkeypatch) if passage else {}
    _replies(prec_env, '{"conflict": false}', ANSWER)
    await _ask(precedents=False, **asked)
    await settle()
    premise, synthesis = (user for _system, user in prec_env.llm.calls)
    assert "Trusted memories:" in premise and (TURN in premise) is passage
    assert (TURN in synthesis) is passage
    assert (cache.reads, len(cache.rows)) == ((0, 0) if passage else (2, 2))


@pytest.mark.asyncio
async def test_a_turn_one_ask_read_leaves_the_next_ask_cached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two asks made one after the other in one task, where the flag is a context
    variable: the first reads a turn, the second reads memory rows alone. Fails when the
    judge of the second answer is kept out of the cache by the turn the first ask read."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    _replies(prec_env, ANSWER, VERDICT, ANSWER, VERDICT)
    with monkeypatch.context() as first_ask:
        _an_ordering_question(first_ask)
        await _ask(consistency="inline", precedents=False)
    assert cache.reads == 0
    await _ask(consistency="inline", precedents=False)
    await settle()
    assert (cache.reads, len(cache.rows)) == (2, 2)
