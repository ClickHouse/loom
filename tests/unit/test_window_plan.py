"""`window_plan`: a text in windows of at most a budget of the embedder's tokens, each
counted with its context, covering the text with no gap, ending at a boundary near the
longest end that fits and starting a share of its length after the one before."""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest

from server.core.token_counter import TRUNCATION_MARK
from server.knowledge.domain.chunking import (
    HEADER_MAX_SHARE,
    MAX_CHARS_PER_TOKEN,
    MIN_WINDOW_TOKENS,
    Window,
    chunk_document,
    embedding_text,
    window_plan,
)
from tests.unit.embedder_tokens import TokenEmbedder, window_spec

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "windows"
NAMES = sorted(p.name for p in FIXTURES.iterdir())


class _Counting(TokenEmbedder):
    """A TokenEmbedder that counts its counts."""

    def __init__(self) -> None:
        super().__init__()
        self.counts = 0

    def count_tokens(self, text: str) -> int:
        self.counts += 1
        return super().count_tokens(text)


class _Bumpy:
    """A count that is not monotone in the text's length: a text of odd length costs
    five tokens more, as a subword merge can make a longer text cheaper."""

    model_name = "bumpy"
    max_input_tokens = None

    def count_tokens(self, text: str) -> int:
        return len(text.split()) + (5 if len(text) % 2 else 0)


def _plan(text: str, budget: int, share: float = 0.82, header: str = "", **kw: Any) -> list[Window]:
    return window_plan(
        text,
        "prose",
        TokenEmbedder(),
        budget_tokens=budget,
        stride_share=share,
        header=header,
        **kw,
    )


def _assert_covers(text: str, windows: list[Window]) -> None:
    assert windows[0].start == 0 and windows[-1].end == len(text)
    for a, b in itertools.pairwise(windows):
        assert a.start < b.start <= a.end, (a, b)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("budget", "share"), [(32, 0.5), (57, 0.82), (200, 1.0)])
def test_every_window_holds_at_most_its_budget_and_the_text_is_covered(
    name: str, budget: int, share: float
) -> None:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    counter = TokenEmbedder()
    windows = _plan(text, budget, share, header="Guide › Part")
    _assert_covers(text, windows)
    for w in windows:
        assert w.tokens == counter.count_tokens(embedding_text(w.header, text[w.start : w.end]))
        assert w.tokens <= budget


def test_a_share_of_one_leaves_no_overlap() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8")
    windows = _plan(text, 64, 1.0)
    assert len(windows) > 3
    assert all(a.end == b.start for a, b in itertools.pairwise(windows))


def test_the_next_window_starts_a_share_of_the_length_later() -> None:
    text = "word " * 2_000
    windows = _plan(text, 100, 0.75)
    for a, b in itertools.pairwise(windows[:-1]):
        step = b.start - a.start
        assert 0.7 * (a.end - a.start) <= step <= 0.8 * (a.end - a.start), (a, b)


def test_a_window_ends_past_a_paragraph_when_one_is_near() -> None:
    para = "This sentence fills a paragraph of the guide. " * 6
    text = "\n\n".join([para.strip()] * 8)
    windows = _plan(text, 64)
    for w in windows[:-1]:
        assert text[w.start : w.end].endswith(("\n\n", ". ", " ")), repr(text[w.end - 5 : w.end])
    assert any(text[w.start : w.end].endswith("\n\n") for w in windows[:-1])


def test_a_window_does_not_start_inside_a_word_when_a_space_is_near() -> None:
    text = ("alpha beta gamma delta epsilon " * 200).strip()
    for w in _plan(text, 40, 0.67)[1:]:
        assert text[w.start - 1] == " ", repr(text[w.start - 5 : w.start + 5])


def test_the_header_is_counted_and_cut_to_half_a_window() -> None:
    text = "word " * 400
    short = _plan(text, 64, header="Guide")
    bare = _plan(text, 64)
    # The header takes room: the same budget holds less text.
    assert short[0].end < bare[0].end and short[0].header == "Guide"
    long_header = " › ".join(f"Heading{i}" for i in range(100))
    windows = _plan(text, 64, header=long_header)
    header = windows[0].header
    assert header.endswith(TRUNCATION_MARK) and header != long_header
    assert TokenEmbedder().count_tokens(header) <= 64 * HEADER_MAX_SHARE
    assert all(w.header == header and w.tokens <= 64 for w in windows)


