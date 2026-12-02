"""The kind facet of memory.search: `kinds_first` fills the window with the requested
kinds first and serves them ahead of the rest, the gates still reading rank order; and
`short_summaries` serves a `kind:summary` row by its head with the rest one memory.get
away, while every other row keeps `bodies`."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app.search.payload import _apply_bodies
from server.memory.domain.context_block import assemble_context_block, serve_kinds_first
from server.memory.domain.memory_kinds import kind_tags, kinds_lead, kinds_window

LESSONS = kind_tags(["false_positive", "maintainer_preference"])


def _hit(
    key: str, score: float, *tags: str, source: str = "fact", text: str = ""
) -> _MemorySearchHit:
    h = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text or f"text of {key}",
        distance=1.0 - score,
        similarity=score,
        rank_score=score,
        source=source,
        namespace="n",
    )
    h._row_tags = tags
    return h


def _keys(hits: list[Any]) -> list[str]:
    return [h.memory_key for h in hits]


def _review_pool() -> list[_MemorySearchHit]:
    """What a pull-request review recalled: summaries outrank the lessons."""
    summaries = [_hit(f"s{i}", 0.9 - i * 0.01, "kind:summary") for i in range(6)]
    lessons = [
        _hit("fp", 0.6, "kind:false_positive", "polarity:negative"),
        _hit("mp", 0.5, "kind:maintainer_preference"),
    ]
    return summaries + lessons


# ---------------------------------------------------------------- kind tags


def test_kind_names_become_kind_tags_with_or_without_the_prefix():
    assert kind_tags(["false_positive", "kind:summary", " ", "kind:", " x "]) == {
        "kind:false_positive",
        "kind:summary",
        "kind:x",
    }
    assert kind_tags([]) == frozenset()


# ---------------------------------------------------------------- the window


def test_the_window_takes_the_requested_kinds_first_and_keeps_rank_order():
    out = assemble_context_block(_review_pool(), top_k=4, lead_kinds=LESSONS)
    # both lessons are in, the two best summaries fill the rest, in rank order
    assert _keys(out) == ["s0", "s1", "fp", "mp"]


def test_no_kinds_is_the_rank_order_window():
    pool = _review_pool()
    assert _keys(assemble_context_block(pool, top_k=4)) == ["s0", "s1", "s2", "s3"]
    assert _keys(kinds_window(pool, 4, frozenset())) == ["s0", "s1", "s2", "s3"]


def test_more_rows_of_the_kinds_than_the_window_holds_fill_it_by_rank():
    pool = [_hit(f"l{i}", 0.5 - i * 0.01, "kind:false_positive") for i in range(5)]
    pool.insert(0, _hit("s", 0.9, "kind:summary"))
    assert _keys(kinds_window(pool, 3, LESSONS)) == ["l0", "l1", "l2"]


def test_a_hit_with_no_tags_read_has_no_kind():
    unread = _hit("u", 0.95)
    unread._row_tags = None
    assert _keys(kinds_window([unread, _hit("fp", 0.4, "kind:false_positive")], 1, LESSONS)) == [
        "fp"
    ]


# ---------------------------------------------------------------- served order


def test_the_served_window_leads_with_the_requested_kinds():
    window = assemble_context_block(_review_pool(), top_k=4, lead_kinds=LESSONS)
    assert _keys(serve_kinds_first(window, LESSONS)) == ["fp", "mp", "s0", "s1"]


def test_pinned_and_sub_floor_rows_keep_their_places():
    derived = _hit("derived", 1.0, source="derived")
    weak_lesson = _hit("weak", 0.1, "kind:false_positive")
    weak_lesson.score_components = {"below_floor": 1.0}
    window = [derived, _hit("s0", 0.9, "kind:summary"), _hit("fp", 0.6, "kind:false_positive")]
    window.append(weak_lesson)
    assert _keys(serve_kinds_first(window, LESSONS)) == ["derived", "fp", "s0", "weak"]


def test_the_page_tail_leads_with_the_requested_kinds():
    tail = [_hit("s2", 0.8, "kind:summary"), _hit("mp", 0.4, "kind:maintainer_preference")]
    assert _keys(kinds_lead(tail, LESSONS)) == ["mp", "s2"]
    assert kinds_lead(tail, frozenset()) is tail


# ---------------------------------------------------------------- short summaries


@pytest.fixture
def excerpt_chars(monkeypatch: pytest.MonkeyPatch) -> int:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_excerpt_chars", 60)
    return 60


def _bodies_pool() -> list[_MemorySearchHit]:
    summary = _hit("pr/136432", 0.9, "kind:summary", text="PR#136432 (SQL): " + "changes " * 200)
    lesson = _hit("lesson", 0.6, "kind:false_positive", text="BUG hypothesis rejected: " * 20)
    short = _hit("short-summary", 0.5, "kind:summary", text="PR#1: a typo fix.")
    return [summary, lesson, short]


def _input(bodies: str, short: bool) -> SimpleNamespace:
    return SimpleNamespace(bodies=bodies, short_summaries=short, top_k=5, explain=None)


def test_under_full_a_summary_is_served_by_its_head_and_a_lesson_whole(excerpt_chars: int):
    summary, lesson, short = hits = _bodies_pool()
    lesson_text, short_text = lesson.content_excerpt, short.content_excerpt
    assert _apply_bodies(hits, _input("full", True)) == 1
    assert len(summary.content_excerpt) == excerpt_chars
    assert summary.content_excerpt.startswith("PR#136432 (SQL): ")
    assert summary.content_excerpt.endswith("…")
    assert summary.body_truncated is True
    assert summary.next == 'memory.get(memory_key="pr/136432")'
    # a lesson keeps its body; a summary already short is served as it is, unmarked
    assert lesson.content_excerpt == lesson_text and lesson.body_truncated is False
    assert short.content_excerpt == short_text and short.body_truncated is False
    assert short.next == ""


def test_under_excerpt_every_row_is_clipped_and_only_a_summary_is_marked(excerpt_chars: int):
    summary, lesson, _ = hits = _bodies_pool()
    assert _apply_bodies(hits, _input("excerpt", True)) == 1
    assert len(summary.content_excerpt) == len(lesson.content_excerpt) == excerpt_chars
    assert summary.body_truncated is True and lesson.body_truncated is False


def test_off_full_serves_every_body_as_it_was(excerpt_chars: int):
    hits = _bodies_pool()
    before = [h.content_excerpt for h in hits]
    assert _apply_bodies(hits, _input("full", False)) == 0
    assert [h.content_excerpt for h in hits] == before
    assert not any(h.body_truncated for h in hits)


@pytest.mark.parametrize("bodies", ["unit", "source"])
def test_whole_values_asked_for_stay_whole(excerpt_chars: int, bodies: str):
    hits = _bodies_pool()
    before = [h.content_excerpt for h in hits]
    assert _apply_bodies(hits, _input(bodies, True)) == 0
    assert [h.content_excerpt for h in hits] == before


def test_none_blanks_a_summary_without_marking_it(excerpt_chars: int):
    summary, _, _ = hits = _bodies_pool()
    assert _apply_bodies(hits, _input("none", True)) == 0
    assert summary.content_excerpt == "" and summary.body_truncated is False


def test_a_summary_that_is_a_decision_or_constraint_is_read_whole(excerpt_chars: int):
    summary = _hit("c", 0.9, "kind:summary", "constraint", text="never " * 100)
    text = summary.content_excerpt
    assert _apply_bodies([summary], _input("full", True)) == 0
    assert summary.content_excerpt == text


# ---------------------------------------------------------------- wire and callers


def test_the_wire_fields_default_to_rank_order_and_stored_bodies():
    s = MemorySearchInput(org="o", namespace="n", query="q")
    assert s.kinds_first == [] and s.short_summaries is False
    assert SearchInput(org="o", namespace="n", query="q").kinds_first == []
    with pytest.raises(ValueError):
        MemorySearchInput(org="o", namespace="n", query="q", kinds_first=["k"] * 17)


def test_loom_search_reads_summaries_short_and_passes_the_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.loom_search import fanout

    seen: list[MemorySearchInput] = []

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        seen.append(inp)
        return MemorySearchOutput(results=[], embedding_model="fake")

    async def prepare(inp: Any, repo_namespace: str) -> Any:
        return None, SimpleNamespace(marked=False)

    async def knowledge(prepared: Any, plan: Any) -> Any:
        raise RuntimeError("no knowledge leg here")

    async def nothing(*a: Any, **k: Any) -> Any:
        return []

    async def no_conversations(*a: Any, **k: Any) -> Any:
        raise RuntimeError("no conversation leg here")

    async def namespaces(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    monkeypatch.setattr(fanout, "_prepare_knowledge", prepare)
    monkeypatch.setattr(fanout, "_run_knowledge", knowledge)
    monkeypatch.setattr(fanout, "search_profile", nothing)
    monkeypatch.setattr(fanout, "_conversation_leg", no_conversations)
    monkeypatch.setattr(fanout, "tracker_leg", nothing)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr(fanout, "answer_first", lambda payload, *a, **k: payload)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    asyncio.run(
        fanout.search_sections(
            org="o",
            namespace="n",
            agent="a",
            query="review the pull request",
            top_k=5,
            tags=[],
            namespace_scope="this",
            recipe="",
            bodies="excerpt",
            page="",
            explain=False,
            repo_namespace="",
            tracker_plan=None,
            kinds_first=("false_positive",),
        )
    )
    (inp,) = seen
    assert inp.short_summaries is True and inp.kinds_first == ["false_positive"]


def test_context_pack_reads_summaries_short(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    seen: list[Any] = []

    async def search(inp: Any) -> Any:
        seen.append(inp)
        return MemorySearchOutput(results=[], embedding_model="fake")

    async def no_procedures(inp: Any) -> Any:
        return SimpleNamespace(matches=[])

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", no_procedures)
    asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="n",
                agent="claude-code",
                query="review the pull request",
                only_sections=["memories"],
            )
        )
    )
    assert [s.short_summaries for s in seen] == [True]
