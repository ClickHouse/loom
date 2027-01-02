"""A repeated step block becomes [same as step N], and only then."""

from __future__ import annotations

from types import SimpleNamespace

from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchTraceInput,
    _MemorySearchHit,
)
from server.memory.app.ask.rendering import _render_window, _window_lines
from server.memory.app.search.compact import apply_compact_repeats
from server.memory.domain.ask_definitions import window_claims
from server.memory.domain.repeated_blocks import (
    StepRow,
    compact_repeated_blocks,
    compact_repeated_blocks_by_step,
)

_BLOCK = "a" * 200
_SHORT = "a" * 199
_TAIL = "go to drawer " * 20


def _row(seq: int | None, text: str, run: str = "run-1") -> StepRow:
    return StepRow(seq, run, text)


def test_two_hundred_characters_are_replaced_and_one_less_stays() -> None:
    same = compact_repeated_blocks([_row(1, _BLOCK), _row(2, _BLOCK)])
    short = compact_repeated_blocks([_row(1, _SHORT), _row(2, _SHORT)])
    assert same == [_BLOCK, "[same as step 1]"]
    assert short == [_SHORT, _SHORT]


def test_one_different_character_keeps_the_block() -> None:
    changed = _BLOCK[:-1] + "b"
    texts = compact_repeated_blocks([_row(1, _BLOCK), _row(2, changed)])
    assert texts[1] == changed


def test_a_later_step_cites_the_step_that_still_shows_the_block() -> None:
    texts = compact_repeated_blocks(
        [
            _row(1, f"opened\n{_TAIL}"),
            _row(2, f"closed\n{_TAIL}"),
            _row(3, f"left\n{_TAIL}"),
        ]
    )
    assert texts[0] == f"opened\n{_TAIL}"
    assert texts[1] == "closed\n[same as step 1]"
    assert texts[2] == "left\n[same as step 1]"


def test_a_middle_block_keeps_the_lines_around_it() -> None:
    banner = "tool " * 50
    texts = compact_repeated_blocks(
        [_row(1, f"start\n{banner}\nend one"), _row(2, f"next\n{banner}\nend two")]
    )
    assert texts[1] == "next\n[same as step 1]\nend two"


def test_a_different_run_is_not_shortened() -> None:
    texts = compact_repeated_blocks([_row(1, _BLOCK, "run-a"), _row(2, _BLOCK, "run-b")])
    assert texts[1] == _BLOCK


def test_a_run_whose_steps_jump_around_is_not_shortened() -> None:
    texts = compact_repeated_blocks([_row(1, _BLOCK), _row(3, _BLOCK), _row(2, _BLOCK)])
    assert texts == [_BLOCK, _BLOCK, _BLOCK]


def test_reverse_step_order_cites_the_step_shown_first() -> None:
    texts = compact_repeated_blocks([_row(3, _BLOCK), _row(2, _BLOCK), _row(1, _BLOCK)])
    assert texts == [_BLOCK, "[same as step 3]", "[same as step 3]"]


def test_a_row_with_no_step_does_not_break_the_run() -> None:
    texts = compact_repeated_blocks([_row(1, _BLOCK), _row(None, _BLOCK), _row(2, _BLOCK)])
    assert texts[1] == _BLOCK
    assert texts[2] == "[same as step 1]"


def test_another_run_between_two_steps_does_not_hide_the_repeat() -> None:
    texts = compact_repeated_blocks(
        [_row(1, _BLOCK, "run-a"), _row(9, "something else", "run-b"), _row(2, _BLOCK, "run-a")]
    )
    assert texts[1] == "something else"
    assert texts[2] == "[same as step 1]"


def test_search_compares_steps_in_step_order_and_keeps_rank_order() -> None:
    texts = compact_repeated_blocks_by_step([_row(3, _BLOCK), _row(1, _BLOCK), _row(2, _BLOCK)])
    assert texts == ["[same as step 1]", _BLOCK, "[same as step 1]"]


def test_a_long_suffix_uses_the_same_marker() -> None:
    shared = "\n".join(["available"] * 120)
    texts = compact_repeated_blocks([_row(1, f"opened\n{shared}"), _row(2, f"closed\n{shared}")])
    assert texts[1] == "closed\n[same as step 1]"
    assert "available" not in texts[1]


