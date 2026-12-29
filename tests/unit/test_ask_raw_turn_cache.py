"""A model call of `memory.ask` whose prompt holds text no memory key names neither reads
nor writes the response cache. A user erasure and `memory.redact` delete a cached response
by the memory keys its row lists, and none of them names that text: a raw session turn
that joins the window as a hit (a turn of a batch still waiting for extraction, a turn
that states the value a count question names) is listed under a key that names no stored
row, a fact hit served its source passage (`bodies: "source"`) under the fact's key, and a
block beside the window (an ordering question's window turns, the dated turns of the
not-recorded second reading, the source turns of the deep pass, the request's recent
turns, the run's notes) under none. The deep pass's selector and the answer's judge are
calls of the same ask: the selector is uncached when a candidate is a turn or a fact shown
as its passage, the judge once a synthesis of its ask sent such a prompt. The premise
check leaves out a trusted row shown as its passage and a turn that joined the window as
a hit, so its prompt holds memory rows alone. It and any other call read and write the
cache."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

import server.llm.client as llm_client
import server.memory.app.search as hsearch
import server.observability.budget as budget
from server.memory.app import (
    after_write,
    ask_literal_evidence,
    ask_when_evidence,
    deep_evidence,
    working_memory,
)
from server.memory.app.ask import cascade, pool
from server.memory.app.pending_evidence import PendingTurn, pending_hits
from server.memory.app.search import payload
from server.memory.app.search.named_memories import memory_name
from server.settings import settings
from tests.unit.model_cache_fake import settle
from tests.unit.test_memory_ask import _easy_output, _FakeLLM
from tests.unit.test_memory_ask_precedents import _ask
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture
from tests.unit.test_rolling_ask_cache import _Cache

TURN = "I painted the hallway teal last weekend."
NOTES = "Goal: repaint the hallway door."
ANSWER = "Your favorite color is blue [m1]."
NOT_RECORDED = "The memories do not record the hallway's color [m1]."
VERDICT = '{"label": "entailed", "p_entail": 0.9, "p_contradict": 0.0}'
NO_CONFLICT = '{"conflict": false}'
# The turn of a batch still waiting for extraction that `_a_waiting_batch` serves.
WAITING_TURN = PendingTurn("q1", "s1", 0, "user", TURN, 2.0)
# The writer and session of every memory row these asks read, as a search leg reads them.
ROW_IDENTITY = ("a", "u", "-")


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
        return pending_hits([WAITING_TURN], namespace="ns")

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
        out.results[0]._row_identity = ROW_IDENTITY
        out.results[0]._row_namespace = "ns"
        await payload._expand_source_bodies(out.results, search_input)
        return out

    monkeypatch.setattr(payload, "_source_passages", passages)
    monkeypatch.setattr(hsearch, "handle_memory_search", served)
    return {"bodies": "source"}


def _recent_turns(_monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The request sends the turn the question sits in, which stands above the window."""
    return {"recent_messages": [{"role": "user", "content": TURN}]}