def test_dense_text_with_no_space_is_windowed_within_the_budget() -> None:
    text = (FIXTURES / "cjk.md").read_text(encoding="utf-8").replace(" ", "").replace("\n", "")
    windows = _plan(text, 40)
    _assert_covers(text, windows)
    assert len(windows) > 5 and all(w.tokens <= 40 for w in windows)
    # Its sentence ends are boundaries too.
    assert any(text[w.end - 1] == "。" for w in windows[:-1])


def test_a_word_longer_than_any_window_ends_each_window_at_the_search_s_reach() -> None:
    """One token of 100,000 characters by the test tokenizer: each window fits, and its
    end is searched no further than MAX_CHARS_PER_TOKEN characters per token of budget."""
    text = "a" * 100_000
    budget = 64
    windows = _plan(text, budget)
    _assert_covers(text, windows)
    assert len(windows) > 10 and all(w.tokens <= budget for w in windows)
    assert all(w.end == w.start + budget * MAX_CHARS_PER_TOKEN for w in windows[:-1])


def test_a_passage_apart_is_windowed_on_its_own() -> None:
    text = "visible words here " * 50 + "hidden words " * 50 + "visible again " * 50
    start = len("visible words here " * 50)
    end = start + len("hidden words " * 50)
    windows = _plan(text, 48, apart=[(start, end)])
    for w in windows:
        assert w.end <= start or w.start >= start, w
        assert w.end <= end or w.start >= end, w
    assert any(w.start == start for w in windows)


def test_a_count_that_is_not_monotone_still_keeps_every_window_in_its_budget() -> None:
    text = "word " * 1_000
    counter = _Bumpy()
    windows = window_plan(text, "prose", counter, budget_tokens=50, stride_share=0.82)
    _assert_covers(text, windows)
    assert all(counter.count_tokens(text[w.start : w.end]) <= 50 for w in windows)


def test_a_window_costs_a_bounded_number_of_counts() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8") * 4
    counter = _Counting()
    windows = window_plan(text, "prose", counter, budget_tokens=64, stride_share=0.82)
    assert counter.counts <= 12 * len(windows), (counter.counts, len(windows))


def test_planning_stops_at_the_first_window_past_the_most() -> None:
    """A caller that refuses a text past a window count plans only one window past it,
    across sections and hidden passages alike."""
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8") * 4
    whole, capped = _Counting(), _Counting()
    windows = window_plan(text, "prose", whole, budget_tokens=64, stride_share=0.82)
    stopped = window_plan(text, "prose", capped, budget_tokens=64, stride_share=0.82, max_windows=3)
    assert stopped == windows[:4] and len(windows) > 20
    assert capped.counts < whole.counts / 4
    apart = [(len(text) // 2, len(text) // 2 + 400)]
    split = window_plan(
        text,
        "prose",
        TokenEmbedder(),
        budget_tokens=64,
        stride_share=0.82,
        apart=apart,
        max_windows=3,
    )
    assert len(split) == 4


def test_chunking_stops_at_the_first_chunk_past_the_most() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8")
    spec = window_spec(64)
    chunks = chunk_document(text, spec=spec)
    assert len({c.section_idx for c in chunks}) > 2 and len(chunks) > 6
    stopped = chunk_document(text, spec=spec, max_chunks=5)
    assert stopped == chunks[:6]


def test_an_empty_document_counts_the_input_it_embeds() -> None:
    (chunk,) = chunk_document("", spec=window_spec(64, title="Runbook"))
    assert chunk.context == "Runbook" and chunk.text == ""
    assert chunk.tokens == TokenEmbedder().count_tokens(embedding_text(chunk.context, ""))


def test_an_empty_text_has_no_window() -> None:
    assert _plan("", 64) == []


@pytest.mark.parametrize(
    ("budget", "share", "message"),
    [
        (MIN_WINDOW_TOKENS - 1, 0.82, "at least 32 tokens"),
        (64, 0.49, "from 0.5 to 1.0"),
        (64, 1.01, "from 0.5 to 1.0"),
    ],
)
def test_a_budget_or_a_share_out_of_range_is_refused(
    budget: int, share: float, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _plan("word " * 10, budget, share)
