"""memory.ask's knowledge and recent-turns blocks are bounded by their settings."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from server.memory.app.ask import context_blocks as cb
from server.settings import settings


def _hit(i: int, chars: int) -> SimpleNamespace:
    return SimpleNamespace(content="x" * chars, source_uri=f"doc{i}", chunk_idx=0, title="")


def _passages(text: str) -> list[str]:
    """The block's passages, without its heading."""
    return text.split("\n", 1)[1].split("\n\n")


def _fenced(doc: str, body: str, nonce: str) -> str:
    """A passage of `doc` as the block prints it: its head and its fenced text."""
    label = f"knowledge:{doc}#0"
    return f"[{label}] <<memory {label} {nonce}>>\n{body}\n<</memory {nonce}>>"


def test_the_knowledge_block_cuts_each_passage_and_drops_the_lowest_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A passage's text is cut to its bound before it is fenced, and the block's bound,
    which counts each passage with its markers, drops the lowest-ranked passage whole.
    Fails when a bound cuts a marker, or when the block is longer than its bound."""
    monkeypatch.setattr(settings, "memory_ask_knowledge_passage_max_chars", 100)
    monkeypatch.setattr(settings, "memory_ask_knowledge_block_max_chars", 320)
    text, _kept = cb.knowledge_block([_hit(1, 500), _hit(2, 50), _hit(3, 50)])
    cut, whole = _passages(text)
    opened = re.match(r"\[knowledge:doc1#0\] <<memory knowledge:doc1#0 ([0-9a-f]{8})>>\n", cut)
    assert opened is not None, cut
    nonce = opened.group(1)
    # A cut passage's text is as long as its bound, the mark of the cut counted.
    assert cut == _fenced("doc1", "x" * 87 + " …[truncated]", nonce)
    assert len("x" * 87 + " …[truncated]") == 100
    assert whole == _fenced("doc2", "x" * 50, nonce)
    assert len(text.split("\n", 1)[1]) <= 320


def test_the_block_bound_counts_a_passage_that_repeats_a_closing_marker_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A passage's text counts whole toward the block's bound, also where it repeats the
    closing marker of the code its markers are measured with: the block rewrites a
    closing marker only under its own code, which the text's writer cannot name. Fails
    when such a text counts short, so the block is longer than its bound."""
    marker = "<</memory 00000000>>"
    monkeypatch.setattr(settings, "memory_ask_knowledge_passage_max_chars", 400)
    monkeypatch.setattr(settings, "memory_ask_knowledge_block_max_chars", 700)
    hits = [
        SimpleNamespace(content=marker * 10, source_uri=f"doc{i}", chunk_idx=0, title="")
        for i in (1, 2, 3)
    ]
    text, kept = cb.knowledge_block(hits)
    assert kept == hits[:2]
    assert len(text.split("\n", 1)[1]) <= 700
    assert all(marker * 10 in passage for passage in _passages(text))


def test_the_block_bound_is_the_most_characters_its_passages_print(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block's bound counts what the block prints under its heading: each passage with
    its head and markers (77 characters for `doc1` here) and the break between two
    passages. A passage that prints exactly the bound is kept and the block is as long as
    the bound; with one character more it is left out. Two passages that print the bound
    with the break between them are both kept; with one character more the lower-ranked
    is dropped. Fails when the bound counts a break after the last passage."""
    monkeypatch.setattr(settings, "memory_ask_knowledge_passage_max_chars", 400)
    monkeypatch.setattr(settings, "memory_ask_knowledge_block_max_chars", 320)
    alone = _hit(1, 243)
    text, kept = cb.knowledge_block([alone])
    assert kept == [alone]
    assert len(text.split("\n", 1)[1]) == 320
    assert cb.knowledge_block([_hit(1, 244)]) == ("", [])
    first, second = _hit(1, 82), _hit(2, 82)
    text, kept = cb.knowledge_block([first, second])
    assert kept == [first, second]
    assert len(text.split("\n", 1)[1]) == 320
    assert cb.knowledge_block([first, _hit(2, 83)])[1] == [first]


def test_a_passage_larger_than_the_block_bound_is_left_out_and_the_next_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A passage that with its markers is larger than the block's bound fits beside no
    other: the block leaves it out and keeps the passages ranked after it that fit, in
    order, and the hits it reports are those. Fails when such a passage at the top
    empties the block."""
    monkeypatch.setattr(settings, "memory_ask_knowledge_passage_max_chars", 400)
    monkeypatch.setattr(settings, "memory_ask_knowledge_block_max_chars", 320)
    oversize, second, third = _hit(1, 400), _hit(2, 50), _hit(3, 50)
    text, kept = cb.knowledge_block([oversize, second, third])
    assert kept == [second, third]
    first, last = _passages(text)
    opened = re.match(r"\[knowledge:doc2#0\] <<memory knowledge:doc2#0 ([0-9a-f]{8})>>\n", first)
    assert opened is not None, text
    nonce = opened.group(1)
    assert [first, last] == [_fenced("doc2", "x" * 50, nonce), _fenced("doc3", "x" * 50, nonce)]
    assert len(text.split("\n", 1)[1]) <= 320
    # Wherever it ranks, and alone: a block of such passages only is empty.
    assert cb.knowledge_block([second, oversize, third]) == (text, [second, third])
    assert cb.knowledge_block([oversize]) == ("", [])


def test_the_block_reports_the_hits_it_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hits whose passage the text holds, in order: a passage cut to its bound was
    shown; a hit with no content has none, and one dropped at the block's bound was
    never given to the model."""
    monkeypatch.setattr(settings, "memory_ask_knowledge_passage_max_chars", 100)
    monkeypatch.setattr(settings, "memory_ask_knowledge_block_max_chars", 320)
    cut, empty, whole, dropped = _hit(1, 500), _hit(2, 0), _hit(3, 50), _hit(4, 50)
    text, kept = cb.knowledge_block([cut, empty, whole, dropped])
    assert kept == [cut, whole]
    assert [passage.split("]")[0] for passage in _passages(text)] == [
        "[knowledge:doc1#0",
        "[knowledge:doc3#0",
    ]
    assert cb.AskKnowledge._render([cut, empty, whole, dropped]) == cb.AskBlock(
        text, 4, (cut, whole)
    )
    assert cb.AskKnowledge._render([empty]) == cb.AskBlock()


def test_the_recent_turns_block_keeps_the_newest_turns_within_its_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_ask_recent_max_turns", 3)
    monkeypatch.setattr(settings, "memory_ask_recent_turn_max_chars", 100)
    monkeypatch.setattr(settings, "memory_ask_recent_block_max_chars", 150)
    turns = [{"role": "user", "content": f"turn {i} " + "y" * 200} for i in range(5)]
    lines = cb.recent_turns_block(turns).splitlines()[1:]
    assert len(lines) == 1 and lines[0].startswith("[user] turn 4")  # the newest, cut
    assert lines[0].endswith(" …[truncated]")
    assert len(lines[0]) == len("[user] ") + 100
