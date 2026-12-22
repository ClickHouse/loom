"""A snippet of a document hit (`hit_evidence.place_snippets` and `snip`): the cut text, the
range that names it in the document's default text, and the read of the whole passage."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.core.evidence import hit_ref
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, _SearchHit
from server.knowledge.app import discussion_hits, hit_evidence, hit_marks, knowledge_search
from server.knowledge.domain import hit_range
from tests.fixtures.read_surface import WHOLE_ID_NEEDLE

URI, NS = "wiki/rollback.md", "team"
_WORDS = "lorem ipsum dolor sit amet "


def _filler(length: int) -> str:
    return (_WORDS * (length // len(_WORDS) + 1))[:length]


def _placed(text: str, at: int, part: str) -> str:
    return text[:at] + part + text[at + len(part) :]


def _hit(stored: str, start: int, end: int, *, line_start: int | None = 1, placed: bool = True):
    """The hit of the passage `stored[start:end]`, filled as a fresh search fills it."""
    content = stored[start:end]
    hit = _SearchHit(
        source_uri=URI,
        chunk_idx=3,
        content=content,
        tags=[],
        distance=0.1,
        similarity=0.9,
        namespace=NS,
        title="Rollback",
        ref=hit_ref(NS, URI, 3, 1),
    )
    if placed:
        hit.text_range = hit_range.text_range(start, content, line_start, None)
    hit.next = hit_evidence.default_next(hit)
    return hit


def _snip(
    hit: _SearchHit, chars: int | None, contains: str | None = None, terms: Sequence[str] = ()
) -> None:
    hit_evidence.place_snippets([hit], chars=chars, contains=contains, whole=False, terms=terms)
    hit_evidence.snip([hit])


def test_the_range_of_a_snipped_hit_slices_the_stored_text_to_its_content():
    stored = _placed(_filler(3_000), 1_899, f" {WHOLE_ID_NEEDLE} ")
    hit = _hit(stored, 1_000, 2_200)
    _snip(hit, 300, WHOLE_ID_NEEDLE)
    assert hit.snippet_truncated and len(hit.content) <= 300
    assert WHOLE_ID_NEEDLE in hit.content
    r = hit.text_range
    assert r is not None and stored[r.char_start : r.char_end] == hit.content


def test_the_next_of_a_snipped_hit_reads_the_whole_passage():
    stored = _filler(3_000)
    hit = _hit(stored, 1_000, 2_200)
    _snip(hit, 300)
    assert hit.next is not None and hit.next.op == "knowledge.get"
    assert hit.next.arguments == {
        "source_uri": URI,
        "namespace": NS,
        "chars": {"start": 1_000, "end": 2_200},
    }


def test_a_hit_with_no_place_keeps_the_read_of_its_document():
    hit = _hit(_filler(3_000), 1_000, 2_200, placed=False)
    _snip(hit, 300)
    assert hit.snippet_truncated and hit.text_range is None
    assert hit.next == hit_evidence.default_next(hit)


def test_unset_snippet_chars_leaves_the_hit_as_it_was():
    hit = _hit(_filler(3_000), 1_000, 2_200)
    before = hit.model_dump(mode="json")
    _snip(hit, None, WHOLE_ID_NEEDLE)
    assert hit.model_dump(mode="json") == before
    assert "snippet_truncated" not in before


def test_a_hit_that_fits_is_not_cut():
    hit = _hit(_filler(3_000), 1_000, 1_200)
    before = hit.model_dump(mode="json")
    _snip(hit, 300)
    assert hit.model_dump(mode="json") == before


def test_contains_is_one_needle_not_its_characters():
    passage = _placed(_placed(_filler(1_200), 49, " xylophone "), 899, f" {WHOLE_ID_NEEDLE} ")
    assert passage.index("x") < 100
    hit = _hit(passage, 0, 1_200)
    _snip(hit, 300, WHOLE_ID_NEEDLE)
    r = hit.text_range
    assert r is not None and r.char_start <= 900 < r.char_end


def test_without_a_literal_the_window_follows_the_query_words():
    passage = _placed(_filler(1_200), 799, " kestrel ")
    hit = _hit(passage, 0, 1_200)
    _snip(hit, 120, terms=["kestrel"])
    assert "kestrel" in hit.content


async def test_a_search_by_date_places_the_window_by_the_words_it_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page of a search ordered by date places its snippets by the lexical
    leg's words: the query's one short word, which only a search by date matches, is none
    of them, and the window falls to the passage's head."""

    async def unread(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(discussion_hits, "attach_discussion", unread)
    monkeypatch.setattr(hit_marks, "read", unread)
    monkeypatch.setattr(hit_marks, "reader_rules", unread)
    hit = _hit(_placed(_filler(1_200), 799, " UI "), 0, 1_200)
    asked = KnowledgeSearchInput(
        org="acme", namespace=NS, query="UI", order="recent", snippet_chars=120
    )
    await knowledge_search.dressed_hits(
        asked,
        [hit],
        documents=True,
        lmap=None,
        read_lifecycles=False,
        proofs=None,
        keep_order=True,
        filled={},
    )
    assert hit.snippet_truncated and " UI " in hit.content


def test_the_lines_of_a_snipped_range_count_from_the_passage_start():
    stored = "\n".join(_filler(70) for _ in range(12))
    # Each line and its newline take 71 characters. The passage starts on the second line,
    # and the needle sits far enough into the sixth that the window starts after four
    # newlines of the passage.
    stored = _placed(stored, 5 * 71 + 49, f" {WHOLE_ID_NEEDLE} ")
    hit = _hit(stored, 71, len(stored), line_start=10)
    _snip(hit, 100, WHOLE_ID_NEEDLE)
    r = hit.text_range
    assert r is not None and stored[r.char_start : r.char_end] == hit.content
    assert stored[71 : r.char_start].count("\n") == 4
    assert r.line_start == 14
    assert r.line_end == 14 + hit.content.count("\n")


def test_the_reads_a_hit_names_carry_the_audience_the_search_named():
    """Fails when a hit's read of its document, or of its whole passage, drops the
    audience the search was cut to: the reader's next call would read for the caller
    alone. A search for no audience names none."""
    from server.auth import reach

    stored = _filler(3_000)
    with reach.bound(reach.Reach(org="acme", audience=reach.parse_audience("group:g"))):
        whole = _hit(stored, 1_000, 2_200, placed=False)
        cut = _hit(stored, 1_000, 2_200)
        _snip(cut, 300)
    assert whole.next is not None and whole.next.arguments["audience"] == "group:g"
    assert cut.next is not None and cut.next.arguments["chars"] == {"start": 1_000, "end": 2_200}
    assert cut.next.arguments["audience"] == "group:g"
    plain = _hit(stored, 1_000, 2_200, placed=False)
    assert plain.next is not None and "audience" not in plain.next.arguments
    assert not hit_evidence.is_default_next(whole.next.model_dump(), whole.model_dump())
