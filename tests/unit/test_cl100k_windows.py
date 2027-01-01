"""Document windows under a cl100k embedder: the chunker encodes a segment a stretch at a
time and places each window's end by token offsets into it, then counts the window as
embedded, so every window holds at most its budget of exact tokens, the same windows a
count of each candidate end finds, at a fraction of the CPU."""

from __future__ import annotations

import random
import time
from functools import cache
from pathlib import Path

import pytest

from server.embedding import _provider
from server.knowledge.domain import chunking
from server.knowledge.domain.chunking import Chunk, WindowSpec, chunk_document, embedding_text

ROOT = Path(__file__).resolve().parents[2]


class _Probed:
    """A cl100k counter that says nothing of where its tokens end: each candidate window is
    counted."""

    model_name = "text-embedding-3-small"
    max_input_tokens = 8191

    def count_tokens(self, text: str) -> int:
        return _provider.count_tokens(text)


class _Placed(_Probed):
    """The OpenAI embedders' counter, which places windows by its token offsets."""

    def token_ends(self, text: str) -> list[int]:
        return _provider.token_ends(text)


@cache
def _documents(n: int) -> tuple[str, ...]:
    """`n` English documents of about 11,500 characters (2,500 cl100k tokens), drawn from
    the fixture's paragraphs, every second one with a heading each six paragraphs."""
    paragraphs = (ROOT / "tests/fixtures/long_english.txt").read_text().splitlines()
    rng = random.Random(0)
    out = []
    for i in range(n):
        parts: list[str] = []
        size = 0
        while size < 11_500:
            if i % 2 and parts and len(parts) % 6 == 0:
                parts.append(f"## Section {len(parts) // 6}")
            parts.append(rng.choice(paragraphs))
            size += len(parts[-1]) + 2
        out.append("\n\n".join(parts))
    return tuple(out)


def _windows(
    counter: _Probed, text: str, budget: int = 400, max_chunks: int = 10**9
) -> list[Chunk]:
    spec = WindowSpec(counter, budget, 0.82, "prose", "A title")
    return chunk_document(text, spec=spec, max_chunks=max_chunks)


@pytest.mark.parametrize("budget", [64, 400, 2000])
def test_every_window_holds_at_most_its_budget_of_cl100k_tokens(budget: int) -> None:
    for text in _documents(40):
        for chunk in _windows(_Placed(), text, budget):
            tokens = _provider.count_tokens(embedding_text(chunk.context, chunk.text))
            assert chunk.tokens == tokens <= budget


def test_placed_windows_are_the_probed_ones_or_reach_further() -> None:
    """What this fixture at 400 tokens gives: the probed windows, except where a probe of
    candidate ends stopped short of the longest window that fits (counts are not monotone
    in the text's length), and the first window that differs then ends later and fits.
    On other text or budgets (table rows, CJK text, base64 lines) a placed window can also
    end one boundary earlier than a probed one, its count within the budget all the same."""
    same = 0
    for text in _documents(60):
        placed, probed = _windows(_Placed(), text), _windows(_Probed(), text)
        spans = [[(c.char_start, len(c.text)) for c in w] for w in (placed, probed)]
        if spans[0] == spans[1]:
            same += 1
            continue
        a, b = next((a, b) for a, b in zip(placed, probed, strict=False) if a.text != b.text)
        assert a.char_start == b.char_start and len(a.text) > len(b.text) and a.tokens <= 400
    assert same >= 55


def test_placing_windows_takes_a_few_milliseconds_a_document() -> None:
    """Counting each candidate window takes about 9 ms of CPU for a document of 2,500
    tokens; placing them takes about 2. The bound leaves room for a slower machine."""
    texts = _documents(200)
    _windows(_Placed(), texts[0])  # the encoding and its table of token lengths load once
    started = time.process_time()
    for text in texts:
        _windows(_Placed(), text)
    assert (time.process_time() - started) / len(texts) < 0.005


def test_a_long_segment_is_encoded_a_stretch_at_a_time() -> None:
    """The encoding a window is placed by covers `_LOOKAHEAD` windows' searches from it, so
    a long text with no heading is never held encoded whole, and the chunk cap stops the
    encoding with the windows."""
    encoded: list[int] = []

    class Recording(_Placed):
        def token_ends(self, text: str) -> list[int]:
            encoded.append(len(text))
            return super().token_ends(text)

    text = (ROOT / "tests/fixtures/long_english.txt").read_text() * 2
    stretch = chunking._LOOKAHEAD * 64 * chunking.MAX_CHARS_PER_TOKEN
    chunks = _windows(Recording(), text, 64)
    assert len(encoded) > 1 and max(encoded) <= stretch < len(text)
    assert all(c.tokens <= 64 for c in chunks) and text.endswith(chunks[-1].text)
    encoded.clear()
    assert len(_windows(Recording(), text, 64, max_chunks=3)) == 4
    assert encoded == [stretch]
