"""memory.ask window cuts: the similarity knee, the proof that ask makes no
judge call, and the synthesis legs that share this file's fixture. The bench
judge's tests live in bench/test_relevance_gate.py.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app import ask_literal_evidence, code_grounding, pending_evidence
from server.memory.app.ask import cascade, completion, identifiers, pool
from server.memory.app.search import evidence
from server.settings import settings
from tests.unit.test_memory_code_staleness import _link

# ---- through memory.ask ---------------------------------------------------


class _FakeLLM:
    provider = "fake"
    model = "fake-llm"

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        self.calls.append((system, user))
        return SimpleNamespace(text=self._replies.pop(0) if self._replies else "")


def _hit(key: str, excerpt: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


@pytest.fixture
def ask_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    # The temporal raw pass is on by default; these
    # tests script the LLM replies for other mechanisms, so pin it off here.

    monkeypatch.setattr("server.memory.app.ask.pool.looks_temporal", lambda *a, **k: False)
    import server.llm.client as llm_client
    import server.memory.app.search as hsearch
    import server.observability.budget as budget
    from server.settings import settings

    env = SimpleNamespace()
    env.hits = [
        _hit("m1", "favorite color is blue"),
        _hit("m2", "bought a blue car in 2019"),
        _hit("m3", "sister's favorite color is green"),
        _hit("m4", "favorite food is sushi"),
        _hit("m5", "repainted the fence blue"),
    ]
    env.llm = _FakeLLM(["Your favorite color is blue [m1]."])

    async def fake_search(search_input: Any) -> MemorySearchOutput:
        return MemorySearchOutput(results=env.hits, embedding_model="fake-embed")

    async def fake_over_cap(org: str, ns: str, *, user_id: str = "") -> bool:
        return False

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    monkeypatch.setattr(budget, "namespace_over_cap", fake_over_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: env.llm)
    monkeypatch.setattr(settings, "memory_ask_relevance_gate_min_keep", 2)
    monkeypatch.setattr(settings, "memory_ask_identifier_injection", False)
    return env


async def _run(**overrides: Any):
    from server.memory.app.ask.handler import handle_memory_ask

    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "query": "what is my favorite color",
    }
    base.update(overrides)
    return await handle_memory_ask(MemoryAskInput(**base))


async def test_ask_makes_no_judge_call_and_reads_every_row(ask_env) -> None:
    out = await _run()
    assert out.source == "synthesized"
    assert out.gate_mode == "" and out.gate_kept == 0 and out.gate_dropped == 0
    # Exactly one LLM call: the synthesis. Every row reached it.
    assert len(ask_env.llm.calls) == 1
    assert "[m4]" in ask_env.llm.calls[0][1]


# ---- similarity knee ---------------------------------------

from server.memory.domain.relevance_gate import similarity_floor_cut  # noqa: E402


def _sim_rows(sims: list[float]) -> list[Any]:
    return [
        SimpleNamespace(memory_key=f"m{i + 1}", similarity=s, content_excerpt=f"r{i + 1}")
        for i, s in enumerate(sims)
    ]


def test_knee_keeps_rows_near_the_top_and_preserves_order() -> None:
    # A typical shape: a tight on-topic cluster, then a tail far below it.
    rows = _sim_rows([0.366, 0.358, 0.339, 0.330, 0.320, 0.271, 0.221, 0.155, 0.106, 0.053])
    v = similarity_floor_cut(rows, rel_floor=0.75, min_keep=3)
    assert v.mode == "knee"
    assert [m.memory_key for m in v.kept] == ["m1", "m2", "m3", "m4", "m5"]  # >= 0.2745
    assert v.dropped_keys == ["m6", "m7", "m8", "m9", "m10"]


def test_knee_is_membership_not_order() -> None:
    # A reranker put a lower-cosine row first; the cut keeps it in place.
    rows = _sim_rows([0.30, 0.34, 0.10, 0.33, 0.09])
    v = similarity_floor_cut(rows, rel_floor=0.75, min_keep=2)
    assert [m.memory_key for m in v.kept] == ["m1", "m2", "m4"]


def test_knee_floor_tops_up_by_rank() -> None:
    rows = _sim_rows([0.34, 0.32, 0.20, 0.16, 0.13])
    v = similarity_floor_cut(rows, rel_floor=0.75, min_keep=3)
    assert v.mode == "floor" and [m.memory_key for m in v.kept] == ["m1", "m2", "m3"]


def test_knee_off_small_window_and_flat_pool() -> None:
    rows = _sim_rows([0.5, 0.4, 0.3, 0.2])
    assert similarity_floor_cut(rows, rel_floor=0.0, min_keep=3).mode == "skipped"
    assert similarity_floor_cut(rows[:3], rel_floor=0.75, min_keep=3).mode == "skipped"
    flat = similarity_floor_cut(_sim_rows([0.5, 0.49, 0.48, 0.47]), rel_floor=0.75, min_keep=3)
    assert flat.mode == "kept_all" and flat.dropped == []
    zero = similarity_floor_cut(_sim_rows([0.0, 0.0, 0.0, 0.0]), rel_floor=0.75, min_keep=1)
    assert zero.mode == "kept_all"


def test_knee_reads_dict_hits_and_distance_fallback() -> None:
    rows = [
        {"memory_key": "a", "similarity": 0.5},
        {"memory_key": "b", "distance": 0.9},
        {"memory_key": "c", "similarity": 0.45},
        {"memory_key": "d", "distance": 0.95},
    ]
    v = similarity_floor_cut(rows, rel_floor=0.75, min_keep=1)
    assert [m["memory_key"] for m in v.kept] == ["a", "c"]


async def test_window_rel_floor_through_ask(ask_env, monkeypatch) -> None:
    # Hits carry similarity 0.8 each in the fixture; vary them.
    for h, s in zip(ask_env.hits, [0.80, 0.78, 0.40, 0.35, 0.30], strict=True):
        h.similarity = s
    ask_env.llm = _FakeLLM(["Your favorite color is blue [m1]."])
    out = await _run(window_rel_floor=0.75)
    assert out.gate_mode == "knee"  # two rows clear 0.6; the fixture's floor is 2
    assert (out.gate_kept, out.gate_dropped) == (2, 3)
    synth_user = ask_env.llm.calls[0][1]
    assert "[m2]" in synth_user and "[m3]" not in synth_user and "[m5]" not in synth_user
    # Unset or explicit 0 leaves the window uncut.
    ask_env.llm = _FakeLLM(["Blue [m1]."])
    out = await _run(window_rel_floor=0.0)
    assert out.gate_mode == "" and "[m5]" in ask_env.llm.calls[0][1]
    ask_env.llm = _FakeLLM(["Blue [m1]."])
    out = await _run()
    assert out.gate_mode == "" and "[m5]" in ask_env.llm.calls[0][1]


# ---- the knee beside the rows of a bound code index --------

# The cosines of the memories `m1` to `m12`. At a floor of 0.75 the cut keeps the seven
# at 0.465 or more, three quarters of the best one's 0.62.
_COSINES = [0.62, 0.60, 0.58, 0.55, 0.52, 0.50, 0.47, 0.44, 0.40, 0.36, 0.33, 0.30]
_KEPT = [f"m{i}" for i in range(1, 8)]
_CUT = [f"m{i}" for i in range(8, 13)]
_NOTE, _RECORD = "code:staleness", "code_pr:code-a:12345"
_UNITS = [f"code:code-a:src/{name}.cpp:{line}" for line, name in enumerate("abc", 1)]
_STEPS = ("pr_temporal_gate", "code_enrichment", "pr_grounding", "code_staleness")


def _keys(rows: list[Any]) -> list[str]:
    return [m.memory_key for m in rows]


def _memory(key: str, cosine: float, memory_type: str = "semantic") -> _MemorySearchHit:
    """The memory `key` as the vector leg ranks it at `cosine`."""
    return _MemorySearchHit(
        memory_key=key,
        memory_type=memory_type,
        content_excerpt=f"the reader of {key} retries twice",
        distance=1.0 - cosine,
        similarity=cosine,
        rank_score=cosine,
        source="fact",
    )


def _code_row(key: str, similarity: float) -> _MemorySearchHit:
    """A row of the code index as the grounding builds one, at `similarity`."""
    return _MemorySearchHit(
        memory_key=key,
        memory_type="code",
        content_excerpt=f"[code index] {key}",
        distance=1.0 - similarity,
        similarity=similarity,
        rank_score=similarity,
        source="code_index",
    )


def _asked(rows: list[Any]) -> Any:
    """The run of an ask whose searches ranked `rows`, before the grounding and the cut.
    Its question names one identifier and one pull request."""
    asked = "where does helper_fn retry, and what did PR #12345 change"
    return pool._AskRun(
        search_input=MemorySearchInput(org="o", namespace="ns", query=asked),
        question=asked,
        query_text=asked,
        settings=settings,
        target_k=len(rows),
        window=len(rows),
        recency_weight=0.0,
        held_out=True,
        ranked=list(rows),
        synth_pool=list(rows),
    )


@pytest.fixture
def code_index(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The code index `code-a`, which the caller may read, bound to the ask while `bound`
    is set. Its search answers three units for the identifier the question names and its
    ledger one merged pull request, #12345. No symbol is looked up and no link is read."""
    import server.code.app.search.handler as code_search
    import server.code.app.symbol as code_symbol
    import server.code.domain.idents as idents
    import server.code.store.index as code_store
    from server.code.app import closing

    index = SimpleNamespace(bound=True)

    async def target(*_a: Any) -> tuple[str, str]:
        return ("o", "code-a") if index.bound else ("", "")

    async def search(_input: Any) -> Any:
        units = [
            SimpleNamespace(
                path=f"src/{name}.cpp",
                start_line=line,
                symbol=name,
                signature="",
                description="",
                recent_prs=[],
            )
            for line, name in enumerate("abc", 1)
        ]
        return SimpleNamespace(abstain=False, as_of={"branch": "main"}, results=units)

    async def no_definition(_input: Any) -> Any:
        return SimpleNamespace(definitions=[])

    class _Ledger:
        async def prs_by_number(self, org: str, ns: str, numbers: list[int], **_k: Any) -> Any:
            merged = {"pr_number": 12345, "author": "ci", "title": "retry the read"}
            return {12345: merged | {"merged_at": datetime(2026, 9, 14)}}

        async def items_by_number(self, *_a: Any, **_k: Any) -> dict[int, Any]:
            return {}

    async def no_closing_links(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(code_grounding, "_authorized_code_target", target)
    monkeypatch.setattr(idents, "embedded_idents", lambda _query: {"helper_fn"})
    monkeypatch.setattr(code_search, "handle_code_search", search)
    monkeypatch.setattr(code_symbol, "handle_code_symbol", no_definition)
    monkeypatch.setattr(code_store, "CodeRepo", _Ledger)
    monkeypatch.setattr(closing, "attach", no_closing_links)
    monkeypatch.setattr(settings, "memory_ask_code_hop_symbols", 0)
    return index


@pytest.mark.parametrize(
    ("steps", "before", "after"),
    [
        pytest.param({"code_staleness"}, [_NOTE], [], id="note"),
        pytest.param({"code_enrichment"}, [], _UNITS, id="units"),
        pytest.param({"pr_grounding"}, [_RECORD], [], id="pull_request"),
        pytest.param(set(_STEPS), [_NOTE, _RECORD], _UNITS, id="all"),
    ],
)
async def test_the_cut_keeps_the_same_memories_beside_the_rows_of_a_bound_code_index(
    code_index: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    steps: set[str],
    before: list[str],
    after: list[str],
) -> None:
    """Twelve memories are cut at a floor of 0.75, once with no code index bound and once
    beside the rows a bound one adds: the note on code that moved, three code units, the
    record of one pull request, or all five. Both cuts keep `m1` to `m7`, the memories
    within three quarters of the best memory's cosine, cut `m8` to `m12` and count seven
    rows kept and five cut. Each row of the code index stays where the grounding put it.
    Fails when the cut measures a row of the code index."""
    for step in _STEPS:
        monkeypatch.setattr(settings, f"memory_ask_{step}", step in steps)
    runs: dict[bool, Any] = {}
    for bound in (False, True):
        code_index.bound = bound
        rows = [_memory(f"m{i}", cosine) for i, cosine in enumerate(_COSINES, 1)]
        for row in rows:  # the links the search read: `m2` is about code that changed
            row._code_links = [_link("m2", "changed")] if row.memory_key == "m2" else []
        runs[bound] = _asked(rows)
        await pool._ground_and_cut(runs[bound], window_rel_floor=0.75)
    for run in runs.values():
        assert (run.gate_mode, run.gate_kept, run.gate_dropped) == ("knee", 7, 5)
        assert (_keys(run.ranked), _keys(run.cut)) == (_KEPT, _CUT)
    assert _keys(runs[False].synth_pool) == _KEPT
    assert _keys(runs[True].synth_pool) == [*before, *_KEPT, *after]
    of_the_index = [m.source == "code_index" for m in runs[True].synth_pool]
    assert of_the_index == [True] * len(before) + [False] * 7 + [True] * len(after)


@pytest.fixture
def between_code_rows(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """The grounding puts the pool between two rows of the code index, the first at
    similarity 1.0 and the last at 0.0. Returns the two rows."""
    first = _code_row("code:code-a:src/a.cpp:1", 1.0)
    last = _code_row("code:code-a:src/b.cpp:2", 0.0)

    async def grounded(query: str, search_input: Any, hits: list[Any], config: Any) -> list[Any]:
        return [first, *hits, last]

    monkeypatch.setattr(code_grounding, "apply_code_grounding", grounded)
    return first, last


async def test_the_cut_measures_no_row_of_the_bound_code_index(
    between_code_rows: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five memories stand between a row of the code index at similarity 1.0 and one at
    0.0. At a floor of 0.75 and a kept minimum of 2 the cut holds the memories against
    the best of them, 0.62: it keeps the two at 0.62 and 0.60 and cuts the other three,
    the last a memory its writer typed `code`. Both rows of the code index keep their
    places and neither is counted. Fails when the cut measures a row of the code index,
    or tells one by its type where the leg that built it marks it (`source`)."""
    first, last = between_code_rows
    monkeypatch.setattr(settings, "memory_ask_relevance_gate_min_keep", 2)
    rows = [
        _memory("m1", 0.62),
        _memory("m2", 0.60),
        _memory("m3", 0.30),
        _memory("m4", 0.28),
        _memory("m5", 0.10, memory_type="code"),
    ]
    run = _asked(rows)
    await pool._ground_and_cut(run, window_rel_floor=0.75)
    assert _keys(run.synth_pool) == [first.memory_key, "m1", "m2", last.memory_key]
    assert (_keys(run.ranked), _keys(run.cut)) == (["m1", "m2"], ["m3", "m4", "m5"])
    assert (run.gate_mode, run.gate_kept, run.gate_dropped) == ("knee", 2, 3)


async def test_the_cut_skips_a_pool_whose_measured_rows_are_the_kept_minimum(
    between_code_rows: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three memories stand between the two rows of the code index, and the kept minimum
    is 3: the cut has no more rows to measure than it must keep, so it does not run. No
    row is cut, the counts say no cut ran and the pool keeps its five rows in order.
    Fails when a row of the code index counts among the rows the cut measures."""
    first, last = between_code_rows
    monkeypatch.setattr(settings, "memory_ask_relevance_gate_min_keep", 3)
    rows = [_memory("m1", 0.62), _memory("m2", 0.30), _memory("m3", 0.10)]
    run = _asked(rows)
    await pool._ground_and_cut(run, window_rel_floor=0.75)
    assert (run.gate_mode, run.gate_kept, run.gate_dropped) == ("", 0, 0)
    assert run.cut == []
    assert _keys(run.synth_pool) == [first.memory_key, "m1", "m2", "m3", last.memory_key]
    assert _keys(run.ranked) == ["m1", "m2", "m3"]


# ---- the knee and the tier router beside the rows the ask's own legs add ----


@pytest.fixture
def no_code_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """No code index is bound: the grounding hands the pool back as it stands."""

    async def unchanged(query: str, search_input: Any, hits: list[Any], config: Any) -> list[Any]:
        return hits

    monkeypatch.setattr(code_grounding, "apply_code_grounding", unchanged)


def _named(keys: list[str], memories: list[Any]) -> list[Any]:
    """The rows `keys` as identifier injection builds them for an identifier the question
    names: a fact, or a passage for a key that starts `chunk:`."""
    rows = [
        {"memory_key": key, "content_excerpt": f"{key} cites #12345", "memory_type": "semantic"}
        for key in keys
    ]
    return identifiers._injected_hits(rows, memories)


def _chased(memories: list[Any]) -> list[Any]:
    """One row the identifier chase reached, at the place the chase gives its rows."""
    rows = _named(["chased1"], memories)
    for row in rows:
        row.rank_score = row.similarity = 0.9
    return rows


def _record(memories: list[Any]) -> list[Any]:
    """One typed record as the record leg serves it: its similarity is its lexical rank
    score."""
    return [
        _MemorySearchHit(
            memory_key="record:plans:1",
            memory_type="record",
            content_excerpt="plans: the reader retries twice",
            distance=0.1,
            similarity=0.9,
            rank_score=0.9,
            source="record",
        )
    ]


def _date_span(memories: list[Any]) -> list[Any]:
    span = {"interval_days": 12, "from_date": "2026-01-01", "to_date": "2026-01-13"}
    return [evidence._temporal_diff_evidence_hit(span, memories, namespace="ns")]


def _count(memories: list[Any]) -> list[Any]:
    counted = {"op": "count", "count": 3, "items": [], "source_class": ""}
    return [evidence._derived_evidence_hit(counted, memories, namespace="ns")]


def _waiting_turn(memories: list[Any]) -> list[Any]:
    turn = pending_evidence.PendingTurn(
        queue_id="q1", session_id="s1", index=0, role="user", content="it retries", score=1.0
    )
    return pending_evidence.pending_hits([turn], namespace="ns")


def _completed(memories: list[Any]) -> list[Any]:
    rows = [
        {"memory_key": f"facet{i}", "content_excerpt": f"facet {i}", "memory_type": "semantic"}
        for i in range(1, 5)
    ]
    return completion._completion_hits(rows, memories, "facet completion")


def _count_turns(memories: list[Any]) -> list[Any]:
    turns = [
        {"content": f"retry {i}", "observed_at": f"2026-01-0{i} 10:0{i}:00", "session_id": "s1"}
        for i in (1, 2)
    ]
    return ask_literal_evidence.turn_hits(turns, memories, max_hits=5)


# The rows a leg of the ask adds beside the memories its searches ranked, each built by
# the leg's own constructor: the builder, whether its rows stand before the memories,
# and the scale of the memories' cosines (a waiting turn stands at 0.5, over halved ones).
_LEG_ROWS: dict[str, tuple[Any, bool, float]] = {
    "date_span": (_date_span, True, 1.0),
    "count": (_count, True, 1.0),
    "named_fact": (lambda memories: _named(["named1"], memories), True, 1.0),
    "three_named_facts": (
        lambda memories: _named(["named1", "named2", "named3"], memories),
        True,
        1.0,
    ),
    "named_passage": (lambda memories: _named(["chunk:s1:1"], memories), True, 1.0),
    "chased": (_chased, True, 1.0),
    "record": (_record, True, 1.0),
    "waiting_turn": (_waiting_turn, True, 0.5),
    "completed": (_completed, False, 1.0),
    "count_turns": (_count_turns, False, 1.0),
}


@pytest.mark.parametrize("kind", list(_LEG_ROWS))
async def test_the_cut_measures_only_the_rows_a_search_scored_by_cosine(
    no_code_index: None, kind: str
) -> None:
    """Twelve memories a search scored by cosine are cut at a floor of 0.75 beside the
    rows one leg of the ask adds: a date span, a count over derived facts, one or three
    facts or a passage read by an identifier, a row the identifier chase reached, a typed
    record or a turn of a waiting batch before them, or four completion rows or two turns
    read for a count after them. The cut keeps `m1` to `m7`, the memories within three
    quarters of the best memory's cosine, cuts `m8` to `m12` and counts seven rows kept
    and five cut. Each row of the leg stays where it stood, in the pool and among the
    ranked rows. Fails when the cut measures a row whose `source` is no plane a search
    scores by cosine, or a row a leg of the ask read by an identifier, a key or its
    words."""
    build, first, scale = _LEG_ROWS[kind]
    memories = [_memory(f"m{i}", cosine * scale) for i, cosine in enumerate(_COSINES, 1)]
    added = build(memories)
    before, after = (added, []) if first else ([], added)
    run = _asked([*before, *memories, *after])
    await pool._ground_and_cut(run, window_rel_floor=0.75)
    assert (run.gate_mode, run.gate_kept, run.gate_dropped) == ("knee", 7, 5)
    assert _keys(run.cut) == _CUT
    kept = [*_keys(before), *_KEPT, *_keys(after)]
    assert (_keys(run.synth_pool), _keys(run.ranked)) == (kept, kept)


async def test_a_memory_far_below_the_best_measured_row_is_cut_beside_an_unmeasured_row(
    no_code_index: None,
) -> None:
    """Four memories at cosines 0.10, 0.50, 0.48 and 0.46 stand before one fact the ask
    read by an identifier. At a floor of 0.75 and the default kept minimum of 3 the cut
    holds the memories against the best of them, 0.50: it cuts the first and keeps the
    other three, which meet the kept minimum, and the fact keeps its place uncounted.
    Fails when the row read by an identifier is the best row the memories are held
    against, or counts toward the kept minimum."""
    memories = [
        _memory(key, cosine)
        for key, cosine in (("m1", 0.10), ("m2", 0.50), ("m3", 0.48), ("m4", 0.46))
    ]
    (named,) = _named(["named1"], memories)
    run = _asked([*memories, named])
    await pool._ground_and_cut(run, window_rel_floor=0.75)
    assert (run.gate_mode, run.gate_kept, run.gate_dropped) == ("knee", 3, 1)
    assert _keys(run.cut) == ["m1"]
    assert _keys(run.synth_pool) == ["m2", "m3", "m4", "named1"]


def _governed_definition(similarity: float) -> _MemorySearchHit:
    """A governed definition as the term leg serves it, scored at `similarity`."""
    return _MemorySearchHit(
        memory_key="definition/colour",
        memory_type="definition",
        content_excerpt="colour: the paint of the reader's case",
        distance=1.0 - similarity,
        similarity=similarity,
        governed=True,
    )


def _routed(rows: list[Any], *, cheap: str | None, mid: str | None) -> tuple[str, str]:
    """The tier and the reason the router gives the settled window `rows` of a question
    that names no identifier, over a retrieval of medium risk at a confidence of 0.7."""
    run = _asked(rows)
    run.memories = list(rows)
    run.query_text = "what colour is it"
    run.retrieval = SimpleNamespace(
        retrieval_confidence=0.7, retrieval_risk="medium", route_agreement=0.9
    )
    tier, reason, _client, _stage = cascade._route_tier(
        run,
        llm="strong",
        llm_cheap=cheap,
        llm_mid=mid,
        hedge_ident="",
        budget_ratio=0.0,
        route_prior="",
        route_prior_max_cheap=0.0,
        mid_routes="uncertain",
    )
    return tier, reason


# The row that leads a window, by the leg that builds it; `none` is a window of
# memories alone.
_LEADING_ROWS: dict[str, Any] = {
    "note": lambda memories: [_code_row("code:staleness", 1.0)],
    "date_span": _date_span,
    "named_fact": lambda memories: _named(["named1"], memories),
    "scored_definition": lambda memories: [_governed_definition(0.85)],
    "waiting_turn": _waiting_turn,
    "definition": lambda memories: [_governed_definition(0.0)],
    "none": lambda memories: [],
}


@pytest.mark.parametrize(
    "leading", ["note", "date_span", "named_fact", "scored_definition", "none"]
)
def test_the_router_reads_the_first_measured_row_of_the_window_as_its_top_hit(
    leading: str,
) -> None:
    """A settled window holds two memories at cosines 0.60 and 0.50, alone or behind a
    row the router does not measure: the note of the code index, a date span or a fact
    read by an identifier at similarity 1.0, or a governed definition at 0.85. Its top
    similarity is the first memory's 0.60, under the 0.70 an easy question needs: with a
    cheap client the ask keeps the strong tier as `weak_top_hit`, and with a mid client
    and no cheap one the mid tier takes it. Fails when the router reads the similarity
    of the window's first row, whatever leg built it."""
    memories = [_memory("m1", 0.60), _memory("m2", 0.50)]
    window = [*_LEADING_ROWS[leading](memories), *memories]
    assert _routed(window, cheap="cheap", mid=None) == ("strong", "weak_top_hit")
    assert _routed(window, cheap=None, mid="mid") == ("mid", "weak_top_hit:mid")


@pytest.mark.parametrize("leading", ["waiting_turn", "definition", "none"])
def test_the_router_reads_past_a_leading_row_it_does_not_measure(leading: str) -> None:
    """A settled window holds two memories at cosines 0.80 and 0.75, alone or behind a
    row the router does not measure: a turn of a waiting batch at similarity 0.5 or a
    governed definition at 0.0. Its top similarity is the first memory's 0.80: with a
    cheap client the ask is an easy question for the cheap tier, and with a mid client
    and no cheap one it stays on the strong tier, which says no cheap tier exists. Fails
    when the router reads the similarity of the window's first row, whatever leg built
    it."""
    memories = [_memory("m1", 0.80), _memory("m2", 0.75)]
    window = [*_LEADING_ROWS[leading](memories), *memories]
    assert _routed(window, cheap="cheap", mid=None) == ("cheap", "easy_question")
    assert _routed(window, cheap=None, mid="mid") == ("strong", "easy_question:no_cheap_tier")


def test_a_window_with_no_measured_row_keeps_the_strong_tier() -> None:
    """A settled window holds a date span and a row of the code index and no memory: no
    row of it is measured, so its top similarity is 0.0 and the ask keeps the strong
    tier as `weak_top_hit`. Fails when a row at a constant similarity is the router's
    top hit."""
    window = [*_date_span([]), _code_row("code:code-a:src/a.cpp:1", 1.0)]
    assert _routed(window, cheap="cheap", mid=None) == ("strong", "weak_top_hit")


def test_a_row_a_search_placed_by_tier_is_not_measured() -> None:
    """A row a search placed by its recent tier, at similarity 0.0 with the tier's name
    in its score components, leads two memories at cosines 0.80 and 0.75. The ask
    measures the two memories alone, as the search's own gates do (`_has_cosine`), so
    the router's top similarity is 0.80, an easy question for the cheap tier. Fails
    when the ask tells the rows it measures by their `source` alone."""
    placed = _MemorySearchHit(
        memory_key="recent1",
        memory_type="semantic",
        content_excerpt="the newest note of the run",
        distance=1.0,
        similarity=0.0,
        rank_score=0.0,
        score_components={"recent_first": 1.0},
    )
    memories = [_memory("m1", 0.80), _memory("m2", 0.75)]
    assert _keys(pool._measured_rows([placed, *memories])) == ["m1", "m2"]
    assert _routed([placed, *memories], cheap="cheap", mid=None) == ("cheap", "easy_question")


# ---- loss-analysis follow-ups in memory.ask ---------------------------------


async def test_count_question_widens_the_synthesis_window(ask_env, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_ask_count_window", 30)
    ask_env.hits = [_hit(f"m{i}", f"heirloom number {i} from a relative") for i in range(1, 21)]
    ask_env.llm = _FakeLLM(["ANSWER: 20 [m1]"])
    out = await _run(query="How many antique items did I inherit from my family members?")
    assert out.source == "synthesized"
    assert "[m20]" in ask_env.llm.calls[0][1]  # all 20 reached the synthesizer
    # A non-count question keeps the default 15-row window.
    ask_env.llm = _FakeLLM(["Blue [m1]."])
    await _run(query="what is my favorite color")
    assert "[m16]" not in ask_env.llm.calls[0][1] and "[m15]" in ask_env.llm.calls[0][1]


async def test_resolved_relative_date_is_told_to_the_synthesizer(ask_env) -> None:
    ask_env.llm = _FakeLLM(["No, alone [m1]."])
    await _run(
        query="I mentioned visiting a museum two months ago. Did I visit with a friend or not?",
        observation_date="2023-03-11",
    )
    system = ask_env.llm.calls[0][0]
    assert "resolves to about 2023-01-1" in system  # ~2 months before 2023-03-11


# ---- GitHub-items fallback on abstain ------------------------


async def _abstaining_env(
    ask_env, monkeypatch, items: dict[int, dict[str, Any]], code_ns: str = "code-x"
):
    from server.code.store.index import CodeRepo
    from server.memory.app import code_grounding as mcg

    ask_env.hits = []  # retrieval finds nothing → the abstain branch
    calls: list[tuple[str, str, list[int]]] = []

    async def fake_items(self, org: str, ns: str, numbers: list[int]) -> dict[int, dict[str, Any]]:
        calls.append((org, ns, list(numbers)))
        return {n: dict(items[n]) for n in numbers if n in items}

    monkeypatch.setattr(CodeRepo, "items_by_number", fake_items)

    async def fake_prs(self, org, ns, numbers, **k):  # No PR-history rows here
        return {}

    monkeypatch.setattr(CodeRepo, "prs_by_number", fake_prs)
    monkeypatch.setattr(mcg, "_resolve_code_target", lambda si, st: ("clickhouse", code_ns))
    return calls


async def test_gh_items_fallback_answers_a_known_pr_number(ask_env, monkeypatch) -> None:
    from datetime import datetime as _dt

    calls = await _abstaining_env(
        ask_env,
        monkeypatch,
        {
            117968: {
                "is_pr": 1,
                "state": "open",
                "author": "dev-alice",
                "title": "Fix the thing",
                "opened_at": _dt(2026, 9, 10, 8, 0),
                "closed_at": None,
                "merged_at": None,
            },
        },
    )
    ask_env.llm = _FakeLLM(["should not be called"])
    out = await _run(query="What do we know about PR #117968?", gh_items_fallback=True)
    assert out.source == "record" and out.abstain is False
    assert (
        "#117968 is a PR" in out.answer
        and "opened by @dev-alice" in out.answer
        and "Fix the thing" in out.answer
    )
    assert out.memory_keys == ["gh_item:code-x:117968"]
    assert calls and calls[0][1] == "code-x" and 117968 in calls[0][2]
    assert ask_env.llm.calls == []  # no synthesis: the record IS the answer


async def test_gh_items_fallback_unknown_number_still_abstains(ask_env, monkeypatch) -> None:
    calls = await _abstaining_env(ask_env, monkeypatch, {})
    out = await _run(query="What do we know about PR #999999?", gh_items_fallback=True)
    assert (
        out.source == "abstained" and out.abstain is True
    )  # absence is unknown, never "no such PR"
    assert calls  # it did look


async def test_gh_items_fallback_on_by_default_off_per_request_needs_a_number(
    ask_env, monkeypatch
) -> None:
    """On by default; the per-request flag still switches it off."""
    from datetime import datetime as _dt

    calls = await _abstaining_env(
        ask_env,
        monkeypatch,
        {
            117968: {
                "is_pr": 1,
                "state": "open",
                "author": "a",
                "title": "t",
                "opened_at": _dt(2026, 9, 10),
            },
        },
    )
    out = await _run(query="What do we know about PR #117968?", gh_items_fallback=False)
    assert out.source == "abstained" and calls == []
    out = await _run(query="What do we know about the CI failures?", gh_items_fallback=True)
    assert out.source == "abstained" and calls == []
    out = await _run(query="What do we know about PR #117968?")
    assert out.source == "record" and calls


async def test_gh_items_fallback_replaces_the_hedged_synthesis(ask_env, monkeypatch) -> None:
    """Retrieval found neighbours about OTHER PRs (entity_absent → hedge path):
    the item record answers instead of a hedged synthesis."""
    from datetime import datetime as _dt

    import server.memory.app.search as hsearch
    from server.memory.api.models_search import MemorySearchOutput

    calls = await _abstaining_env(
        ask_env,
        monkeypatch,
        {
            119618: {
                "is_pr": 1,
                "state": "open",
                "author": "bob",
                "title": "Speed up merges",
                "opened_at": _dt(2026, 9, 11, 9, 0),
                "closed_at": None,
                "merged_at": None,
            },
        },
    )
    hits = [
        _hit("m1", "PR #117040 was merged after CI passed"),
        _hit("m2", "PR #116395 is waiting on review"),
    ]

    async def fake_search(search_input: Any) -> MemorySearchOutput:
        return MemorySearchOutput(
            results=hits,
            embedding_model="fake-embed",
            abstain=True,
            abstain_reason="identifier not cited",
            abstain_code="entity_absent",
        )

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    ask_env.llm = _FakeLLM(["hedged answer that should not be produced"])
    out = await _run(query="What do we know about PR #119618?", gh_items_fallback=True)
    assert (
        out.source == "record"
        and "#119618 is a PR" in out.answer
        and "Speed up merges" in out.answer
    )
    assert ask_env.llm.calls == [] and calls
    # Off per request (on is the default): the hedge path
    # synthesizes as before.
    ask_env.llm = _FakeLLM(["I have no memory specifically about #119618 [m1]."])
    out = await _run(query="What do we know about PR #119618?", gh_items_fallback=False)
    assert out.source == "synthesized" and len(ask_env.llm.calls) == 1


# ---- when-question fallback to dated raw turns -------------


@pytest.mark.asyncio
async def test_when_question_not_recorded_is_asked_again_over_dated_turns(
    ask_env, monkeypatch
) -> None:
    import server.memory.app.ask_when_evidence as awe

    calls = {"n": 0}

    async def fake_turns(**kw):
        calls["n"] += 1
        return [
            awe.DatedTurn(
                day="2023-03-13",
                role="user",
                content="Deborah: I started a yoga class last Friday!",
            )
        ]

    monkeypatch.setattr(awe, "fetch_dated_turns", fake_turns)
    ask_env.llm = _FakeLLM(
        [
            "The memories do not record when Deborah started yoga.",
            "Deborah started the yoga class on 2023-03-10, the Friday before the 2023-03-13 turn [m1].",
        ]
    )
    out = await _run(query="When did Deborah start the yoga class?", decompose="off")
    assert out.source == "synthesized" and out.when_evidence_turns == 1
    assert "2023-03-10" in out.answer
    assert len(ask_env.llm.calls) == 2
    second_system, second_user = ask_env.llm.calls[1][0], ask_env.llm.calls[1][1]
    assert "day each was SAID" in second_system and "[turn @ 2023-03-13]" in second_user
    # (decomposition off: its LLM call would otherwise consume the first fake reply)
    # a confident first answer is not re-asked
    calls["n"] = 0
    ask_env.llm = _FakeLLM(["Deborah started yoga on 2023-03-10 [m1]."])
    out = await _run(query="When did Deborah start the yoga class?", decompose="off")
    assert calls["n"] == 0 and out.when_evidence_turns == 0 and len(ask_env.llm.calls) == 1
    # A non-when question that says not recorded is
    # re-asked over the turns too, under the not-recorded note

    ask_env.llm = _FakeLLM(
        ["The memories do not record what Deborah watched.", "Deborah watched Dune."]
    )
    out = await _run(query="What movie did Deborah watch?", decompose="off")
    assert calls["n"] == 1 and out.when_evidence_turns == 1 and "Dune" in out.answer
    assert awe.NOT_RECORDED_NOTE.strip()[:40] in ask_env.llm.calls[1][0]


async def test_deep_first_answer_that_says_not_recorded_is_read_again_over_turns(monkeypatch):
    """The second reading also runs when the
    deep-first order served the deep answer and the first synthesis never ran."""
    from types import SimpleNamespace

    import server.memory.app.ask_when_evidence as awe
    from server.memory.app.ask import synthesis

    calls = {"n": 0, "kw": None}

    async def fake_turns(**_kw):
        calls["n"] += 1
        return [
            SimpleNamespace(text="I finished The Nightingale in three weeks", said_at="2023-05-24")
        ]

    async def fake_synth(_client, _q, _mem, _chars, **kw):
        calls["kw"] = kw
        return "Three weeks [turn @ 2023-05-24]"

    monkeypatch.setattr(awe, "fetch_dated_turns", fake_turns)
    monkeypatch.setattr(awe, "render_turns", lambda turns: "[turn @ 2023-05-24] " + turns[0].text)
    monkeypatch.setattr(synthesis, "_synthesize", fake_synth)
    second, n = await synthesis._not_recorded_second(
        None,
        "How long did The Nightingale take?",
        [],
        400,
        {"premise_system": "P."},
        search_input=SimpleNamespace(
            org="o", namespace="n", agent="a", user_id=None, session_id=None, session_ids=[]
        ),
        answer="The memories do not record how long The Nightingale took.",
        held_out=True,
    )
    assert second.startswith("Three weeks") and n == 1
    assert (
        calls["kw"]["premise_system"].startswith("P.")
        and awe.NOT_RECORDED_NOTE.strip()[:30] in calls["kw"]["premise_system"]
    )
    assert "[turn @ 2023-05-24]" in calls["kw"]["raw_evidence"]
    # a confident answer is not read again
    second, n = await synthesis._not_recorded_second(
        None,
        "How long?",
        [],
        400,
        {},
        search_input=SimpleNamespace(),
        answer="Three weeks.",
        held_out=True,
    )
    assert second == "" and n == 0