def _memory(key: str, text: str, seq: int | None, when: str = "2026-01-01") -> SimpleNamespace:
    return SimpleNamespace(
        memory_key=key,
        content_excerpt=text,
        memory_type="procedural",
        stage="",
        created_at=when,
        valid_at=when,
        valid_from=None,
        valid_to=None,
        source="",
        status="active",
        score_components={},
        _seq=seq,
        _run_id="run-1",
        agent="agent",
        user_id="-",
        session_id="s",
        speaker="",
        about_other=False,
        upstream_changed=None,
        governed=None,
    )


def _lines(memories: list[SimpleNamespace]) -> list[str]:
    return _window_lines(memories, "nonce", window_claims(memories))


def test_the_ask_window_marks_a_repeated_block_and_keeps_the_stored_text() -> None:
    first = _memory("k1", f"opened\n{_TAIL}", 1)
    second = _memory("k2", f"closed\n{_TAIL}", 2)
    lines = _lines([first, second])
    assert "[same as step 1]" in lines[1]
    assert _TAIL not in lines[1]
    assert _TAIL in lines[0]
    assert second.content_excerpt == f"closed\n{_TAIL}"


def test_the_ask_window_leaves_a_rank_list_whole_when_steps_jump() -> None:
    memories = [
        _memory("k1", _BLOCK, 1),
        _memory("k3", _BLOCK, 3),
        _memory("k2", _BLOCK, 2),
    ]
    _, excerpts, mode, _ = _render_window(memories, None, "where is the drawer")
    assert mode == "rank"
    assert excerpts.count(_BLOCK) == 3
    assert "[same as step" not in excerpts


def test_step_order_in_the_ask_window_is_shortened_without_a_time_question() -> None:
    memories = [_memory("k1", _BLOCK, 1), _memory("k2", _BLOCK, 2)]
    _, excerpts, mode, _ = _render_window(memories, None, "where is the drawer")
    assert mode == "rank"
    assert excerpts.count(_BLOCK) == 1
    assert "[same as step 1]" in excerpts


def test_a_time_question_shown_in_step_order_uses_the_marker() -> None:
    memories = [
        _memory("k1", f"opened\n{_TAIL}", 1, "2026-01-01"),
        _memory("k2", f"closed\n{_TAIL}", 2, "2026-01-02"),
    ]
    _, excerpts, mode, _ = _render_window(memories, None, "what changed")
    assert mode == "chronological"
    assert "[same as step 1]" in excerpts
    assert excerpts.count(_TAIL) == 1


async def test_search_leaves_the_text_alone_unless_the_flag_is_set() -> None:
    spec = MemorySearchInput(org="o", namespace="n", query="drawer")
    assert spec.compact_repeats is False
    assert "compact_repeats" not in MemorySearchTraceInput.model_fields
    hit = SimpleNamespace(
        content_excerpt=_BLOCK,
        _seq=2,
        _run_id="run-1",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k2",
    )
    earlier = SimpleNamespace(
        content_excerpt=_BLOCK,
        _seq=1,
        _run_id="run-1",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k1",
    )
    await apply_compact_repeats(spec, [hit, earlier])
    assert hit.content_excerpt == _BLOCK
    assert earlier.content_excerpt == _BLOCK


async def test_search_with_the_flag_shortens_in_step_order_and_keeps_rank_order() -> None:
    spec = MemorySearchInput(org="o", namespace="n", query="drawer", compact_repeats=True)
    later = SimpleNamespace(
        content_excerpt=_BLOCK,
        _seq=2,
        _run_id="run-1",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k2",
    )
    earlier = SimpleNamespace(
        content_excerpt=_BLOCK,
        _seq=1,
        _run_id="run-1",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k1",
    )
    hits = [later, earlier]
    await apply_compact_repeats(spec, hits)
    assert [hit.memory_key for hit in hits] == ["k2", "k1"]
    assert later.content_excerpt == "[same as step 1]"
    assert earlier.content_excerpt == _BLOCK


def test_the_step_is_not_a_search_hit_field() -> None:
    hit = _MemorySearchHit.model_construct(memory_key="k", content_excerpt="hello")
    hit._seq = 4
    hit._run_id = "run-1"
    dumped = hit.model_dump()
    assert "_seq" not in dumped
    assert "_run_id" not in dumped
    assert "seq" not in dumped
