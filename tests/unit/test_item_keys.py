"""`server.knowledge.domain.item_keys`: a key output's matches become the exact keys of
the chunks that hold them, or of the window a match reaches from the padding before it,
a match with a value past the bound gives none, and a chunk no key reaches is left as it
was. A match in a hidden passage is `extraction.key_matches`' (`test_extraction.py`)."""

from __future__ import annotations

from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.extraction import KeyMatch
from server.knowledge.domain.item_keys import (
    KEY_TOO_LONG,
    KEY_VALUE_CHARS_MAX,
    KeySpan,
    assign,
    key_value,
    spans_of,
)

TEXT = "failed with error 62, then error 7 in the retry loop"


def chunks(*windows: tuple[int, int]) -> list[Chunk]:
    """Chunks of TEXT over the given [start, end) windows, in order."""
    return [Chunk(i, TEXT[a:b], char_start=a) for i, (a, b) in enumerate(windows)]


def span(value: str, start: int, end: int, kind: str = "error_code") -> KeySpan:
    return KeySpan(kind, value, start, end)


def test_span_in_one_chunk_keys_that_chunk() -> None:
    cut = chunks((0, 20), (20, len(TEXT)))
    out = assign(cut, [span("62", 12, 20)])
    assert [c.keys for c in out] == [("error_code:62",), ()]


def test_span_in_the_overlap_keys_both_chunks() -> None:
    cut = chunks((0, 24), (10, len(TEXT)))
    out = assign(cut, [span("62", 12, 20)])
    assert [c.keys for c in out] == [("error_code:62",), ("error_code:62",)]


def test_span_across_a_boundary_keys_the_chunk_of_its_start() -> None:
    cut = chunks((0, 16), (16, len(TEXT)))
    out = assign(cut, [span("62", 12, 20)])
    assert [c.keys for c in out] == [("error_code:62",), ()]


def test_span_that_starts_in_the_padding_after_a_window_keys_the_next() -> None:
    """The window before it may be a hidden passage's own, which the span lies outside;
    a defect: the key given to the window the span does not touch."""
    cut = chunks((0, 20), (22, len(TEXT)))
    out = assign(cut, [span("7", 21, 34)])
    assert [c.keys for c in out] == [(), ("error_code:7",)]


def test_value_over_128_chars_is_dropped_and_counted() -> None:
    long = "9" * (KEY_VALUE_CHARS_MAX + 1)
    matches = [
        KeyMatch("error_code", long, 0, 5),
        KeyMatch("error_code", "  ", 6, 8),
        KeyMatch("error_code", " 62 ", 12, 20),
    ]
    spans, dropped = spans_of(matches)
    assert spans == [span("62", 12, 20)]
    assert dropped == {KEY_TOO_LONG: 2}
    assert key_value(f" {'9' * KEY_VALUE_CHARS_MAX} ") == "9" * KEY_VALUE_CHARS_MAX
    assert key_value(long) is None


def test_keys_keep_first_order_once() -> None:
    cut = chunks((0, len(TEXT)))
    spans = [span("7", 26, 33), span("62", 12, 20), span("7", 40, 45), span("62", 1, 2)]
    [out] = assign(cut, spans)
    assert out.keys == ("error_code:62", "error_code:7")


def test_unkeyed_chunks_are_the_same_objects() -> None:
    cut = chunks((0, 20), (20, len(TEXT)))
    out = assign(cut, [span("62", 12, 20)])
    assert out[1] is cut[1] and out[0] is not cut[0]
    assert all(a is b for a, b in zip(assign(cut, []), cut, strict=True))