def _run_notes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The run the ask names has notes, which stand above the window."""

    async def notes(*_a: Any, **_k: Any) -> str:
        return NOTES

    monkeypatch.setattr(working_memory, "render_run_blocks", notes)
    return {"run_id": "run-1"}


# Each way text no memory key names reaches the first synthesis prompt of an ask: it
# arranges the read and returns the request fields the ask is made with.
_PATHS: dict[str, Callable[[pytest.MonkeyPatch], dict[str, Any]]] = {
    "waiting_batch": _a_waiting_batch,
    "count_question": _a_count_question,
    "order_window": _an_ordering_question,
    "deep_pass": _the_deep_pass,
    "source_passage": _a_source_passage,
    "recent_turns": _recent_turns,
    "run_notes": _run_notes,
}


def _held(path: str) -> str:
    """The text the path puts in the synthesis prompt."""
    return NOTES if path == "run_notes" else TURN


def _pinned(
    env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, *keys: str
) -> list[list[str]]:
    """The trust read of `loom.memory` finds the rows of `keys` pinned, and each memory hit
    the search serves names its row. Returns the keys each read asked for."""
    asked: list[list[str]] = []
    agent, user_id, session_id = ROW_IDENTITY
    row = {"namespace": "ns", "agent": agent, "user_id": user_id, "session_id": session_id}
    for hit in env.hits:
        hit._row_identity = ROW_IDENTITY
        hit._row_namespace = "ns"

    async def trust_read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM loom.memory FINAL" in sql and "pinned = 1 OR" in sql
        asked.append(list(params["keys"]))
        return [
            {**row, "memory_key": k, "pinned": 1, "verified_by": "", "attested": 0}
            for k in params["keys"]
            if k in keys
        ]

    monkeypatch.setattr(cache, "query_all", trust_read, raising=False)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_PATHS))
async def test_a_synthesis_whose_prompt_holds_text_no_memory_key_names_is_uncached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the response a synthesis wrote from a raw turn, a source passage, the
    request's recent turns or the run's notes is read from the cache or stored in it: its
    row would list no key that names that text."""
    out = await _ask(**_PATHS[path](monkeypatch))
    await settle()
    assert out.source == "synthesized"
    [(_system, user)] = prec_env.llm.calls
    assert _held(path) in user, "the text reached the synthesis prompt"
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
@pytest.mark.parametrize(
    "path",
    ["waiting_batch", "source_passage", ""],
    ids=["turn_candidate", "passage_candidate", "memory_candidates"],
)
async def test_the_deep_selector_is_uncached_when_a_candidate_is_a_turn_or_a_passage(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The selector's prompt lists each candidate's excerpt, a turn hit's and the source
    passage a fact is shown as too. Fails when a selection over one is cached, or when one
    over memory rows alone is not."""
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    asked = _PATHS[path](monkeypatch) if path else {}
    held = bool(path)
    _replies(prec_env, '{"picks": [0]}', ANSWER)
    out = await _ask(depth="raw", deep_select="llm", precedents=False, **asked)
    await settle()
    selection, synthesis = (user for _system, user in prec_env.llm.calls)
    assert selection.startswith("Question: ") and (TURN in selection) is held
    assert out.deep_selector == "llm" and (TURN in synthesis) is held
    assert (cache.reads, len(cache.rows)) == ((0, 0) if held else (2, 2))


@pytest.mark.asyncio
async def test_the_deep_selector_is_uncached_when_a_turn_is_ranked_past_the_window(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selector lists the ranked rows, the window's and the ones past it. A turn of a
    waiting batch ranked third, past a window of two, reaches the selector's prompt and
    not the synthesis's. Fails when the selection over it is cached, or when the
    synthesis, whose window holds memory rows alone, is not."""
    prec_env.hits = [*prec_env.hits, *pending_hits([WAITING_TURN], namespace="ns")]
    monkeypatch.setattr(settings, "memory_ask_context_memories", 2)
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    _replies(prec_env, '{"picks": [0]}', ANSWER)
    out = await _ask(depth="raw", deep_select="llm", precedents=False)
    await settle()
    selection, synthesis = (user for _system, user in prec_env.llm.calls)
    assert selection.startswith("Question: ") and TURN in selection
    assert out.deep_selector == "llm" and TURN not in synthesis
    assert cache.reads == 1
    [row] = cache.rows.values()
    assert row["text"] == ANSWER


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["recent_turns", "run_notes", "memory_rows"])
async def test_every_synthesis_of_an_escalated_ask_follows_its_own_prompt(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The cheap tier's answer cites nothing, so the strong client writes the one served,
    from a prompt that holds the same recent turns or run notes. Fails when either
    synthesis of an ask that sends recent turns, or whose run has notes, is read from the
    cache or stored in it, or when the two of an ask over memory rows alone are not."""
    cheap = _FakeLLM("I think blue, but I am not sure.")
    cheap.model = "cheap-model"

    async def low_spend(*_a: Any, **_k: Any) -> float:
        return 0.1

    async def easy(_input: Any) -> Any:
        return _easy_output(list(prec_env.hits))

    monkeypatch.setattr(hsearch, "handle_memory_search", easy)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda _model: cheap)
    monkeypatch.setattr(budget, "namespace_budget_ratio", low_spend)
    monkeypatch.setattr(settings, "memory_ask_synth_model_cheap", "cheap-model")
    held = path in _PATHS
    asked = _PATHS[path](monkeypatch) if held else {}
    out = await _ask(precedents=False, **asked)
    await settle()
    assert (out.answer, out.escalated, out.synth_model) == (ANSWER, True, "fake-llm")
    [(_cheap_system, first)] = cheap.calls
    [(_strong_system, second)] = prec_env.llm.calls
    assert (_held(path) in first) is held and (_held(path) in second) is held
    assert (cache.reads, len(cache.rows)) == ((0, 0) if held else (2, 2))


@pytest.mark.asyncio
async def test_recent_messages_that_render_to_no_block_leave_the_ask_cached_and_stored(
    prec_env: Any, cache: _Cache
) -> None:
    """A recent turn of blank characters renders to no block, so the prompt holds memory
    rows alone. Fails when such an ask is kept out of the cache, or when it loses its
    precedent key: it then stores no answer and the same ask is synthesized again."""
    blank = [{"role": "user", "content": "  "}]
    first = await _ask(recent_messages=blank)
    await settle()
    [(_system, user)] = prec_env.llm.calls
    assert first.source == "synthesized" and "RECENT TURNS" not in user
    assert cache.reads == 1
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, ["m1", "m2"])
    assert len(prec_env.inserts) == 1
    again = await _ask(recent_messages=blank)
    assert again.source == "precedent" and len(prec_env.llm.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inline", "deferred"])
@pytest.mark.parametrize(
    "path",
    ["order_window", "recent_turns", "run_notes", "waiting_batch", "source_passage", "memory_rows"],
)
async def test_the_judge_of_an_answer_written_from_text_no_memory_key_names_is_uncached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, mode: str, path: str
) -> None:
    """The judge's prompt holds the answer and the rows it cites, so it repeats what the
    synthesis read. Fails when the verdict on an answer written from an ordering
    question's turns, from the request's recent turns, from the run's notes, from a turn
    that joined the window as a hit or from a fact shown as its source passage is cached,
    by a judge that runs before the response or after it, or when a verdict on an answer
    written from memory rows alone is not."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    held = path in _PATHS
    asked = _PATHS[path](monkeypatch) if held else {}
    _replies(prec_env, ANSWER, VERDICT)
    out = await _ask(consistency=mode, precedents=False, **asked)
    await after_write.drain()
    await settle()
    synthesis, judged = (user for _system, user in prec_env.llm.calls)
    assert (_held(path) in synthesis) is held and "Answer under audit:" in judged
    assert out.consistency == ("entailed" if mode == "inline" else "")
    assert (cache.reads, len(cache.rows)) == ((0, 0) if held else (2, 2))


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_first", [True, False], ids=["turn_then_rows", "rows_then_turn"])
async def test_a_deferred_judge_run_after_another_ask_follows_its_own_ask(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, turn_first: bool
) -> None:
    """Two asks made one after the other in one task, each with a deferred judge; one reads
    an ordering question's turns, the other memory rows alone. The test takes each judge
    from the handler in place of scheduling it, and runs both after the second ask, in the
    task where that ask set the flag last. Fails when a deferred judge reads the flag as
    it runs, not as its own ask left it: the judge of the ask that read a turn would be
    cached, or the judge of the other kept out of the cache."""
    runs: list[Any] = []
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    monkeypatch.setattr(
        "server.memory.app.ask.handler._schedule_deferred_consistency",
        lambda _input, res: runs.append(res.deferred_consistency),
    )
    _replies(prec_env, ANSWER, ANSWER, VERDICT)
    for turn in (turn_first, not turn_first):
        with monkeypatch.context() as one_ask:
            if turn:
                _an_ordering_question(one_ask)
            await _ask(consistency="deferred", precedents=False)
    await settle()
    assert (cache.reads, len(cache.rows)) == (1, 1), "the synthesis over memory rows alone"
    cached: list[bool] = []
    for run in runs:
        reads = cache.reads
        assert (await run()).label == "entailed"
        await settle()
        cached.append(cache.reads > reads)
    assert cached == [not turn_first, turn_first]
    assert len(cache.rows) == 2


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
@pytest.mark.parametrize(
    ("pinned", "checked"), [(["m1"], 0), (["m1", "m2"], 1)], ids=["alone", "beside_a_pinned_fact"]
)
async def test_the_premise_check_reads_no_source_passage_and_is_cached(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, pinned: list[str], checked: int
) -> None:
    """The window shows the pinned fact `m1` as its source passage. The trust read leaves
    that row out and no premise prompt prints it; a pinned fact beside it is checked by
    its own text, in a call that is cached. Fails when the check prints the passage under
    its trusted heading, or when its call is kept out of the cache."""
    monkeypatch.setattr(settings, "memory_ask_premise_check", True)
    trust_reads = _pinned(prec_env, cache, monkeypatch, *pinned)
    _replies(prec_env, *[NO_CONFLICT] * checked, ANSWER)
    out = await _ask(precedents=False, **_a_source_passage(monkeypatch))
    await settle()
    *premises, synthesis = (user for _system, user in prec_env.llm.calls)
    assert trust_reads == [["m2"]] and TURN in synthesis
    assert len(premises) == checked
    for premise in premises:
        assert "Trusted memories:" in premise and "[m2] (pinned)" in premise
        assert "lives in Oslo" in premise and "[m1]" not in premise and TURN not in premise
    assert cache.reads == checked
    assert [row["text"] for row in cache.rows.values()] == [NO_CONFLICT] * checked
    assert (out.llm_cache_hits, out.llm_cache_misses) == (0, checked)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pinned_rows", "checked"), [([], 0), (["m2"], 1)], ids=["alone", "beside_a_pinned_fact"]
)
async def test_the_premise_check_reads_no_turn_hit_and_is_cached(
    prec_env: Any,
    cache: _Cache,
    monkeypatch: pytest.MonkeyPatch,
    pinned_rows: list[str],
    checked: int,
) -> None:
    """A turn of a waiting batch joins the window as a hit, and a memory row stored under
    the hit's key is pinned. The key names no stored turn, so the trust read asks for the
    memory rows of the window alone and no premise prompt prints the turn; a pinned fact
    beside it is checked by its own text, in a call that is cached. Fails when the check
    reads the turn hit's key, which prints the turn under its trusted heading."""
    monkeypatch.setattr(settings, "memory_ask_premise_check", True)
    turn_key = pending_hits([WAITING_TURN], namespace="ns")[0].memory_key
    trust_reads = _pinned(prec_env, cache, monkeypatch, turn_key, *pinned_rows)
    _replies(prec_env, *[NO_CONFLICT] * checked, ANSWER)
    out = await _ask(precedents=False, **_a_waiting_batch(monkeypatch))
    await settle()
    *premises, synthesis = (user for _system, user in prec_env.llm.calls)
    assert [sorted(keys) for keys in trust_reads] == [["m1", "m2"]] and TURN in synthesis
    assert len(premises) == checked
    for premise in premises:
        assert "Trusted memories:" in premise and "[m2] (pinned)" in premise
        assert TURN not in premise and turn_key not in premise
    assert cache.reads == checked
    assert [row["text"] for row in cache.rows.values()] == [NO_CONFLICT] * checked
    assert (out.llm_cache_hits, out.llm_cache_misses) == (0, checked)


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
